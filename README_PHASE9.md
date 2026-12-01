# AEGIS Phase 9: LiveKit Conversational AI Voice Agent Integration

## 1. Overview & Architecture

AEGIS Phase 9 integrates a real-time conversational AI voice agent directly into the existing AEGIS LiveKit WebRTC emergency calling system. When a victim triggers SOS (manual button or continuous voice detection), the AI agent joins the active incident room (`emergency-{event_id}`) alongside the victim and guardian as a third audio participant.

### End-to-End System Topology

```mermaid
flowchart TD
    subgraph HumanParticipants["Physical Human Devices"]
        PA["Phone A (Requester / Victim)\n• LiveKitCallManager\n• MicrophoneCoordinator\n• VoiceSafetyService"]
        PB["Phone B (Guardian / Responder)\n• CallSignalingClient\n• LiveKitCallManager"]
    end

    subgraph LiveKitServer["Self-Hosted LiveKit Server (:7880)"]
        LK["LiveKit SFU\nRoom: emergency-{event_id}\nAudio Codec: Opus (UDP 50000-50100)"]
    end

    subgraph BackendCluster["AEGIS Backend (:8000)"]
        BE["FastAPI Backend\n• POST /api/emergencies\n• POST /api/calls/voice-agent/dispatch\n• GET /api/calls/voice-agent/{id}/context\n• WebSocket Signaling (:8000/ws/signaling)"]
        DB[("PostgreSQL DB\n• emergency_events\n• voice_agent_sessions")]
    end

    subgraph AgentService["AEGIS AI Voice Agent Service (:8080)"]
        AGENT["Standalone Python Voice Agent\n• Silero VAD (Voice Activity Detection)\n• OpenAI / Whisper STT\n• LLM Grounding (Grounded Incident Prompt)\n• OpenAI TTS (Alloy/Echo)"]
    end

    PA -->|1. Trigger SOS| BE
    PA -->|2. Join WebRTC Room| LK
    BE -->|3. Record Event & Session| DB
    BE -->|4. Carrier SMS & FCM Alerts| PB
    BE -->|5. Async HTTP /dispatch| AGENT
    AGENT -->|6. Fetch Grounded Context| BE
    AGENT -->|7. Join as 3rd Participant| LK
    PB -->|8. Accept Call & Join| LK
    LK <-->|Two-Way Multi-Party Audio| PA
    LK <-->|Two-Way Multi-Party Audio| PB
    LK <-->|Two-Way Audio + Spoken Responses| AGENT
```

---

## 2. Key Capabilities & Safety Guarantees

1. **Subsystem Isolation**:
   - Emergency telephony SMS and Firebase Cloud Messaging (FCM) push notifications are dispatched immediately upon SOS activation and **never** wait for the AI agent to boot, connect, or generate speech.
   - If the AI agent is offline or encounters an API error, the victim and guardian continue their two-way WebRTC audio call completely unaffected.
2. **Grounded Incident Context**:
   - The agent retrieves strictly verified incident records from `GET /api/calls/voice-agent/{event_id}/context`.
   - **No Hallucinations**: If GPS is missing or unverified, the agent explicitly says: *"I do not have a verified location recorded for this incident."*
   - **No False Claims**: The agent will **never** claim emergency services, police, or ambulances have been dispatched unless verified in the backend.
3. **Multi-Participant Android Integration**:
   - `LiveKitCallManager` tracks both human participants and the AI agent (`aegis-ai-agent`).
   - Requester and Guardian UI display real-time AI Safety Assistant status badges.
   - Preserves `MicrophoneCoordinator` mutual exclusion with Android `SpeechRecognizer`.
4. **Idempotent Dispatch**:
   - Retries or multiple SOS taps re-use the active session without launching duplicate agents.

---

## 3. Directory Layout & Key Files

| Path | Purpose |
| :--- | :--- |
| `agent/agent.py` | Standalone voice agent service daemon and CLI runner. |
| `agent/incident_context.py` | Verified incident data fetcher and emergency-constrained prompt generator. |
| `agent/requirements.txt` | LiveKit Agents SDK (v1.8.x), OpenAI plugin, Silero plugin, FastAPI, Uvicorn. |
| `agent/.env.example` | Template for agent environment configuration. |
| `agent/run-agent.ps1` | PowerShell launcher for the standalone voice agent. |
| `agent/test_agent.py` | 8 automated unit tests for token generation, prompt grounding, and dispatch idempotency. |
| `backend/main.py` | Added `/api/calls/voice-agent/*` endpoints (dispatch, status, terminate, context). |
| `backend/models.py` | Added `VoiceAgentSession` database model. |
| `backend/signaling.py` | Added `broadcast()` for multi-device WebSocket signaling. |
| `backend/test_voice_agent.py` | 5 automated unit tests for backend authorization, context isolation, and idempotency. |
| `app/.../AegisApi.kt` | Added Retrofit data classes and interface endpoints for voice agent API. |
| `app/.../LiveKitCallManager.kt` | Added multi-participant separation and observable agent presence state. |
| `app/.../EmergencyOrchestrator.kt` | Added non-blocking async dispatch of voice agent upon SOS trigger. |
| `app/.../ui/screens/*.kt` | Added AI Safety Assistant status indicators on Requester & Guardian screens. |
| `app/.../LiveKitCallingUnitTest.kt` | Added unit tests for agent state resets and data model validation. |

---

## 4. Setup and Run Guide

### 4.1 Prerequisites
- Python 3.12 (recommended for audio/native wheels) or Python 3.13
- Android Studio with JDK 17/21
- LiveKit Server Windows binary (`livekit/livekit-server.exe`)

### 4.2 Start Services in Separate Terminals

#### Terminal 1: LiveKit WebRTC Server
```powershell
cd C:\Users\HP\AndroidStudioProjects\AEGIS\livekit
.\run-livekit.ps1
```
*Port 7880 (Signaling), 7881 (TCP), 50000-50100 (UDP).*

#### Terminal 2: FastAPI Backend
```powershell
cd C:\Users\HP\AndroidStudioProjects\AEGIS\backend
.\run-backend.ps1
```
*Runs on port 8000.*

#### Terminal 3: AI Voice Agent Service
```powershell
cd C:\Users\HP\AndroidStudioProjects\AEGIS\agent
# If venv not yet created:
py -3.12 -m venv venv
.\venv\Scripts\pip.exe install -r requirements.txt

# Start agent service
.\run-agent.ps1
```
*Runs on port 8080.*

---

## 5. Environment Variables Reference

### `agent/.env` (Configured from `agent/.env.example`)
```env
LIVEKIT_URL=ws://127.0.0.1:7880
LIVEKIT_API_KEY=aegis_key
LIVEKIT_API_SECRET=aegis_dev_secret_key_for_livekit_safety_calling_32b
BACKEND_URL=http://127.0.0.1:8000
AEGIS_AGENT_SECRET=aegis_agent_internal_secret_key_64
OPENAI_API_KEY=your_openai_or_compatible_api_key_here
OPENAI_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
TTS_VOICE=alloy
AGENT_HOST=0.0.0.0
AGENT_PORT=8080
LOG_LEVEL=INFO
```

---

## 6. Automated Test Verification

All automated tests across all three subsystems pass cleanly:

1. **AI Voice Agent Tests**:
   ```powershell
   $env:PYTHONPATH="agent"
   agent\venv\Scripts\python.exe -m unittest discover -s agent -p "test_*.py"
   ```
   *Result: 8/8 tests passed (0.052s).*

2. **FastAPI Backend Tests**:
   ```powershell
   $env:PYTHONPATH="backend"
   backend\venv\Scripts\python.exe -m unittest discover -s backend -p "test_*.py"
   ```
   *Result: 57/57 tests passed (6.866s).*

3. **Android Unit Tests**:
   ```powershell
   $cleanPath = ($env:PATH -split ';' | Where-Object { $_ -notlike '*cmake.exe*' }) -join ';'
   $env:PATH = $cleanPath
   $env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"
   .\gradlew.bat testDebugUnitTest
   ```
   *Result: BUILD SUCCESSFUL (25 actionable tasks).*
