"""
Unit tests for the AEGIS LiveKit AI Voice Agent and Incident Context grounder.
"""

import os
import unittest
import uuid
import jwt
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient

from incident_context import (
    IncidentContext,
    build_emergency_system_prompt,
    fetch_incident_context,
)
from agent import (
    app,
    generate_agent_token,
    INITIAL_GREETING,
    AgentConfig,
    active_sessions,
    ActiveVoiceSession,
)


class TestAegisVoiceAgent(unittest.TestCase):

    def setUp(self):
        self.client = TestClient(app)
        active_sessions.clear()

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
        self.assertIn("emergency voice session", INITIAL_GREETING)
        self.assertIn("assist", INITIAL_GREETING)
        # Verify it doesn't make unverified claims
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
        )

        prompt = build_emergency_system_prompt(ctx)

        self.assertIn("37.77492", prompt)
        self.assertIn("-122.41941", prompt)
        self.assertIn("Guardian Phone B", prompt)
        self.assertIn("NOT DISPATCHED / UNCONFIRMED", prompt)
        self.assertIn("MUST NOT claim that police, an ambulance, or emergency services are on the way", prompt)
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

    def test_health_endpoint(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data.get("status"), "healthy")
        self.assertEqual(data.get("service"), "aegis-voice-agent")
        self.assertIn("active_sessions_count", data)

    def test_idempotent_dispatch_endpoint(self):
        event_id = "test-event-idempotency"
        room_name = f"emergency-{event_id}"

        async def fake_start(*args, **kwargs):
            active_sessions[event_id].is_running = True

        # 1. First dispatch
        with patch.object(ActiveVoiceSession, "start", side_effect=fake_start):
            resp1 = self.client.post("/dispatch", json={
                "event_id": event_id,
                "room_name": room_name,
            })
            self.assertEqual(resp1.status_code, 202)
            self.assertEqual(resp1.json()["status"], "dispatched")

            # 2. Second dispatch while active (idempotency check)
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


if __name__ == "__main__":
    unittest.main()
