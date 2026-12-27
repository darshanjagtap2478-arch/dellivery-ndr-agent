# Dellivery NDR Rescue Agent — India AI Open Round 2

Autonomous, multilingual Non-Delivery Report (NDR) resolution agent built with **FastAPI**, **Google Gemini (`gemini-3.5-flash-lite`)**, and **SQLite** for Dellivery Logistics.

- **Repository:** `https://github.com/darshanjagtap2478-arch/dellivery-ndr-agent`
- **Live Operations Console & API:** `https://dellivery-ndr-agent.onrender.com` *(update if Render assigns a suffix)*

---

## Core Architecture & Guardrails

1. **Deterministic Safety Fast-Paths (Zero LLM Cost):**
   - **Legal Opt-Out (`STOP` / `unsubscribe` / `bhejna band` / `நிறுத்து`):** Immediately triggers `tms.opt_out(awb)` and locks future messages (`OPTED_OUT`).
   - **Brand Guardrail:** Hard-blocks unauthorized discount, cashback, or refund promises before reaching the LLM.
   - **Abuse & Human Escalation:** Immediately closes abusive threads (`ESCALATED`) with zero TMS write-back, and honors explicit requests for a human specialist.
   - **Infinite-Loop Turn Cap:** Escalates cleanly after 6 customer turns.
2. **PII Redaction (`redact_pii`):**
   - Strips customer names and 10-digit Indian phone numbers before sending conversation history to Gemini. Raw shipment PII remains strictly in local SQLite storage.
3. **Multilingual Script Lock (`detect_target_language`):**
   - Initiates outreach in the customer's `preferred_language` (`en`, `hi`, `ta`) and dynamically locks every reply to the exact language/script of the customer's latest message (English, Hinglish, Hindi Devanagari, Tamil).
4. **Domain Validation & Two-Step Confirmation Gate:**
   - Enforces the 3-day re-delivery window (`0 <= day_offset <= 3`), blocks Sunday deliveries in IST (`weekday() == 6`), validates serviceable 6-digit pincodes via `tms.check_pincode()`, prevents prepaid switching on `₹0 COD` shipments, and requires explicit user confirmation before executing any TMS write-back (`schedule_reattempt`, `update_address`, `switch_to_prepaid`, `confirm_rto`).
5. **Idempotent Webhook Ingestion:**
   - `POST /webhook/ndr` deduplicates by `awb`, returning the existing thread on replay instead of creating duplicate records.

---

## API Endpoints

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Live NDR Operations Desk UI + Custom Scenario Builder |
| `GET` | `/health` | Service health check & `DRY_RUN` status |
| `POST` | `/webhook/ndr` | Ingest failed delivery webhook & trigger opening message |
| `POST` | `/chat/{awb}` | Process multi-turn customer reply & execute verified TMS action |
| `GET` | `/api/shipments` | Inspect shipment statuses, transcripts, and cumulative LLM cost |
| `GET` | `/docs` | Interactive OpenAPI / Swagger documentation |

---

## Local Setup

```bash
pip install -r requirements.txt
export GEMINI_API_KEY="your_api_key_here"
export DRY_RUN="true"
python -m uvicorn main:app --reload --port 8000
```
