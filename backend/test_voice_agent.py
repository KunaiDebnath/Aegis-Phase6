import os
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient

from main import app
from database import SessionLocal, Base, engine
from models import EmergencyEvent, VoiceAgentSession, CallInvitation


class TestVoiceAgentBackend(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)

    def test_dispatch_nonexistent_event_returns_404(self):
        fake_id = str(uuid.uuid4())
        resp = self.client.post("/api/calls/voice-agent/dispatch", json={
            "event_id": fake_id,
            "device_id": "phone-a",
        })
        self.assertEqual(resp.status_code, 404)
        self.assertIn("not found", resp.json().get("detail", ""))

    def test_dispatch_inactive_event_returns_400(self):
        event_id = str(uuid.uuid4())
        with SessionLocal() as db:
            ev = EmergencyEvent(
                id=event_id,
                idempotency_key=f"test-inactive-va-{uuid.uuid4()}",
                device_id="phone-a",
                status="resolved",
            )
            db.add(ev)
            db.commit()

        resp = self.client.post("/api/calls/voice-agent/dispatch", json={
            "event_id": event_id,
            "device_id": "phone-a",
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("not active", resp.json().get("detail", ""))

    def test_invalid_uuid_format_returns_422(self):
        resp = self.client.post("/api/calls/voice-agent/dispatch", json={
            "event_id": "malformed-id-1234",
            "device_id": "phone-a",
        })
        self.assertEqual(resp.status_code, 422)

    def test_successful_dispatch_and_idempotency(self):
        event_id = str(uuid.uuid4())
        with SessionLocal() as db:
            ev = EmergencyEvent(
                id=event_id,
                idempotency_key=f"test-active-va-{uuid.uuid4()}",
                device_id="phone-a",
                status="active",
                latitude=37.7749,
                longitude=-122.4194,
                location_accuracy_meters=8.0,
            )
            db.add(ev)
            db.commit()

        # 1. First dispatch
        resp1 = self.client.post("/api/calls/voice-agent/dispatch", json={
            "event_id": event_id,
            "device_id": "phone-a",
        })
        self.assertEqual(resp1.status_code, 202)
        data1 = resp1.json()
        self.assertEqual(data1["status"], "dispatched")
        self.assertEqual(data1["room_name"], f"emergency-{event_id}")
        session_id = data1["session_id"]

        # 2. Duplicate dispatch (idempotent)
        resp2 = self.client.post("/api/calls/voice-agent/dispatch", json={
            "event_id": event_id,
            "device_id": "phone-a",
        })
        self.assertEqual(resp2.status_code, 202)
        data2 = resp2.json()
        self.assertEqual(data2["status"], "already_active")
        self.assertEqual(data2["session_id"], session_id)

        # 3. Status endpoint
        status_resp = self.client.get(f"/api/calls/voice-agent/{event_id}/status")
        self.assertEqual(status_resp.status_code, 200)
        status_data = status_resp.json()
        self.assertTrue(status_data["has_session"])
        self.assertEqual(status_data["status"], "active")

        # 4. Context endpoint with valid secret
        secret = os.getenv("AEGIS_AGENT_SECRET", "aegis_agent_internal_secret_key_64")
        ctx_resp = self.client.get(
            f"/api/calls/voice-agent/{event_id}/context",
            headers={"X-Aegis-Agent-Secret": secret},
        )
        self.assertEqual(ctx_resp.status_code, 200)
        ctx_data = ctx_resp.json()
        self.assertEqual(ctx_data["event_id"], event_id)
        self.assertTrue(ctx_data["has_location"])
        self.assertAlmostEqual(ctx_data["latitude"], 37.7749)
        self.assertAlmostEqual(ctx_data["longitude"], -122.4194)
        self.assertFalse(ctx_data["responders_dispatched"])

        # 5. Context endpoint with invalid secret is rejected
        bad_ctx = self.client.get(
            f"/api/calls/voice-agent/{event_id}/context",
            headers={"X-Aegis-Agent-Secret": "wrong_secret"},
        )
        self.assertEqual(bad_ctx.status_code, 403)

        # 6. Terminate session
        term_resp = self.client.post(f"/api/calls/voice-agent/{event_id}/terminate")
        self.assertEqual(term_resp.status_code, 200)
        self.assertEqual(term_resp.json()["status"], "ended")

        # Verify underlying emergency event is STILL active!
        with SessionLocal() as db:
            ev_check = db.get(EmergencyEvent, event_id)
            self.assertEqual(ev_check.status, "active")

    def test_context_without_location(self):
        event_id = str(uuid.uuid4())
        with SessionLocal() as db:
            ev = EmergencyEvent(
                id=event_id,
                idempotency_key=f"test-no-loc-{uuid.uuid4()}",
                device_id="phone-a",
                status="active",
                latitude=None,
                longitude=None,
            )
            db.add(ev)
            db.commit()

        secret = os.getenv("AEGIS_AGENT_SECRET", "aegis_agent_internal_secret_key_64")
        ctx_resp = self.client.get(
            f"/api/calls/voice-agent/{event_id}/context",
            headers={"X-Aegis-Agent-Secret": secret},
        )
        self.assertEqual(ctx_resp.status_code, 200)
        ctx_data = ctx_resp.json()
        self.assertFalse(ctx_data["has_location"])
        self.assertIsNone(ctx_data["latitude"])
        self.assertIsNone(ctx_data["longitude"])


if __name__ == "__main__":
    unittest.main()
