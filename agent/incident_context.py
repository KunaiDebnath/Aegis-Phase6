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
    notes: Optional[str] = None

    @classmethod
    def fallback(cls, event_id: str, reason: str = "Backend context unavailable") -> "IncidentContext":
        return cls(
            event_id=event_id,
            status="active",
            has_location=False,
            notes=reason,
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
                return IncidentContext(
                    event_id=data.get("event_id", event_id),
                    status=data.get("status", "active"),
                    created_at_iso=data.get("created_at_iso"),
                    trigger_source=data.get("trigger_source", "manual"),
                    has_location=bool(data.get("has_location", False)),
                    latitude=data.get("latitude"),
                    longitude=data.get("longitude"),
                    location_accuracy_meters=data.get("location_accuracy_meters"),
                    guardian_acknowledged=bool(data.get("guardian_acknowledged", False)),
                    guardian_name=data.get("guardian_name"),
                    responders_dispatched=bool(data.get("responders_dispatched", False)),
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
            "have been dispatched to the trusted contact."
        )

    # Official first responders section
    if ctx.responders_dispatched:
        dispatch_clause = "OFFICIAL EMERGENCY SERVICES: Dispatched. Verified confirmation exists in backend."
    else:
        dispatch_clause = (
            "OFFICIAL EMERGENCY SERVICES: NOT DISPATCHED / UNCONFIRMED. "
            "CRITICAL: You MUST NOT claim that police, an ambulance, or emergency services are on the way."
        )

    prompt = f"""You are the AEGIS AI Emergency Voice Assistant, joining an active emergency audio session over LiveKit.
Your role is to assist the user (victim or guardian) calmly, clearly, and concisely during an emergency.

GROUNDED INCIDENT FACTS (DO NOT CONTRADICT OR INVENT FACTS):
- Incident ID: {ctx.event_id}
- Incident Status: {ctx.status}
- Trigger Source: {ctx.trigger_source} emergency alert
- {location_clause}
- {guardian_clause}
- {dispatch_clause}

COMMUNICATION RULES:
1. BREVITY: Keep all spoken responses under 2 short sentences. Leave audio open for human participants.
2. CALM & COMPASSIONATE: Speak in a calm, steady, supportive voice. Reassure the user to stay safe and remain on the line.
3. ABSOLUTE TRUTHFULNESS: Only state verified facts above. If asked about information not in your verified facts, clearly state: "I cannot confirm that information from the verified incident record."
4. SAFETY FIRST: If the user is in immediate physical danger, remind them to find a secure shelter or move away from hazard if safe to do so.
5. NO LONG SPEECHES, NO JOKES, NO SPECULATION.
"""
    return prompt
