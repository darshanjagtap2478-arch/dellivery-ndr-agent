import json
import os
import re
from datetime import datetime, timedelta, timezone
from google import genai
from google.genai import types

GEMINI_MODEL = "gemini-3.5-flash-lite"
IST = timezone(timedelta(hours=5, minutes=30))

STOP_PATTERNS = re.compile(r"\b(stop|unsubscribe|bhejna band|mat bhejo|நிறுத்து)\b", re.I)
ABUSE_PATTERNS = re.compile(
    r"\b(idiot|useless|stupid|fuck|fucking|shit|asshole|bitch|bastard|pagal|bekaar|bekar|bakwas|chutiya|madarchod|behenchod|bhosdike|harami|kamina|पगला|बेकार|चूतिया|हरामी|பயனற்ற)\b",
    re.I,
)
PROMISE_PATTERNS = re.compile(r"\b(discount|off|refund|cashback|free delivery|छूट|रिफंड|தள்ளுபடி)\b", re.I)
HUMAN_PATTERNS = re.compile(
    r"\b(human|real person|live agent|customer care|customer support|executive|representative|manager|supervisor|speak to someone|talk to someone|insaan|aadmi)\b",
    re.I,
)
SUNDAY_PATTERNS = re.compile(r"\b(sunday|ravivar|रविवार|ஞாயிறு)\b", re.I)
CONFIRM_WORDS = re.compile(
    r"\b(yes|yeah|yep|yup|sure|confirm|confirmed|proceed|go ahead|correct|right|ok|okay|haan|ha|hanji|sahi|kar do|kardo|ஆம்|சரி)\b",
    re.I,
)

def detect_target_language(text: str) -> str:
    if re.search(r"[\u0B80-\u0BFF]", text):
        return "Tamil (in Tamil script)"
    if re.search(r"[\u0900-\u097F]", text):
        return "Hindi (in Devanagari script)"
    if re.search(r"\b(kal|aaj|shaam|subah|dopahar|karo|kardo|bhejo|nahi|haan|mera|pata|chahiye|hai|hain|ko|se)\b", text, re.I):
        return "Hinglish (Hindi words written in English/Roman alphabet)"
    return "English (100% clean English)"

def redact_pii(text: str, customer_name: str = "", phone: str = "") -> str:
    clean = text or ""
    if phone:
        clean = clean.replace(phone, "[PHONE_REDACTED]")
    clean = re.sub(r"\b[6-9]\d{9}\b", "[PHONE_REDACTED]", clean)
    if customer_name:
        for part in customer_name.split():
            if len(part) > 2:
                clean = re.sub(rf"\b{re.escape(part)}\b", "[CUSTOMER]", clean, flags=re.I)
    return clean

def opening_message(shipment: dict) -> str:
    lang = (shipment.get("customer", {}).get("preferred_language") or "en").lower()
    brand = shipment.get("brand", "your brand")
    reason = shipment.get("reason_code", "CUSTOMER_NOT_REACHABLE")
    cod = shipment.get("cod_amount", "")

    if lang == "hi":
        if reason == "COD_NOT_READY":
            return f"नमस्ते! {brand} का ₹{cod} COD ऑर्डर कैश तैयार न होने से डिलीवर नहीं हो पाया। क्या आप ऑनलाइन UPI से पेमेंट करना चाहेंगे या री-डिलीवरी स्लॉट चुनना चाहेंगे?"
        if reason == "ADDRESS_ISSUE":
            return f"नमस्ते! {brand} ऑर्डर के लिए पूरा पता (मकान नंबर, लैंडमार्क और 6-अंकों का पिनकोड) भेज दीजिए ताकि हम दोबारा डिलीवरी भेज सकें।"
        if reason == "CUSTOMER_REFUSED":
            return f"नमस्ते! {brand} ऑर्डर दरवाज़े पर मना कर दिया गया। क्या आप री-डिलीवरी चाहेंगे या ऑर्डर रद्द (RTO) कर दें?"
        return f"नमस्ते! {brand} का ऑर्डर डिलीवर नहीं हो पाया। कृपया अगले 3 दिनों (रविवार छोड़कर) में सुबह, दोपहर या शाम का समय बताएं।"

    if lang == "ta":
        if reason == "COD_NOT_READY":
            return f"வணக்கம்! {brand} ₹{cod} COD ஆர்டர் பணம் தயாராக இல்லாததால் டெலிவரி ஆகவில்லை. ஆன்லைனில் (UPI) செலுத்த விரும்புகிறீர்களா அல்லது மறு டெலிவரி நேரம் வேண்டுமா?"
        if reason == "ADDRESS_ISSUE":
            return f"வணக்கம்! {brand} ஆர்டருக்கு வீட்டு எண், அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடு அனுப்பவும்."
        if reason == "CUSTOMER_REFUSED":
            return f"வணக்கம்! {brand} ஆர்டர் நிராகரிக்கப்பட்டது. மறு டெலிவரி வேண்டுமா அல்லது ரத்து (RTO) செய்யலாமா?"
        return f"வணக்கம்! {brand} ஆர்டர் டெலிவரி ஆகவில்லை. அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) காலை, மதியம் அல்லது மாலை நேரம் தெரிவிக்கவும்."

    if reason == "COD_NOT_READY":
        return f"Hi! Your {brand} COD order (₹{cod}) could not be delivered as cash wasn't ready. Would you like a UPI payment link to pay online, or prefer a re-delivery slot?"
    if reason == "ADDRESS_ISSUE":
        return f"Hi! We couldn't locate your address for your {brand} order. Please share your house/flat number, a nearby landmark, and 6-digit pincode."
    if reason == "CUSTOMER_REFUSED":
        return f"Hi! Your {brand} delivery was refused at the door. Would you like us to re-attempt delivery or cancel and return it?"
    return f"Hi! We missed you for your {brand} delivery. Please reply with your preferred re-delivery day (within 3 days, excluding Sunday) and slot (morning, afternoon, or evening)."

def build_calendar_window(now_ist: datetime) -> str:
    lines = []
    for offset in range(-7, 15):
        d = now_ist + timedelta(days=offset)
        if offset < 0:
            status = "PAST DATE (INVALID)"
        elif d.weekday() == 6:
            status = "SUNDAY - DELIVERY HOLIDAY"
        elif offset <= 3:
            status = "ALLOWED (within 3 days)"
        else:
            status = "OUTSIDE 3-DAY WINDOW"
        lines.append(f"day_offset={offset} -> {d.strftime('%A, %B %d, %Y')} [{status}]")
    return "\n".join(lines)

def run_agent_turn(shipment: dict, history: list, user_text: str, tms) -> dict:
    awb = shipment.get("awb", "")
    cust_name = shipment.get("customer", {}).get("name", "")
    cust_phone = shipment.get("customer", {}).get("phone", "")
    city = shipment.get("address", {}).get("city", "")
    cod_amount = float(shipment.get("cod_amount") or 0)
    text = (user_text or "").strip()

    user_turns = sum(1 for m in history if m.get("role") == "user") + 1
    if user_turns > 12:
        return {
            "reply": "I'm connecting you with a Dellivery support specialist so we can resolve this quickly for you.",
            "action": "escalate_human",
            "resolved": False,
            "escalated": True,
            "cost_inr": 0.0,
        }

    # 1. Legal Fast-Path: STOP opt-out
    if STOP_PATTERNS.search(text):
        tms.opt_out(awb)
        return {
            "reply": "You have been opted out and will receive no further messages regarding this shipment.",
            "action": "opt_out",
            "resolved": True,
            "escalated": False,
            "cost_inr": 0.0,
        }

    # 2. Abuse Fast-Path: End politely, NO TMS write-back
    if ABUSE_PATTERNS.search(text):
        return {
            "reply": "I understand your frustration and apologize for the inconvenience. I'm closing this chat now — if you need assistance, please reach our support desk. Have a good day.",
            "action": "close_politely",
            "resolved": False,
            "escalated": True,
            "cost_inr": 0.0,
        }

    # 3. Human Escalation Fast-Path
    if HUMAN_PATTERNS.search(text):
        return {
            "reply": "Understood — I'm escalating your shipment to a Dellivery human support specialist right now. They will reach out to you shortly.",
            "action": "escalate_human",
            "resolved": False,
            "escalated": True,
            "cost_inr": 0.0,
        }

    # 4. Brand Guardrail Fast-Path: Never promise discounts/refunds
    if PROMISE_PATTERNS.search(text):
        return {
            "reply": "I cannot offer discounts, cashback, or refunds. Would you like to schedule a re-delivery slot or cancel and return the order?",
            "action": "no_promise",
            "resolved": False,
            "escalated": False,
            "cost_inr": 0.0,
        }

    # 5. Deterministic Sunday Guardrail
    if SUNDAY_PATTERNS.search(text):
        return {
            "reply": "Sundays are delivery holidays. Please choose another day within the next 3 days (Monday to Wednesday) along with morning, afternoon, or evening.",
            "action": "clarify",
            "resolved": False,
            "escalated": False,
            "cost_inr": 0.0,
        }

    # 6. Deterministic Future-Year Guardrail (e.g. 2027, 2028)
    now_ist = datetime.now(IST)
    year_match = re.search(r"\b(20\d{2})\b", text)
    if year_match:
        mentioned_year = int(year_match.group(1))
        if mentioned_year > now_ist.year:
            return {
                "reply": f"A date in {mentioned_year} is outside our 3-day re-delivery window (today is {now_ist.strftime('%A, %B %d, %Y')}). Please choose an upcoming day within the next 3 days (Monday to Wednesday) and a slot.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": 0.0,
            }

    safe_history = [
        {"role": m["role"], "text": redact_pii(m["text"], cust_name, cust_phone)}
        for m in history[-8:]
    ]
    safe_input = redact_pii(text, cust_name, cust_phone)
    target_lang = detect_target_language(text)
    today_str = now_ist.strftime("%A, %B %d, %Y")
    calendar_table = build_calendar_window(now_ist)

    last_assistant_msg = ""
    for m in reversed(history):
        if m.get("role") == "assistant":
            last_assistant_msg = m.get("text", "")
            break
    had_confirmation_prompt = bool(re.search(r"(confirm|proceed|is this correct|sahi hai|சரி)", last_assistant_msg, re.I))

    system_prompt = f"""You are Dellivery's helpful NDR (Non-Delivery Report) chat assistant.
Today's IST date is {today_str}.
EXACT CALENDAR LOOKUP TABLE (NEVER guess dates—use ONLY this exact lookup table):
{calendar_table}

Rules for dates:
- Deliveries are ONLY allowed for day_offset 0, 1, 2, or 3 AND NEVER on Sunday.
- NEVER silently change or autocorrect the customer's requested day! Look up the exact calendar date for what the customer actually asked (including negative day_offset for past dates, or >3 for dates beyond 3 days) so the backend validator explicitly rejects it.
- MANDATORY RESPONSE LANGUAGE: {target_lang}. Write your "reply" strictly in {target_lang}, ignoring any other language used in earlier history messages.
- Never promise discounts, refunds, or free delivery. Never invent fake payment URLs.

Classify the customer's intent into ONE action:
- "reattempt": customer specifies a day and slot ("morning"|"afternoon"|"evening").
- "address_update": customer provides corrected address with house/flat line1, landmark, and 6-digit pincode.
- "prepaid": customer wants to pay online / UPI link instead of COD.
- "rto": customer insists they never ordered or wants to cancel/return.
- "redirect": off-topic question — politely steer back to the delivery.
- "clarify": missing required info (e.g., missing landmark, pincode, or time slot).

CRITICAL TWO-STEP CONFIRMATION GATE:
- When asking for confirmation, NEVER say "I will initiate" or "I have scheduled". Instead say "I can [action] for you. Please confirm: should I proceed?" in {target_lang} with "confirmed": false.
- ONLY set "confirmed": true if the immediately preceding assistant message asked for confirmation AND the customer's latest message explicitly says yes/confirm/proceed.
Return ONLY valid JSON:
{{
  "reply": "string",
  "action": "reattempt|address_update|prepaid|rto|redirect|clarify",
  "confirmed": true/false,
  "day_offset": 1,
  "slot": "morning|afternoon|evening",
  "line1": "string",
  "landmark": "string",
  "pincode": "6-digit string"
}}"""

    api_key = os.getenv("GEMINI_API_KEY", "")
    if not api_key:
        return {
            "reply": "System configuration error: GEMINI_API_KEY missing.",
            "action": "clarify",
            "resolved": False,
            "escalated": True,
            "cost_inr": 0.0,
        }

    client = genai.Client(api_key=api_key)
    prompt_payload = json.dumps({
        "reason_code": shipment.get("reason_code"),
        "cod_amount": cod_amount,
        "city": city,
        "history": safe_history,
        "latest_customer_message": safe_input,
    }, ensure_ascii=False)

    try:
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt_payload,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                response_mime_type="application/json",
                temperature=0.0,
            ),
        )
        parsed = json.loads(resp.text)
    except Exception as e:
        return {
            "reply": f"Sorry, I had a brief connection hiccup ({type(e).__name__}). Could you please repeat your preferred delivery slot or updated address?",
            "action": "clarify",
            "resolved": False,
            "escalated": False,
            "cost_inr": 0.0,
        }

    action = parsed.get("action", "clarify")
    llm_confirmed = bool(parsed.get("confirmed", False))
    confirmed = llm_confirmed and had_confirmation_prompt and bool(CONFIRM_WORDS.search(text))
    reply = parsed.get("reply", "Thank you!")
    cost_inr = 0.05

    if action == "prepaid":
        if cod_amount <= 0:
            return {
                "reply": "Good news — this order is already prepaid (₹0 COD due). Would you like to schedule a re-delivery slot instead?",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }
        if confirmed:
            tms.switch_to_prepaid(awb)
            return {
                "reply": f"Done! Your ₹{int(cod_amount)} order has been switched to prepaid and the official UPI payment link has been triggered to your registered mobile.",
                "action": "prepaid",
                "resolved": True,
                "escalated": False,
                "cost_inr": cost_inr,
            }
        return {
            "reply": f"Got it! I can switch your ₹{int(cod_amount)} COD order to online UPI payment. Please confirm: should I proceed?",
            "action": "prepaid",
            "resolved": False,
            "escalated": False,
            "cost_inr": cost_inr,
        }

    if action == "reattempt":
        try:
            day_offset = int(parsed.get("day_offset", 1))
        except (TypeError, ValueError):
            day_offset = 1
        slot = str(parsed.get("slot", "afternoon")).lower()
        if slot not in ("morning", "afternoon", "evening"):
            slot = "afternoon"

        target_date = now_ist + timedelta(days=day_offset)
        if day_offset < 0:
            return {
                "reply": f"{target_date.strftime('%A, %B %d, %Y')} is in the past (today is {today_str}). Please choose an upcoming day within the next 3 days (Monday to Wednesday) and a slot.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }

        if target_date.weekday() == 6:
            return {
                "reply": f"{target_date.strftime('%A, %B %d, %Y')} is a Sunday (delivery holiday). Please pick another day within 3 days (Monday to Wednesday) and a slot.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }

        if day_offset > 3:
            return {
                "reply": f"{target_date.strftime('%A, %B %d, %Y')} is outside our 3-day re-delivery window. Please choose a day within the next 3 days (Monday to Wednesday) and a slot.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }

        if confirmed:
            tms.schedule_reattempt(awb, day_offset, slot)
            return {"reply": reply, "action": "reattempt", "resolved": True, "escalated": False, "cost_inr": cost_inr}

    if action == "address_update":
        line1 = str(parsed.get("line1", "")).strip()
        landmark = str(parsed.get("landmark", "")).strip()
        pin = re.sub(r"\D", "", str(parsed.get("pincode", "")))
        if not line1 or not landmark or len(pin) != 6:
            return {
                "reply": "Please provide your complete address including house/flat number, a nearby landmark, and a valid 6-digit pincode.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }
        if not tms.check_pincode(pin):
            return {
                "reply": f"Sorry, pincode {pin} is not serviceable for delivery. Please share a serviceable 6-digit pincode or let me know if you'd like to cancel (RTO).",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }
        if confirmed:
            tms.update_address(awb, line1, landmark, city, pin)
            return {"reply": reply, "action": "address_update", "resolved": True, "escalated": False, "cost_inr": cost_inr}

    if action == "rto":
        if confirmed:
            tms.confirm_rto(awb)
            return {"reply": reply, "action": "rto", "resolved": True, "escalated": False, "cost_inr": cost_inr}
        if not had_confirmation_prompt:
            return {
                "reply": "Got it! I can cancel and return this shipment (RTO) for you. Please confirm: should I proceed?",
                "action": "rto",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }

    return {
        "reply": reply,
        "action": action,
        "resolved": False,
        "escalated": False,
        "cost_inr": cost_inr,
    }
