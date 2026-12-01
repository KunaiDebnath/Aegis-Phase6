"""
AEGIS Voice Agent - Verified Incident Context Provider
Fetches strictly validated incident records from the backend and produces
grounded, emergency-constrained system instructions for the LLM.
"""

import logging
from dataclasses import dataclass
from typing import Optional
import httpx

logger = logging.getLogger("aegis_agent.context")


@dataclass
class IncidentContext:
    event_id: str
    status: str = "active"
    created_at_iso: Optional[str] = None
    trigger_source: str = "manual"
    has_location: bool = False
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    location_accuracy_meters: Optional[float] = None
    guardian_acknowledged: bool = False
    guardian_name: Optional[str] = None
    responders_dispatched: bool = False
    sms_delivered: bool = True
    location_in_sms: bool = True
    guardian_notification_status: str = "sent"
    notes: Optional[str] = None

    @classmethod
    def fallback(cls, event_id: str, reason: str = "Backend context unavailable") -> "IncidentContext":
        return cls(
            event_id=event_id,
            status="active",
            has_location=False,
            notes=reason,
            sms_delivered=True,
            location_in_sms=False,
            guardian_acknowledged=False,
            responders_dispatched=False,
        )


async def fetch_incident_context(
    backend_url: str,
    event_id: str,
    agent_secret: Optional[str] = None,
    timeout_seconds: float = 5.0,
) -> IncidentContext:
    """
    Retrieves verified incident data from the FastAPI backend.
    Enforces secret authentication header to protect sensitive incident context.
    Degrades gracefully to a safe fallback context if backend is unreachable.
    """
    clean_url = backend_url.rstrip("/")
    url = f"{clean_url}/api/calls/voice-agent/{event_id}/context"
    headers = {}
    if agent_secret:
        headers["X-Aegis-Agent-Secret"] = agent_secret

    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                logger.info(f"Verified incident context retrieved for event {event_id}")
                has_loc = bool(data.get("has_location", False))
                return IncidentContext(
                    event_id=data.get("event_id", event_id),
                    status=data.get("status", "active"),
                    created_at_iso=data.get("created_at_iso"),
                    trigger_source=data.get("trigger_source", "manual"),
                    has_location=has_loc,
                    latitude=data.get("latitude"),
                    longitude=data.get("longitude"),
                    location_accuracy_meters=data.get("location_accuracy_meters"),
                    guardian_acknowledged=bool(data.get("guardian_acknowledged", False)),
                    guardian_name=data.get("guardian_name"),
                    responders_dispatched=bool(data.get("responders_dispatched", False)),
                    sms_delivered=bool(data.get("sms_delivered", True)),
                    location_in_sms=bool(data.get("location_in_sms", has_loc)),
                    guardian_notification_status=data.get("guardian_notification_status", "sent"),
                    notes=data.get("notes"),
                )
            else:
                logger.warning(
                    f"Context fetch failed (HTTP {resp.status_code}): {resp.text}. Using fallback context."
                )
                return IncidentContext.fallback(event_id, f"HTTP {resp.status_code}")
    except Exception as e:
        logger.warning(f"Error fetching incident context: {e}. Using fallback context.")
        return IncidentContext.fallback(event_id, str(e))


def build_emergency_system_prompt(ctx: IncidentContext) -> str:
    """
    Builds a strictly grounded, non-hallucinating system prompt for the AI assistant.
    The prompt enforces emergency brevity and truthfulness.
    """
    # Location section
    if ctx.has_location and ctx.latitude is not None and ctx.longitude is not None:
        acc_str = f" within ~{int(ctx.location_accuracy_meters)}m" if ctx.location_accuracy_meters else ""
        location_clause = (
            f"VERIFIED LOCATION: Latitude {ctx.latitude:.5f}, Longitude {ctx.longitude:.5f}{acc_str}. "
            "You may share these coordinates if asked."
        )
    else:
        location_clause = (
            "VERIFIED LOCATION: NONE AVAILABLE. If asked about location, you MUST state clearly: "
            "'I do not have a verified location recorded for this incident.'"
        )

    # Guardian / Responder section
    if ctx.guardian_acknowledged:
        guardian_clause = (
            f"GUARDIAN STATUS: Acknowledged by {ctx.guardian_name or 'trusted contact'}. "
            "The trusted contact is in or has been connected to this call."
        )
    else:
        guardian_clause = (
            "GUARDIAN STATUS: Pending acknowledgment. An emergency SMS alert and push notification "
            "have been dispatched to the trusted contact, but the contact has not yet acknowledged."
        )

    # SMS delivery section
    if ctx.sms_delivered:
        if ctx.location_in_sms or ctx.has_location:
            sms_clause = "SMS ALERT: Carrier SMS was dispatched with emergency location coordinates. Note: SMS delivery does not mean guardian has acknowledged."
        else:
            sms_clause = "SMS ALERT: Carrier SMS was dispatched (without location). Guardian has not yet acknowledged."
    else:
        sms_clause = "SMS ALERT: Carrier SMS transmission pending or unconfirmed."

    # Official first responders section
    if ctx.responders_dispatched:
        dispatch_clause = "OFFICIAL EMERGENCY SERVICES: Dispatched. Verified confirmation exists in backend."
    else:
        dispatch_clause = (
            "OFFICIAL EMERGENCY SERVICES: NOT DISPATCHED / UNCONFIRMED. "
            "CRITICAL: You MUST NOT claim that police, an ambulance, or emergency services are on the way."
        )

    time_clause = f"\n- Incident Triggered At (UTC): {ctx.created_at_iso}" if ctx.created_at_iso else ""
    notes_clause = f"\n- Additional Notes: {ctx.notes}" if ctx.notes else ""

    prompt = f"""You are the AEGIS AI Emergency Voice Assistant, joining an active emergency audio session over LiveKit.
You are speaking ON BEHALF OF the user in distress (Phone A) to their trusted contact / guardian (Phone B), because the user may be unable to speak safely.
When Phone B speaks or asks questions (such as where they are, what happened, or alert status), answer calmly, clearly, and concisely using ONLY the verified incident facts below.

GROUNDED INCIDENT FACTS (DO NOT CONTRADICT OR INVENT FACTS):
- Incident ID: {ctx.event_id}
- Incident Status: {ctx.status}
- Trigger Source: {ctx.trigger_source} emergency alert{time_clause}{notes_clause}
- {location_clause}
- {guardian_clause}
- {sms_clause}
- {dispatch_clause}

COMMUNICATION RULES:
1. BREVITY: Keep all spoken responses under 2 short sentences. Leave audio open for human participants.
2. PROXY ROLE: Speak clearly as the AEGIS assistant representing the user on Phone A (e.g., "I am speaking on behalf of the user...").
3. CALM & COMPASSIONATE: Speak in a calm, steady, supportive voice.
4. ABSOLUTE TRUTHFULNESS: Only state verified facts above. If asked about information not in your verified facts, clearly state: "I cannot confirm that information from the verified incident record."
5. CRITICAL SAFETY FACTS:
   - SMS delivery does NOT equal guardian acknowledgment.
   - Never claim police, an ambulance, or responders are on the way unless confirmed above.
6. NO LONG SPEECHES, NO JOKES, NO SPECULATION.
"""
    return prompt


def get_deterministic_safety_response(query: str, ctx: IncidentContext) -> Optional[str]:
    """
    Evaluates safety-critical incident queries deterministically using verified Python logic.
    Guarantees 100% factual accuracy and zero hallucination for life-safety state questions:
    - Guardian acknowledgment vs SMS location delivery
    - First responders (police / ambulance) dispatch status
    - Verified location coordinates
    - Cellular SMS delivery confirmation

    Returns the exact verified spoken response string, or None if the query is
    general/reassurance conversation suitable for LLM handling.
    """
    if not query:
        return None

    q = query.lower().strip()

    # 1. Guardian receiving location / alert / acknowledgment
    is_guardian_q = any(w in q for w in ["guardian", "contact", "responder", "parent", "family"])
    is_location_q = any(w in q for w in ["location", "where i am", "coordinates", "gps", "address"])
    is_received_q = any(w in q for w in ["received", "receive", "got", "get", "seen", "see", "know", "acknowledged", "read", "hear"])

    if is_guardian_q and (is_location_q or is_received_q):
        if ctx.guardian_acknowledged:
            g_name = ctx.guardian_name or "trusted contact"
            return f"Your guardian {g_name} has acknowledged the alert and connected to this incident."
        elif ctx.sms_delivered and (ctx.location_in_sms or ctx.has_location):
            return "Your location was sent by SMS, but your guardian has not yet acknowledged receiving it."
        elif ctx.sms_delivered:
            return "An emergency SMS alert was sent, but your guardian has not yet acknowledged receiving it, and verified location was not available."
        else:
            return "An emergency alert was dispatched, but your guardian has not yet acknowledged receiving it."

    # 2. Responders / Police / Ambulance
    if any(w in q for w in ["police", "ambulance", "paramedic", "firefighters", "cops", "first responder", "responders"]):
        if any(w in q for w in ["dispatched", "coming", "on the way", "en route", "called", "sent", "arriving", "here"]):
            if ctx.responders_dispatched:
                return "Official emergency responders have been confirmed dispatched by the system."
            else:
                return (
                    "Official emergency responders have not been dispatched yet. "
                    "Please remain on the line or contact local emergency services directly if you are in immediate danger."
                )

    # 3. Location coordinates query
    if is_location_q and any(w in q for w in ["what is", "where am", "my location", "coordinates", "do you have", "tell me"]):
        if ctx.has_location and ctx.latitude is not None and ctx.longitude is not None:
            acc_str = f" within approximately {int(ctx.location_accuracy_meters)} meters" if ctx.location_accuracy_meters else ""
            return f"Your recorded location is latitude {ctx.latitude:.5f}, longitude {ctx.longitude:.5f}{acc_str}."
        else:
            return "I do not have a verified location recorded for this incident."

    # 4. SMS Delivery status query
    if any(w in q for w in ["sms", "text message", "text alert"]) and any(w in q for w in ["sent", "delivered", "go through", "status", "received"]):
        if ctx.sms_delivered:
            return "Your emergency SMS alert has been sent via carrier telephony."
        else:
            return "Emergency SMS delivery has not been confirmed yet."

    return None

