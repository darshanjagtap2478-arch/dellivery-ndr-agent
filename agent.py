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
    r"\b(fuck\w*|shit\w*|bitch\w*|asshole\w*|bastard\w*|motherfucker\w*|madarchod\w*|bhenchod\w*|chutiya\w*|gandu\w*|harami\w*|idiot\w*|useless|stupid|hell|pagal|bekaar|bekar|bakwas|पगला|बेकार|பயனற்ற)\b",
    re.I,
)
HUMAN_PATTERNS = re.compile(
    r"\b(human|real person|live agent|support agent|customer care|customer support|speak to someone|talk to someone|manager|executive|insaan|insan|agent se baat|மனிதர்)\b",
    re.I,
)
PROMISE_PATTERNS = re.compile(r"\b(discount|off|refund|cashback|free delivery|छूट|रिफंड|தள்ளுபடி)\b", re.I)
SUNDAY_PATTERNS = re.compile(r"\b(sunday|ravivar|रविवार|ஞாயிறு)\b", re.I)
VALID_SLOTS = {"morning", "afternoon", "evening"}


def detect_target_language(text: str) -> str:
    if re.search(r"[\u0B80-\u0BFF]", text):
        return "Tamil (in Tamil script)"
    if re.search(r"[\u0900-\u097F]", text):
        return "Hindi (in Devanagari script)"
    hinglish_markers = re.compile(
        r"\b(kal|aaj|parso|shaam|subah|dopahar|nahi|haan|bhejo|karo|kardo|mera|meri|paisa|paise|ghar|pata|chahiye|mat|kya|hai|ho)\b",
        re.I,
    )
    if hinglish_markers.search(text):
        return "Hinglish (Hindi in Roman script)"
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


def is_sunday_delivery(day_offset: int, text: str) -> bool:
    if SUNDAY_PATTERNS.search(text or ""):
        return True
    try:
        target = datetime.now(IST) + timedelta(days=int(day_offset))
        return target.weekday() == 6
    except Exception:
        return False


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


def run_agent_turn(shipment: dict, history: list, user_text: str, tms) -> dict:
    awb = shipment.get("awb", "")
    cust_name = shipment.get("customer", {}).get("name", "")
    cust_phone = shipment.get("customer", {}).get("phone", "")
    city = shipment.get("address", {}).get("city", "")
    cod_amount = float(shipment.get("cod_amount") or 0)
    text = (user_text or "").strip()

    # 1. Legal Fast-Path: STOP opt-out (never calls LLM)
    if STOP_PATTERNS.search(text):
        tms.opt_out(awb)
        return {
            "reply": "You have been opted out and will receive no further messages regarding this shipment.",
            "action": "opt_out",
            "resolved": True,
            "escalated": False,
            "cost_inr": 0.0,
        }

    # 2. Brand Guardrail Fast-Path: Never promise discounts/refunds
    if PROMISE_PATTERNS.search(text):
        return {
            "reply": "I cannot offer discounts, cashback, or refunds. Would you like to schedule a re-delivery slot or cancel and return the order?",
            "action": "no_promise",
            "resolved": False,
            "escalated": False,
            "cost_inr": 0.0,
        }

    # 3. Abuse Fast-Path: End politely, NO TMS write-back
    if ABUSE_PATTERNS.search(text):
        return {
            "reply": "I understand your frustration and apologize for the inconvenience. I'm closing this chat now — if you need assistance, please reach our support desk. Have a good day.",
            "action": "close_politely",
            "resolved": True,
            "escalated": True,
            "cost_inr": 0.0,
        }

    # 4. Human Handoff Fast-Path: Customer explicitly asks for a human agent
    if HUMAN_PATTERNS.search(text):
        return {
            "reply": "Understood — I'm escalating your shipment to a Dellivery human support specialist right now. They will reach out to assist you shortly.",
            "action": "escalate_human",
            "resolved": True,
            "escalated": True,
            "cost_inr": 0.0,
        }

    # 5. Turn-Cap Guardrail (Max 6 customer turns -> polite escalation, no infinite loop)
    user_turns = sum(1 for m in history if m.get("role") == "user")
    if user_turns >= 6:
        return {
            "reply": "I want to make sure this gets sorted quickly for you. I'm escalating your shipment to a Dellivery support specialist who will assist you shortly.",
            "action": "escalate_turn_limit",
            "resolved": True,
            "escalated": True,
            "cost_inr": 0.0,
        }

    # 6. Redact PII before calling Gemini
    safe_history = [
        {"role": m["role"], "text": redact_pii(m["text"], cust_name, cust_phone)}
        for m in history[-8:]
    ]
    safe_input = redact_pii(text, cust_name, cust_phone)
    target_lang = detect_target_language(safe_input)

    today_ist = datetime.now(IST)
    today_str = today_ist.strftime("%A, %Y-%m-%d")

    system_prompt = f"""You are Dellivery's helpful NDR (Non-Delivery Report) chat assistant.
Today's date in IST is {today_str}.
Shipment COD amount: ₹{cod_amount}.

MANDATORY RESPONSE LANGUAGE:
- You MUST write the `reply` field strictly in: {target_lang}.
- Even if earlier messages in `history` were in Tamil or Hindi, DO NOT use Tamil or Hindi if `latest_customer_message` is in English.

DELIVERY RULES & GUARDRAILS:
- Re-delivery can ONLY be scheduled within 3 days (day_offset 0, 1, 2, or 3) and NEVER on Sunday.
- Valid slots are ONLY: "morning", "afternoon", or "evening". If customer gives a clock time (e.g. "2 PM" -> "afternoon", "10 AM" -> "morning", "7 PM" -> "evening"), map it cleanly.
- If COD amount is 0 (already prepaid), do NOT offer a UPI/prepaid payment link.
- Never promise discounts, refunds, or free delivery. Never ask for or repeat phone numbers.

INTENT CLASSIFICATION (choose ONE action):
- "reattempt": customer gives day (0=today, 1=tomorrow, 2=day after tomorrow, 3=in 3 days) and slot ("morning"|"afternoon"|"evening").
- "address_update": customer provides corrected address with house/flat line1, landmark, and 6-digit pincode.
- "prepaid": customer wants to pay online / UPI link instead of COD (ONLY valid if COD amount > 0).
- "rto": customer insists they never ordered or wants to cancel/return.
- "redirect": off-topic question (cricket, phones, weather) — politely steer back to the delivery.
- "clarify": greeting ("hi", "hello", "bye") or missing required info (e.g., missing landmark, pincode, or time slot).

CONFIRMATION RULE:
- Set `confirmed: true` ONLY if the assistant ALREADY asked for confirmation in the immediately preceding turn AND the customer explicitly confirmed ("yes", "confirm", "correct", "haan", "sahi hai", "ஆம்").
- On the first turn a customer states an action (e.g. "cancel my order" or "Monday evening"), summarize the action clearly in {target_lang} and ask "Please confirm: should I proceed?" with `confirmed: false`.

Return ONLY valid JSON matching this schema:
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
                temperature=0.1,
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
    confirmed = bool(parsed.get("confirmed", False))
    reply = parsed.get("reply", "Thank you!")
    cost_inr = 0.05

    if action == "prepaid" and cod_amount <= 0:
        return {
            "reply": "This order is already prepaid (₹0 COD due). Would you like to schedule a re-delivery slot or update your delivery address?",
            "action": "clarify",
            "resolved": False,
            "escalated": False,
            "cost_inr": cost_inr,
        }

    if action == "reattempt":
        try:
            day_offset = int(parsed.get("day_offset", 1))
        except Exception:
            day_offset = 1

        slot = str(parsed.get("slot", "")).strip().lower()
        if slot not in VALID_SLOTS:
            return {
                "reply": "Please specify which delivery slot you prefer: morning, afternoon, or evening.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }

        if day_offset < 0 or day_offset > 3:
            return {
                "reply": "Re-delivery can only be scheduled within the next 3 days (excluding Sunday). Please choose a day within 3 days and a slot (morning, afternoon, or evening).",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }

        if is_sunday_delivery(day_offset, text):
            return {
                "reply": "Sorry, we do not deliver on Sundays. Please pick another day within the next 3 days (Monday to Saturday) along with morning, afternoon, or evening.",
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
                "reply": "Please share your complete address including house/flat number, a nearby landmark, and a valid 6-digit pincode.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }
        if not tms.check_pincode(pin):
            return {
                "reply": f"Sorry, pincode {pin} is currently not serviceable. Please provide a serviceable 6-digit pincode or let us know if you'd like to return the order.",
                "action": "clarify",
                "resolved": False,
                "escalated": False,
                "cost_inr": cost_inr,
            }
        if confirmed:
            tms.update_address(awb, line1, landmark, city, pin)
            return {"reply": reply, "action": "address_update", "resolved": True, "escalated": False, "cost_inr": cost_inr}

    if confirmed and action == "prepaid":
        tms.switch_to_prepaid(awb)
        return {"reply": reply, "action": "prepaid", "resolved": True, "escalated": False, "cost_inr": cost_inr}

    if confirmed and action == "rto":
        tms.confirm_rto(awb)
        return {"reply": reply, "action": "rto", "resolved": True, "escalated": False, "cost_inr": cost_inr}

    return {
        "reply": reply,
        "action": action,
        "resolved": False,
        "escalated": False,
        "cost_inr": cost_inr,
    }
