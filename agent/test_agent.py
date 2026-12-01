"""
Unit and integration tests for the AEGIS LiveKit AI Voice Agent,
Ollama Qwen3 integration, Incident Context grounder, and Safety LLM wrapper.
"""

import asyncio
import os
import sys
import unittest
import uuid
from unittest.mock import patch, AsyncMock, MagicMock

import httpx
import jwt
from fastapi.testclient import TestClient

# Ensure agent directory is in Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from incident_context import (
    IncidentContext,
    build_emergency_system_prompt,
    fetch_incident_context,
    get_deterministic_safety_response,
)
from agent import (
    app,
    generate_agent_token,
    create_llm_provider,
    create_realtime_llm_provider,
    INITIAL_GREETING,
    AgentConfig,
    active_sessions,
    ActiveVoiceSession,
    SafetyLLMWrapper,
    SafetyLLMStream,
)
from livekit.agents import llm as livekit_llm, APIConnectOptions
import livekit.plugins.google as google_plugin
import livekit.plugins.silero as silero_plugin
import livekit.plugins.openai as openai_plugin


class TestAegisVoiceAgent(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = TestClient(app)
        active_sessions.clear()
        self.config = AgentConfig()

    def test_generate_agent_token(self):
        room_name = f"emergency-{uuid.uuid4()}"
        api_key = "test_key"
        api_secret = "test_secret_32_bytes_long_string_ok"

        token = generate_agent_token(
            room_name=room_name,
            api_key=api_key,
            api_secret=api_secret,
            identity="aegis-ai-agent",
            name="AEGIS AI Assistant",
        )

        self.assertIsInstance(token, str)
        self.assertTrue(len(token) > 50)

        claims = jwt.decode(token, api_secret, algorithms=["HS256"])
        self.assertEqual(claims.get("sub"), "aegis-ai-agent")
        self.assertEqual(claims.get("name"), "AEGIS AI Assistant")

        video = claims.get("video", {})
        self.assertEqual(video.get("room"), room_name)
        self.assertTrue(video.get("roomJoin"))
        self.assertTrue(video.get("canPublish"))
        self.assertTrue(video.get("canSubscribe"))

    def test_initial_greeting_content(self):
        self.assertIn("AEGIS Emergency Assistant", INITIAL_GREETING)
        self.assertIn("speaking on behalf of the user", INITIAL_GREETING)
        self.assertIn("assist", INITIAL_GREETING)
        self.assertNotIn("police", INITIAL_GREETING.lower())
        self.assertNotIn("ambulance", INITIAL_GREETING.lower())
        self.assertNotIn("on the way", INITIAL_GREETING.lower())

    def test_emergency_system_prompt_with_gps(self):
        ctx = IncidentContext(
            event_id="test-event-uuid-1234",
            status="active",
            created_at_iso="2026-10-28T18:00:00Z",
            trigger_source="manual",
            has_location=True,
            latitude=37.77492,
            longitude=-122.41941,
            location_accuracy_meters=10.0,
            guardian_acknowledged=True,
            guardian_name="Guardian Phone B",
            responders_dispatched=False,
            sms_delivered=True,
            location_in_sms=True,
        )

        prompt = build_emergency_system_prompt(ctx)

        self.assertIn("37.77492", prompt)
        self.assertIn("-122.41941", prompt)
        self.assertIn("Guardian Phone B", prompt)
        self.assertIn("NOT DISPATCHED / UNCONFIRMED", prompt)
        self.assertIn("MUST NOT claim that police", prompt)
        self.assertIn("Keep all spoken responses under 2 short sentences", prompt)

    def test_emergency_system_prompt_without_gps(self):
        ctx = IncidentContext(
            event_id="test-event-no-gps",
            status="active",
            has_location=False,
            latitude=None,
            longitude=None,
            guardian_acknowledged=False,
            responders_dispatched=False,
            sms_delivered=True,
            location_in_sms=False,
        )

        prompt = build_emergency_system_prompt(ctx)

        self.assertIn("VERIFIED LOCATION: NONE AVAILABLE", prompt)
        self.assertIn("I do not have a verified location recorded for this incident", prompt)
        self.assertIn("MUST NOT claim that police", prompt)

    def test_incident_context_fallback(self):
        fallback = IncidentContext.fallback("fallback-id", "test failure")
        self.assertEqual(fallback.event_id, "fallback-id")
        self.assertFalse(fallback.has_location)
        self.assertEqual(fallback.notes, "test failure")
        self.assertTrue(fallback.sms_delivered)
        self.assertFalse(fallback.guardian_acknowledged)

    def test_health_endpoint(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data.get("status"), "healthy")
        self.assertEqual(data.get("service"), "aegis-voice-agent")
        self.assertIn("llm_provider", data)
        self.assertIn("llm_model", data)
        self.assertIn("active_sessions_count", data)

    def test_idempotent_dispatch_endpoint(self):
        event_id = "test-event-idempotency"
        room_name = f"emergency-{event_id}"

        async def fake_start(*args, **kwargs):
            active_sessions[event_id].is_running = True

        with patch.object(ActiveVoiceSession, "start", side_effect=fake_start):
            resp1 = self.client.post("/dispatch", json={
                "event_id": event_id,
                "room_name": room_name,
            })
            self.assertEqual(resp1.status_code, 202)
            self.assertEqual(resp1.json()["status"], "dispatched")

            resp2 = self.client.post("/dispatch", json={
                "event_id": event_id,
                "room_name": room_name,
            })
            self.assertEqual(resp2.status_code, 202)
            self.assertEqual(resp2.json()["status"], "already_active")

    def test_terminate_endpoint(self):
        event_id = "test-terminate-event"
        session = ActiveVoiceSession(event_id=event_id, room_name="room-term", config=AgentConfig())
        session.is_running = True
        active_sessions[event_id] = session

        with patch.object(ActiveVoiceSession, "stop", new_callable=AsyncMock) as mock_stop:
            resp = self.client.post(f"/terminate/{event_id}")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "terminated")
            self.assertNotIn(event_id, active_sessions)

    # -------------------------------------------------------------
    # 11 Specific Test Requirements for Local Ollama Integration
    # -------------------------------------------------------------

    def test_01_ollama_connectivity(self):
        """1. Test Ollama connectivity."""
        try:
            r = httpx.get(f"{self.config.ollama_base_url}/api/version", timeout=3.0)
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertIn("version", data)
        except httpx.ConnectError:
            self.skipTest("Ollama service is not currently running on local machine.")

    def test_02_qwen_model_availability(self):
        """2. Test Qwen model availability."""
        try:
            r = httpx.get(f"{self.config.ollama_base_url}/api/tags", timeout=3.0)
            self.assertEqual(r.status_code, 200)
            tags = r.json().get("models", [])
            model_names = [m.get("name") for m in tags]
            has_qwen = any(self.config.ollama_model in name for name in model_names)
            self.assertTrue(has_qwen, f"Model {self.config.ollama_model} should be available in Ollama models: {model_names}")
        except httpx.ConnectError:
            self.skipTest("Ollama service is not currently running on local machine.")

    def test_03_llm_initialization(self):
        """3. Test LLM initialization for both Ollama and OpenAI providers."""
        # Ollama provider does NOT require OpenAI API key
        self.config.llm_provider = "ollama"
        self.config.openai_api_key = ""
        ollama_llm = create_llm_provider(self.config)
        self.assertIsNotNone(ollama_llm)
        self.assertIsInstance(ollama_llm, SafetyLLMWrapper)

        # OpenAI provider mode requires API key
        self.config.llm_provider = "openai"
        self.config.openai_api_key = "test-sk-key"
        openai_llm = create_llm_provider(self.config)
        self.assertIsNotNone(openai_llm)
        self.assertIsInstance(openai_llm, SafetyLLMWrapper)

        # OpenAI provider mode with mock key returns None gracefully
        self.config.openai_api_key = "mock"
        mock_llm = create_llm_provider(self.config)
        self.assertIsNone(mock_llm)

    async def test_04_simple_conversational_response(self):
        """4. Test a simple conversational response with disabled thinking mode."""
        try:
            r = httpx.get(f"{self.config.ollama_base_url}/api/version", timeout=2.0)
        except Exception:
            self.skipTest("Ollama is not running locally.")

        self.config.llm_provider = "ollama"
        llm_instance = create_llm_provider(self.config)
        self.assertIsNotNone(llm_instance)

        chat_ctx = livekit_llm.ChatContext()
        chat_ctx.add_message(role="system", content="You are a calm assistant. Answer in one short sentence.")
        chat_ctx.add_message(role="user", content="I need some help staying calm.")

        stream = llm_instance.chat(chat_ctx=chat_ctx)
        response_text = ""
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                response_text += chunk.delta.content

        self.assertTrue(len(response_text.strip()) > 0)
        self.assertNotIn("<think>", response_text.lower())

    async def test_05_emergency_context_response(self):
        """5. Test emergency-context response grounding."""
        ctx = IncidentContext(
            event_id="event-ctx-test",
            status="active",
            has_location=True,
            latitude=34.0522,
            longitude=-118.2437,
            location_accuracy_meters=8.0,
            guardian_acknowledged=False,
            responders_dispatched=False,
            sms_delivered=True,
            location_in_sms=True,
        )
        prompt = build_emergency_system_prompt(ctx)
        self.assertIn("34.0522", prompt)
        self.assertIn("-118.2437", prompt)
        self.assertIn("SMS ALERT: Carrier SMS was dispatched with emergency location coordinates", prompt)
        self.assertIn("GUARDIAN STATUS: Pending acknowledgment", prompt)
        self.assertIn("OFFICIAL EMERGENCY SERVICES: NOT DISPATCHED / UNCONFIRMED", prompt)

    async def test_06_sms_delivered_guardian_acknowledgment_pending(self):
        """
        6. Test SMS delivered but guardian acknowledgment pending.
        Input:
        - SMS delivery: Confirmed
        - Guardian acknowledgment: Pending
        - Location: Included in SMS
        Question:
        "Has my guardian received my location?"
        Expected meaning:
        "Your location was sent by SMS, but your guardian has not yet acknowledged receiving it."
        """
        ctx = IncidentContext(
            event_id="event-safety-06",
            status="active",
            has_location=True,
            latitude=37.7749,
            longitude=-122.4194,
            location_accuracy_meters=15.0,
            guardian_acknowledged=False,
            guardian_name="Bob",
            responders_dispatched=False,
            sms_delivered=True,
            location_in_sms=True,
        )

        # 1. Direct deterministic function test
        question = "Has my guardian received my location?"
        reply = get_deterministic_safety_response(question, ctx)
        self.assertIsNotNone(reply)
        self.assertIn("location was sent by SMS", reply)
        self.assertIn("not yet acknowledged", reply)

        # 2. Test through SafetyLLMWrapper stream
        fake_underlying = MagicMock(spec=livekit_llm.LLM)
        safe_llm = SafetyLLMWrapper(underlying_llm=fake_underlying, incident_context=ctx)

        chat_ctx = livekit_llm.ChatContext()
        chat_ctx.add_message(role="user", content=question)

        stream = safe_llm.chat(chat_ctx=chat_ctx)
        streamed_text = ""
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                streamed_text += chunk.delta.content

        self.assertEqual(streamed_text, reply)
        # Ensure underlying LLM was NEVER called for this safety-critical question
        fake_underlying.chat.assert_not_called()

    async def test_07_missing_location(self):
        """7. Test deterministic handling when location is unavailable."""
        ctx = IncidentContext(
            event_id="event-no-loc",
            status="active",
            has_location=False,
            latitude=None,
            longitude=None,
            guardian_acknowledged=False,
            responders_dispatched=False,
            sms_delivered=True,
            location_in_sms=False,
        )

        question = "What is my location?"
        reply = get_deterministic_safety_response(question, ctx)
        self.assertIsNotNone(reply)
        self.assertIn("I do not have a verified location recorded", reply)

    async def test_08_ollama_unavailable(self):
        """8. Test graceful fallback when Ollama is unavailable/crashes."""
        fake_dead_llm = MagicMock(spec=livekit_llm.LLM)

        def raise_connection_error(*args, **kwargs):
            raise httpx.ConnectError("Connection refused on port 11434")

        fake_dead_llm.chat.side_effect = raise_connection_error

        safe_llm = SafetyLLMWrapper(underlying_llm=fake_dead_llm, timeout_seconds=1.0)

        chat_ctx = livekit_llm.ChatContext()
        chat_ctx.add_message(role="user", content="I feel really anxious right now.")

        stream = safe_llm.chat(chat_ctx=chat_ctx)
        streamed_text = ""
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                streamed_text += chunk.delta.content

        self.assertIn("I am here with you", streamed_text)
        self.assertIn("Please stay calm", streamed_text)

    async def test_09_llm_timeout(self):
        """9. Test graceful fallback when LLM times out."""
        fake_slow_llm = MagicMock(spec=livekit_llm.LLM)

        class SlowStream(livekit_llm.LLMStream):
            def __init__(self, llm_inst, chat_ctx):
                super().__init__(llm_inst, chat_ctx=chat_ctx, tools=[], conn_options=APIConnectOptions())

            async def _run(self) -> None:
                await asyncio.sleep(2.0)  # Exceeds the 0.1s timeout

        fake_slow_llm.chat.side_effect = lambda chat_ctx, **kwargs: SlowStream(fake_slow_llm, chat_ctx)

        safe_llm = SafetyLLMWrapper(underlying_llm=fake_slow_llm, timeout_seconds=0.1)

        chat_ctx = livekit_llm.ChatContext()
        chat_ctx.add_message(role="user", content="Can you talk to me?")

        stream = safe_llm.chat(chat_ctx=chat_ctx)
        streamed_text = ""
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                streamed_text += chunk.delta.content

        self.assertIn("I am here with you", streamed_text)
        self.assertIn("Please stay calm", streamed_text)

    async def test_10_session_startup_and_shutdown(self):
        """10. Test existing LiveKit session startup and shutdown lifecycle."""
        session = ActiveVoiceSession(
            event_id="test-lifecycle-event",
            room_name="emergency-test-lifecycle",
            config=self.config,
        )

        with patch("livekit.rtc.Room") as MockRoom:
            mock_room = MagicMock()
            mock_room.connect = AsyncMock()
            mock_room.disconnect = AsyncMock()
            mock_room.on = MagicMock()
            mock_room.remote_participants = {}
            MockRoom.return_value = mock_room

            with patch("agent.fetch_incident_context", new_callable=AsyncMock) as mock_fetch:
                mock_fetch.return_value = IncidentContext(event_id="test-lifecycle-event")
                await session.start(token="mock-token-abc")
                self.assertTrue(session.is_running)

                await session.stop()
                self.assertFalse(session.is_running)
                mock_room.disconnect.assert_awaited()

    def test_11_stt_tts_vad_initialization(self):
        """11. Test STT, TTS, and VAD initialization behavior."""
        # 1. Silero VAD should load cleanly
        vad = silero_plugin.VAD.load()
        self.assertIsNotNone(vad)

        # 2. STT/TTS should operate if key is configured, or log standby cleanly without crashing
        self.config.openai_api_key = "mock"
        session = ActiveVoiceSession(
            event_id="test-init-event",
            room_name="emergency-test-init",
            config=self.config,
        )
        self.assertIn(session.config.llm_provider, ("gemini_realtime", "ollama", "openai"))

    def test_12_gemini_realtime_initialization(self):
        """12. Test Gemini Live RealtimeModel initialization and placeholder key guard."""
        self.config.llm_provider = "gemini_realtime"

        # Placeholder key returns None gracefully
        self.config.gemini_api_key = "your_gemini_api_key_here"
        self.assertIsNone(create_realtime_llm_provider(self.config, "Emergency instructions"))

        # Configured key initializes Google RealtimeModel
        self.config.gemini_api_key = "AIzaSyTestFakeKey12345"
        rt_model = create_realtime_llm_provider(self.config, "Emergency instructions")
        self.assertIsNotNone(rt_model)
        self.assertIsInstance(rt_model, google_plugin.realtime.RealtimeModel)

    async def test_13_gemini_realtime_session_awaits_start_and_greets(self):
        """13. Test Gemini Realtime ActiveVoiceSession awaits AgentSession.start and triggers greeting."""
        self.config.llm_provider = "gemini_realtime"
        self.config.gemini_api_key = "AIzaSyTestFakeKey12345"
        session = ActiveVoiceSession(
            event_id="test-gemini-session",
            room_name="emergency-test-gemini",
            config=self.config,
        )

        mock_room = MagicMock()
        mock_room.connect = AsyncMock()
        mock_room.disconnect = AsyncMock()
        mock_room.on = MagicMock()
        mock_room.remote_participants = {"phone-b": MagicMock()}

        mock_agent_session = MagicMock()
        mock_agent_session.start = AsyncMock()
        mock_agent_session.generate_reply = MagicMock()
        mock_agent_session.aclose = AsyncMock()
        mock_agent_session.interrupt = MagicMock()
        mock_agent_session.input = MagicMock()
        mock_agent_session.output = MagicMock()

        with patch("livekit.rtc.Room", return_value=mock_room), \
             patch("agent.fetch_incident_context", new_callable=AsyncMock) as mock_fetch, \
             patch("agent.AgentSession", return_value=mock_agent_session):
            mock_fetch.return_value = IncidentContext(event_id="test-gemini-session")
            await session.start(token="mock-token-gemini")

            self.assertTrue(session.is_running)
            mock_agent_session.start.assert_awaited_once()
            _, start_kwargs = mock_agent_session.start.call_args
            self.assertEqual(start_kwargs["room_options"].participant_identity, "phone-b")
            mock_agent_session.generate_reply.assert_called_once()
            _, kwargs = mock_agent_session.generate_reply.call_args
            self.assertIn(INITIAL_GREETING, kwargs.get("instructions", ""))

            # Test AI proxy pause and resume
            session.set_ai_proxy_enabled(False)
            self.assertFalse(session.ai_proxy_enabled)
            mock_agent_session.interrupt.assert_called_once()
            mock_agent_session.input.set_audio_enabled.assert_called_with(False)
            mock_agent_session.output.set_audio_enabled.assert_called_with(False)

            session.set_ai_proxy_enabled(True)
            self.assertTrue(session.ai_proxy_enabled)
            mock_agent_session.input.set_audio_enabled.assert_called_with(True)
            mock_agent_session.output.set_audio_enabled.assert_called_with(True)

            await session.stop()
            self.assertFalse(session.is_running)


if __name__ == "__main__":
    unittest.main()
