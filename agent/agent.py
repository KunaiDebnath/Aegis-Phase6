"""
AEGIS Voice Agent - Real-time Conversational Voice Assistant for LiveKit Calls.
Joins emergency LiveKit rooms, transcribes participant audio, provides grounded
responses using verified backend incident context, and synthesizes calm emergency speech.
"""

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header, status
from pydantic import BaseModel, Field
import uvicorn

import livekit.api as livekit_api
from livekit import rtc
from livekit.agents import Agent
from livekit.agents.voice import AgentSession
import livekit.plugins.openai as openai_plugin
import livekit.plugins.silero as silero_plugin

from incident_context import fetch_incident_context, build_emergency_system_prompt, IncidentContext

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
    "This is the AEGIS Emergency Assistant. I have joined your emergency voice session. "
    "How can I assist you right now?"
)


class AgentConfig:
    def __init__(self):
        self.livekit_url = os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880")
        self.livekit_api_key = os.getenv("LIVEKIT_API_KEY", "aegis_key")
        self.livekit_api_secret = os.getenv("LIVEKIT_API_SECRET", "aegis_dev_secret_key_for_livekit_safety_calling_32b")
        self.backend_url = os.getenv("BACKEND_URL", "http://127.0.0.1:8000")
        self.agent_secret = os.getenv("AEGIS_AGENT_SECRET", "aegis_agent_internal_secret_key_64")
        self.openai_api_key = os.getenv("OPENAI_API_KEY", "")
        self.openai_base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        self.llm_model = os.getenv("LLM_MODEL", "gpt-4o-mini")
        self.tts_voice = os.getenv("TTS_VOICE", "alloy")
        self.agent_host = os.getenv("AGENT_HOST", "0.0.0.0")
        self.agent_port = int(os.getenv("AGENT_PORT", "8080"))
        self.connect_timeout = float(os.getenv("AGENT_CONNECT_TIMEOUT_SECONDS", "15"))
        self.test_room = os.getenv("AGENT_TEST_ROOM", "emergency-test-room")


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

        # 4. Initialize Voice Pipeline (STT, LLM, TTS, VAD)
        # Use OpenAI plugin if API key available; otherwise fallback cleanly
        has_api_key = bool(self.config.openai_api_key and self.config.openai_api_key.strip() != "mock")
        if has_api_key:
            try:
                vad = silero_plugin.VAD.load()
                stt = openai_plugin.STT()
                llm = openai_plugin.LLM(
                    model=self.config.llm_model,
                    base_url=self.config.openai_base_url,
                )
                tts = openai_plugin.TTS(voice=self.config.tts_voice)
                logger.info("LiveKit OpenAI & Silero voice pipeline initialized successfully.")
            except Exception as e:
                logger.warning(f"Could not initialize live voice pipeline: {e}. Running in standby mode.")
                vad, stt, llm, tts = None, None, None, None
        else:
            logger.info("Running in development/standby mode (OPENAI_API_KEY not configured or set to mock).")
            vad, stt, llm, tts = None, None, None, None

        # 5. Create AgentSession and deliver initial greeting
        agent = Agent(instructions=system_instructions)
        if stt and llm and tts and vad:
            self.session = AgentSession(
                stt=stt,
                llm=llm,
                tts=tts,
                vad=vad,
            )
            self.session.start(agent, room=self.room)
            # Automatic calm emergency greeting
            try:
                logger.info("Delivering initial emergency greeting to room...")
                self.session.say(INITIAL_GREETING, allow_interruptions=True)
            except Exception as e:
                logger.warning(f"Error speaking initial greeting: {e}")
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
    return {
        "status": "healthy",
        "service": "aegis-voice-agent",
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
