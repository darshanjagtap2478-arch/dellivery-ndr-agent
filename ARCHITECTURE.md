# System Architecture — Dellivery NDR Rescue Agent

## 1. High-Level Flow
1. **Webhook Ingestion (POST /webhook/ndr):** Receives failed delivery events, persists raw order/customer payload in local SQLite (
dr_rescue.db) keyed by wb (idempotent primary key), and sends a localized opening message.
2. **Deterministic Guardrail Layer (gent.py):** Before invoking Gemini, regex & calendar gates handle legal STOP opt-outs, human escalation requests, profanity/abuse (zero TMS write-back), discount/refund bans, and turn limits at ₹0.00 LLM cost.
3. **PII Redaction & Script Locking:** Customer names and 10-digit phone numbers are stripped (edact_pii) before sending conversation history to gemini-3.5-flash-lite (	emperature=0.0), while Python locks the output language/script to the customer's latest message.
4. **Two-Step Confirmation & TMS Write-Back (TMSBridge + TMSClient):** Proposed actions (eattempt, ddress_update, prepaid, to) require an explicit confirmation turn (yes) and pass IST calendar validation (no Sundays, 0–3 day window) before executing idempotent, rate-paced API calls to the Dellivery TMS sandbox.

## 2. Production Next Steps
- Migrate SQLite (
dr_rescue.db) to managed PostgreSQL with Redis webhook queues for horizontal scaling.
- Connect official WhatsApp Business Cloud API webhooks and automated Razorpay/UPI payment link generation.
