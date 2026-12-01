"""
AEGIS Voice Agent - Real-time Conversational Voice Assistant for LiveKit Calls.
Joins emergency LiveKit rooms, transcribes participant audio, provides grounded
responses using verified backend incident context, and synthesizes calm emergency speech.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header, status
from pydantic import BaseModel, Field
import uvicorn
import httpx
import openai

import livekit.api as livekit_api
from livekit import rtc
from livekit.agents import Agent, APIConnectOptions, llm as livekit_llm
from livekit.agents.voice import AgentSession, room_io
import livekit.plugins.google as google_plugin
import livekit.plugins.openai as openai_plugin
import livekit.plugins.silero as silero_plugin

from incident_context import (
    fetch_incident_context,
    build_emergency_system_prompt,
    get_deterministic_safety_response,
    IncidentContext,
)

# Load environment configuration
load_dotenv()

# Logging setup
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
)
logger = logging.getLogger("aegis_agent")

INITIAL_GREETING = (
    "This is the AEGIS Emergency Assistant speaking on behalf of the user. "
    "They triggered an emergency alert. How can I assist you right now?"
)


class AgentConfig:
    def __init__(self):
        self.livekit_url = os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880")
        self.livekit_api_key = os.getenv("LIVEKIT_API_KEY", "aegis_key")
        self.livekit_api_secret = os.getenv("LIVEKIT_API_SECRET", "aegis_dev_secret_key_for_livekit_safety_calling_32b")
        self.backend_url = os.getenv("BACKEND_URL", "http://127.0.0.1:8000")
        self.agent_secret = os.getenv("AEGIS_AGENT_SECRET", "aegis_agent_internal_secret_key_64")

        # Provider-based LLM configuration ('gemini_realtime', 'ollama', or 'openai')
        self.llm_provider = os.getenv("LLM_PROVIDER", "gemini_realtime").lower().strip()
        self.gemini_api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
        self.gemini_realtime_model = os.getenv(
            "GEMINI_REALTIME_MODEL",
            "gemini-2.5-flash-native-audio-preview-12-2025",
        ).strip()
        self.gemini_api_version = os.getenv("GEMINI_API_VERSION", "v1alpha").strip()
        self.gemini_voice = os.getenv("GEMINI_VOICE", "Puck").strip()

        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        self.ollama_model = os.getenv("OLLAMA_MODEL", "qwen3:1.7b")
        self.ollama_reasoning_effort = os.getenv("OLLAMA_REASONING_EFFORT", "none")
        self.llm_timeout_seconds = float(os.getenv("LLM_TIMEOUT_SECONDS", "10.0"))

        # Speech Recognition (STT), TTS, and Cloud OpenAI Provider
        self.openai_api_key = os.getenv("OPENAI_API_KEY", "")
        self.openai_base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        self.llm_model = os.getenv("LLM_MODEL", "gpt-4o-mini")
        self.tts_voice = os.getenv("TTS_VOICE", "alloy")
        self.agent_host = os.getenv("AGENT_HOST", "0.0.0.0")
        self.agent_port = int(os.getenv("AGENT_PORT", "8080"))
        self.connect_timeout = float(os.getenv("AGENT_CONNECT_TIMEOUT_SECONDS", "15"))
        self.test_room = os.getenv("AGENT_TEST_ROOM", "emergency-test-room")


class SafetyLLMStream(livekit_llm.LLMStream):
    """
    Stream implementation providing:
    1. Instant emission of deterministic factual answers for safety-critical questions.
    2. Streaming from underlying LLM for general conversation.
    3. Timeout and error fallback emitting calm emergency reassurance.
    """

    def __init__(
        self,
        llm_instance: livekit_llm.LLM,
        underlying_stream_fn,
        chat_ctx: livekit_llm.ChatContext,
        tools: Optional[list] = None,
        conn_options: Optional[APIConnectOptions] = None,
        deterministic_text: Optional[str] = None,
        timeout_seconds: float = 10.0,
    ):
        conn_opts = conn_options if conn_options is not None else APIConnectOptions()
        super().__init__(
            llm_instance,
            chat_ctx=chat_ctx,
            tools=tools or [],
            conn_options=conn_opts,
        )
        self._underlying_stream_fn = underlying_stream_fn
        self._deterministic_text = deterministic_text
        self._timeout_seconds = timeout_seconds

    async def _run(self) -> None:
        # Layer 1: Deterministic factual response
        if self._deterministic_text is not None:
            chunk = livekit_llm.ChatChunk(
                id=f"det-{uuid.uuid4().hex[:8]}",
                delta=livekit_llm.ChoiceDelta(role="assistant", content=self._deterministic_text),
            )
            self._event_ch.send_nowait(chunk)
            return

        # Layer 2: General conversation - stream with timeout and fallback
        try:
            underlying_stream = self._underlying_stream_fn()
            async with asyncio.timeout(self._timeout_seconds):
                async for chunk in underlying_stream:
                    self._event_ch.send_nowait(chunk)
        except Exception as e:
            logger.warning(
                f"LLM generation failed or timed out ({type(e).__name__}: {e}). "
                "Delivering safe emergency fallback response."
            )
            fallback_text = (
                "I am here with you. Please stay calm, remain in a safe location, "
                "and keep this emergency line open."
            )
            fallback_chunk = livekit_llm.ChatChunk(
                id=f"fallback-{uuid.uuid4().hex[:8]}",
                delta=livekit_llm.ChoiceDelta(role="assistant", content=fallback_text),
            )
            self._event_ch.send_nowait(fallback_chunk)


class SafetyLLMWrapper(livekit_llm.LLM):
    """
    Safety-hardened LLM wrapper for AEGIS emergency calls.
    Enforces deterministic Python evaluation for all safety-critical queries.
    """

    def __init__(
        self,
        underlying_llm: livekit_llm.LLM,
        incident_context: Optional[IncidentContext] = None,
        timeout_seconds: float = 10.0,
    ):
        super().__init__()
        self._underlying_llm = underlying_llm
        self._incident_context = incident_context
        self._timeout_seconds = timeout_seconds

    def update_incident_context(self, ctx: IncidentContext):
        self._incident_context = ctx

    def chat(
        self,
        *,
        chat_ctx: livekit_llm.ChatContext,
        tools: Optional[list] = None,
        conn_options: Optional[APIConnectOptions] = None,
        **kwargs,
    ) -> livekit_llm.LLMStream:
        last_user_text = None
        for msg in reversed(chat_ctx.messages()):
            if msg.role == "user":
                last_user_text = msg.text_content
                break

        det_response = None
        if last_user_text and self._incident_context:
            det_response = get_deterministic_safety_response(last_user_text, self._incident_context)
            if det_response:
                logger.info(
                    "Safety-critical query detected; answered via deterministic factual logic."
                )

        def get_stream():
            opts = conn_options if conn_options is not None else APIConnectOptions()
            return self._underlying_llm.chat(
                chat_ctx=chat_ctx,
                tools=tools,
                conn_options=opts,
                **kwargs,
            )

        return SafetyLLMStream(
            llm_instance=self,
            underlying_stream_fn=get_stream,
            chat_ctx=chat_ctx,
            tools=tools,
            conn_options=conn_options,
            deterministic_text=det_response,
            timeout_seconds=self._timeout_seconds,
        )


def create_llm_provider(
    config: AgentConfig,
    incident_context: Optional[IncidentContext] = None,
) -> Optional[livekit_llm.LLM]:
    """
    Factory creating the configured LLM provider ('ollama' or 'openai'),
    wrapped with the AEGIS safety and deterministic evaluation layer.
    """
    provider = config.llm_provider.lower().strip()

    if provider == "ollama":
        clean_base = config.ollama_base_url.rstrip("/")
        if not clean_base.endswith("/v1"):
            clean_base += "/v1"

        logger.info(
            f"Initializing Ollama LLM provider (model='{config.ollama_model}', "
            f"base_url='{clean_base}', reasoning_effort='{config.ollama_reasoning_effort}', "
            f"timeout={config.llm_timeout_seconds}s)"
        )
        try:
            custom_client = openai.AsyncOpenAI(
                base_url=clean_base,
                api_key="ollama",
                timeout=httpx.Timeout(config.llm_timeout_seconds),
            )
            raw_llm = openai_plugin.LLM.with_ollama(
                model=config.ollama_model,
                base_url=clean_base,
                client=custom_client,
                reasoning_effort=config.ollama_reasoning_effort,
                temperature=0.2,
            )
            return SafetyLLMWrapper(
                underlying_llm=raw_llm,
                incident_context=incident_context,
                timeout_seconds=config.llm_timeout_seconds,
            )
        except Exception as e:
            logger.warning(f"Could not initialize Ollama LLM provider: {e}")
            return None

    elif provider == "openai":
        has_api_key = bool(config.openai_api_key and config.openai_api_key.strip() != "mock")
        if not has_api_key:
            logger.warning("OpenAI LLM provider selected but OPENAI_API_KEY is not configured or mock.")
            return None

        logger.info(f"Initializing OpenAI LLM provider (model='{config.llm_model}')")
        try:
            custom_client = openai.AsyncOpenAI(
                api_key=config.openai_api_key,
                base_url=config.openai_base_url,
                timeout=httpx.Timeout(config.llm_timeout_seconds),
            )
            raw_llm = openai_plugin.LLM(
                model=config.llm_model,
                base_url=config.openai_base_url,
                client=custom_client,
            )
            return SafetyLLMWrapper(
                underlying_llm=raw_llm,
                incident_context=incident_context,
                timeout_seconds=config.llm_timeout_seconds,
            )
        except Exception as e:
            logger.warning(f"Could not initialize OpenAI LLM provider: {e}")
            return None

    else:
        logger.error(f"Unsupported LLM provider '{provider}'. Expected 'gemini_realtime', 'ollama', or 'openai'.")
        return None


def _is_valid_api_key(key: str, *placeholders: str) -> bool:
    clean = (key or "").strip()
    if not clean:
        return False
    return clean.lower() not in {"mock", *(p.lower() for p in placeholders)}


def create_realtime_llm_provider(
    config: AgentConfig,
    system_instructions: str = "",
) -> Optional[livekit_llm.RealtimeModel]:
    """
    Factory creating the Google AI Studio Gemini Live RealtimeModel for
    end-to-end audio-in, reasoning, and audio-out using only GEMINI_API_KEY.
    """
    if not _is_valid_api_key(config.gemini_api_key, "your_gemini_api_key_here"):
        logger.warning(
            "Gemini Realtime provider selected but GEMINI_API_KEY is not configured or still a placeholder."
        )
        return None

    logger.info(
        f"Initializing Gemini Live RealtimeModel (model='{config.gemini_realtime_model}', "
        f"voice='{config.gemini_voice}')"
    )
    try:
        return google_plugin.realtime.RealtimeModel(
            model=config.gemini_realtime_model,
            api_key=config.gemini_api_key,
            api_version=config.gemini_api_version,
            voice=config.gemini_voice,
            instructions=system_instructions,
            temperature=0.2,
            vertexai=False,
        )
    except Exception as e:
        logger.warning(f"Could not initialize Gemini Live RealtimeModel: {e}")
        return None


def generate_agent_token(
    room_name: str,
    api_key: str,
    api_secret: str,
    identity: str = "aegis-ai-agent",
    name: str = "AEGIS AI Assistant",
) -> str:
    """Generates a signed LiveKit JWT for the AI agent with full media grants."""
    grants = livekit_api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=True,
        can_subscribe=True,
        can_publish_data=True,
    )
    token = (
        livekit_api.AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_name(name)
        .with_grants(grants)
        .with_ttl(timedelta(minutes=30))
        .to_jwt()
    )
    return token


class ActiveVoiceSession:
    """Encapsulates an active WebRTC room connection and AgentSession pipeline."""

    def __init__(self, event_id: str, room_name: str, config: AgentConfig):
        self.event_id = event_id
        self.room_name = room_name
        self.config = config
        self.room: Optional[rtc.Room] = None
        self.session: Optional[AgentSession] = None
        self.is_running = False
        self.joined_at = datetime.now(timezone.utc)
        self.incident_context: Optional[IncidentContext] = None
        self.ai_proxy_enabled = True
        self._greeting_sent = False

    def set_ai_proxy_enabled(self, enabled: bool):
        """Pauses or resumes the AI assistant when Phone A toggles Speak Myself vs AI Speaks for Me."""
        self.ai_proxy_enabled = enabled
        if not self.session:
            return
        if not enabled:
            try:
                self.session.interrupt()
            except Exception:
                pass
            try:
                self.session.input.set_audio_enabled(False)
                self.session.output.set_audio_enabled(False)
            except Exception as e:
                logger.debug(f"Could not pause session audio: {e}")
            logger.info(f"[{self.room_name}] AI proxy PAUSED: Phone A switched to Speak Myself mode.")
        else:
            try:
                self.session.input.set_audio_enabled(True)
                self.session.output.set_audio_enabled(True)
            except Exception as e:
                logger.debug(f"Could not resume session audio: {e}")
            logger.info(f"[{self.room_name}] AI proxy RESUMED: AI speaking on behalf of Phone A.")

    def _maybe_deliver_initial_greeting(self):
        if self._greeting_sent or not self.session or not self.ai_proxy_enabled:
            return
        self._greeting_sent = True
        try:
            if self.config.llm_provider == "gemini_realtime":
                logger.info("Delivering initial emergency greeting to Phone B via Gemini Live...")
                self.session.generate_reply(
                    instructions=f"Speak this exact emergency greeting calmly and concisely: {INITIAL_GREETING}",
                    allow_interruptions=True,
                )
            else:
                logger.info("Delivering initial emergency greeting to Phone B...")
                self.session.say(INITIAL_GREETING, allow_interruptions=True)
        except Exception as e:
            logger.warning(f"Error speaking initial greeting: {e}")

    async def start(self, token: Optional[str] = None):
        logger.info(f"Starting voice agent session for event '{self.event_id}' in room '{self.room_name}'")
        self.is_running = True

        # 1. Fetch verified incident context from backend
        self.incident_context = await fetch_incident_context(
            backend_url=self.config.backend_url,
            event_id=self.event_id,
            agent_secret=self.config.agent_secret,
        )
        system_instructions = build_emergency_system_prompt(self.incident_context)

        # 2. Generate token if not supplied
        if not token:
            token = generate_agent_token(
                room_name=self.room_name,
                api_key=self.config.livekit_api_key,
                api_secret=self.config.livekit_api_secret,
            )

        # 3. Connect to LiveKit Room
        self.room = rtc.Room()

        @self.room.on("participant_connected")
        def on_participant_connected(participant: rtc.RemoteParticipant):
            p_name = participant.name or participant.identity or "Participant"
            logger.info(f"[{self.room_name}] Participant joined: {p_name} ({participant.identity})")
            if participant.identity == "phone-b":
                self._maybe_deliver_initial_greeting()

        @self.room.on("data_received")
        def on_data_received(packet: rtc.DataPacket):
            try:
                payload = json.loads(packet.data.decode("utf-8"))
                if payload.get("type") == "ai_proxy_mode":
                    self.set_ai_proxy_enabled(bool(payload.get("enabled", True)))
            except Exception as e:
                logger.debug(f"Ignored non-control data packet: {e}")

        @self.room.on("participant_disconnected")
        def on_participant_disconnected(participant: rtc.RemoteParticipant):
            logger.info(f"[{self.room_name}] Participant disconnected: {participant.identity}")
            # If all human participants have left, trigger graceful shutdown
            remotes = self.room.remote_participants if self.room else {}
            if len(remotes) == 0:
                logger.info(f"[{self.room_name}] All participants left. Shutting down agent session.")
                asyncio.create_task(self.stop())

        @self.room.on("disconnected")
        def on_disconnected():
            logger.info(f"[{self.room_name}] Agent disconnected from room.")
            self.is_running = False

        logger.info(f"Connecting WebRTC to LiveKit server at {self.config.livekit_url}...")
        try:
            await asyncio.wait_for(
                self.room.connect(self.config.livekit_url, token),
                timeout=self.config.connect_timeout,
            )
            logger.info(f"Agent successfully joined LiveKit room '{self.room_name}'")
        except Exception as e:
            logger.error(f"Failed to connect to LiveKit room '{self.room_name}': {e}")
            self.is_running = False
            if self.room:
                await self.room.disconnect()
            raise

        # 4. Initialize Voice Pipeline & Create AgentSession
        vad = None
        try:
            vad = silero_plugin.VAD.load()
            logger.info("Silero VAD loaded successfully.")
        except Exception as e:
            logger.warning(f"Could not load Silero VAD: {e}")

        agent = Agent(instructions=system_instructions)

        target_room_options = room_io.RoomOptions(participant_identity="phone-b")

        if self.config.llm_provider == "gemini_realtime":
            realtime_llm = create_realtime_llm_provider(self.config, system_instructions)
            if realtime_llm:
                self.session = AgentSession(
                    llm=realtime_llm,
                    vad=vad,
                )
                await self.session.start(agent, room=self.room, room_options=target_room_options)
                if not self.ai_proxy_enabled:
                    self.set_ai_proxy_enabled(False)
                elif "phone-b" in (self.room.remote_participants or {}):
                    self._maybe_deliver_initial_greeting()
            else:
                logger.info("Gemini Live running in standby mode (GEMINI_API_KEY not configured).")
        else:
            # Cascaded STT -> LLM -> TTS pipeline (Ollama or OpenAI)
            llm = create_llm_provider(self.config, self.incident_context)

            stt, tts = None, None
            has_api_key = _is_valid_api_key(self.config.openai_api_key, "your_openai_or_compatible_api_key_here")
            if has_api_key:
                try:
                    stt = openai_plugin.STT()
                    tts = openai_plugin.TTS(voice=self.config.tts_voice)
                    logger.info("OpenAI STT and TTS initialized successfully.")
                except Exception as e:
                    logger.warning(f"Could not initialize OpenAI STT/TTS: {e}")
            else:
                logger.info("OpenAI STT/TTS running in standby mode (OPENAI_API_KEY not configured or set to mock).")

            if stt and llm and tts and vad:
                self.session = AgentSession(
                    stt=stt,
                    llm=llm,
                    tts=tts,
                    vad=vad,
                )
                await self.session.start(agent, room=self.room, room_options=target_room_options)
                if not self.ai_proxy_enabled:
                    self.set_ai_proxy_enabled(False)
                elif "phone-b" in (self.room.remote_participants or {}):
                    self._maybe_deliver_initial_greeting()
            else:
                logger.info("Agent joined room and is active on room WebRTC bus.")

    async def stop(self):
        """Stops the voice session and releases room resources cleanly."""
        if not self.is_running:
            return
        logger.info(f"Stopping voice agent session for event '{self.event_id}'")
        self.is_running = False

        if self.session:
            try:
                await self.session.aclose()
            except Exception as e:
                logger.debug(f"Session aclose notice: {e}")
            self.session = None

        if self.room:
            try:
                await self.room.disconnect()
            except Exception as e:
                logger.debug(f"Room disconnect notice: {e}")
            self.room = None

        logger.info(f"Agent session stopped cleanly for event '{self.event_id}'")


# ---------------------------------------------------------
# Agent Service Daemon (FastAPI Server)
# ---------------------------------------------------------

config = AgentConfig()
active_sessions: Dict[str, ActiveVoiceSession] = {}

app = FastAPI(
    title="AEGIS LiveKit Voice Agent Service",
    description="Dedicated AI Voice Agent runner and dispatcher for AEGIS emergency calls",
    version="1.0.0",
)


class DispatchRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=64)
    room_name: str = Field(min_length=1, max_length=100)
    token: Optional[str] = None


class DispatchResponse(BaseModel):
    status: str
    event_id: str
    room_name: str
    message: str


@app.get("/health")
def health_check():
    if config.llm_provider == "gemini_realtime":
        active_model = config.gemini_realtime_model
    elif config.llm_provider == "ollama":
        active_model = config.ollama_model
    else:
        active_model = config.llm_model

    return {
        "status": "healthy",
        "service": "aegis-voice-agent",
        "llm_provider": config.llm_provider,
        "llm_model": active_model,
        "active_sessions_count": len(active_sessions),
        "livekit_url": config.livekit_url,
    }


@app.get("/sessions")
def list_sessions():
    return {
        "active_sessions": [
            {
                "event_id": s.event_id,
                "room_name": s.room_name,
                "is_running": s.is_running,
                "joined_at": s.joined_at.isoformat(),
            }
            for s in active_sessions.values()
        ]
    }


@app.post("/dispatch", response_model=DispatchResponse, status_code=status.HTTP_202_ACCEPTED)
async def dispatch_agent(
    request: DispatchRequest,
    x_aegis_agent_secret: Optional[str] = Header(None),
):
    # Optional shared secret verification
    if config.agent_secret and x_aegis_agent_secret and x_aegis_agent_secret != config.agent_secret:
        raise HTTPException(status_code=403, detail="Unauthorized agent dispatch request")

    event_id = request.event_id.strip()
    room_name = request.room_name.strip()

    # Idempotency check: if session is already active for this event, do not create duplicate
    existing = active_sessions.get(event_id)
    if existing and existing.is_running:
        logger.info(f"Agent dispatch ignored: session already active for event '{event_id}'")
        return DispatchResponse(
            status="already_active",
            event_id=event_id,
            room_name=room_name,
            message="Voice agent is already active in this room.",
        )

    # Instantiate and start new active session asynchronously
    session = ActiveVoiceSession(event_id=event_id, room_name=room_name, config=config)
    session.is_running = True
    active_sessions[event_id] = session

    asyncio.create_task(_run_session_safely(session, request.token))

    return DispatchResponse(
        status="dispatched",
        event_id=event_id,
        room_name=room_name,
        message="Voice agent dispatched to room.",
    )


async def _run_session_safely(session: ActiveVoiceSession, token: Optional[str] = None):
    try:
        await session.start(token=token)
    except Exception as e:
        logger.error(f"Error during voice session execution for event '{session.event_id}': {e}")
    finally:
        # If session completed or disconnected, clean it up from active registry
        if not session.is_running:
            active_sessions.pop(session.event_id, None)


@app.post("/terminate/{event_id}")
async def terminate_agent(
    event_id: str,
    x_aegis_agent_secret: Optional[str] = Header(None),
):
    if config.agent_secret and x_aegis_agent_secret and x_aegis_agent_secret != config.agent_secret:
        raise HTTPException(status_code=403, detail="Unauthorized agent terminate request")

    clean_id = event_id.strip()
    session = active_sessions.pop(clean_id, None)
    if not session:
        return {"status": "not_found", "event_id": clean_id, "message": "No active session found for this event."}

    await session.stop()
    return {"status": "terminated", "event_id": clean_id, "message": "Agent session terminated cleanly."}


# ---------------------------------------------------------
# CLI Runner
# ---------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="AEGIS LiveKit AI Voice Agent")
    parser.add_argument("--server", action="store_true", help="Start the agent HTTP dispatch daemon on port 8080")
    parser.add_argument("--dev", action="store_true", help="Join a test room directly for local testing")
    parser.add_argument("--room", type=str, help="Room name to join directly")
    parser.add_argument("--event-id", type=str, default="dev-test-event", help="Event ID for direct join")

    args = parser.parse_args()

    if args.dev or args.room:
        room_name = args.room or config.test_room
        event_id = args.event_id
        logger.info(f"Starting standalone agent in direct mode for room '{room_name}' (Event: {event_id})")
        session = ActiveVoiceSession(event_id=event_id, room_name=room_name, config=config)

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(session.start())
            logger.info("Agent is running. Press Ctrl+C to stop.")
            loop.run_forever()
        except KeyboardInterrupt:
            logger.info("Stopping agent on user signal...")
            loop.run_until_complete(session.stop())
        finally:
            loop.close()
    else:
        # Default mode: Start agent dispatch service daemon
        logger.info(f"Starting AEGIS Voice Agent daemon on {config.agent_host}:{config.agent_port}...")
        uvicorn.run(app, host=config.agent_host, port=config.agent_port, log_level="info")


if __name__ == "__main__":
    main()
