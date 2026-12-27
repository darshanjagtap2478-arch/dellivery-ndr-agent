import json
import os
import sqlite3
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from dotenv import load_dotenv

import tms_client
from agent import opening_message, run_agent_turn

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "ndr_rescue.db")
app = FastAPI(title="Dellivery NDR Rescue Pilot")

# --- 1. Local SQLite Persistence (Stores raw PII locally, never sent to LLM) ---
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shipments (
                awb TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                action_taken TEXT DEFAULT '',
                escalated INTEGER NOT NULL DEFAULT 0,
                cost_inr REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                awb TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

init_db()

# --- 2. Live TMSClient + Dry-Run Bridge ---
class TMSBridge:
    def __init__(self):
        self.dry_run = os.getenv("DRY_RUN", "true").strip().lower() in ("1", "true", "yes")
        self.api_key = os.getenv("TMS_API_KEY", "").strip()
        self.client = None
        if not self.dry_run and self.api_key and hasattr(tms_client, "TMSClient"):
            self.client = tms_client.TMSClient(api_key=self.api_key)

    def check_pincode(self, pincode: str) -> bool:
        if self.client is not None:
            return bool(self.client.check_pincode(pincode))
        return True

    def opt_out(self, awb: str):
        if self.client is not None:
            return self.client.opt_out(awb)
        return {"ok": True, "dry_run": True, "action": "opt_out", "awb": awb}

    def update_address(self, awb: str, line1: str, landmark: str, city: str, pincode: str):
        if self.client is not None:
            return self.client.update_address(awb, line1, landmark, city, pincode)
        return {"ok": True, "dry_run": True, "action": "update_address", "awb": awb}

    def schedule_reattempt(self, awb: str, day_offset: int, slot: str):
        if self.client is not None:
            return self.client.schedule_reattempt(awb, day_offset, slot)
        return {"ok": True, "dry_run": True, "action": "schedule_reattempt", "awb": awb}

    def switch_to_prepaid(self, awb: str):
        if self.client is not None:
            return self.client.switch_to_prepaid(awb)
        return {"ok": True, "dry_run": True, "action": "switch_to_prepaid", "awb": awb}

    def confirm_rto(self, awb: str):
        if self.client is not None:
            return self.client.confirm_rto(awb)
        return {"ok": True, "dry_run": True, "action": "confirm_rto", "awb": awb}

tms = TMSBridge()

# --- 3. API & Webhook Schemas ---
class ChatTurnRequest(BaseModel):
    message: str

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def save_message(conn, awb: str, role: str, text: str):
    conn.execute(
        "INSERT INTO messages (awb, role, text, created_at) VALUES (?, ?, ?, ?)",
        (awb, role, text, now_iso()),
    )

# --- 4. Core Endpoints (Health, NDR Webhook, Multi-Turn Chat, Ops Dashboard) ---
@app.get("/health")
def health():
    return {
        "status": "ok",
        "dry_run": str(tms.dry_run).lower(),
        "live_tms_connected": tms.client is not None,
    }

@app.post("/webhook/ndr")
async def ingest_ndr(request: Request):
    payload = await request.json()
    awb = payload.get("awb")
    if not awb:
        raise HTTPException(status_code=400, detail="Missing 'awb' field")

    with get_db() as conn:
        existing = conn.execute("SELECT awb, status FROM shipments WHERE awb = ?", (awb,)).fetchone()
        if existing:
            msgs = conn.execute("SELECT role, text, created_at FROM messages WHERE awb = ? ORDER BY id", (awb,)).fetchall()
            return {
                "awb": awb,
                "idempotent_replay": True,
                "status": existing["status"],
                "messages": [dict(m) for m in msgs],
            }

        first_msg = opening_message(payload)
        conn.execute(
            "INSERT INTO shipments (awb, payload_json, status, updated_at) VALUES (?, ?, 'OPEN', ?)",
            (awb, json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        save_message(conn, awb, "assistant", first_msg)

    return {"awb": awb, "status": "OPEN", "opening_message": first_msg}

@app.post("/chat/{awb}")
def chat_turn(awb: str, body: ChatTurnRequest):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM shipments WHERE awb = ?", (awb,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Shipment {awb} not found")

        if row["status"] == "OPTED_OUT":
            return {"awb": awb, "reply": "You have opted out of messages for this shipment.", "status": "OPTED_OUT"}

        shipment = json.loads(row["payload_json"])
        history_rows = conn.execute(
            "SELECT role, text FROM messages WHERE awb = ? ORDER BY id", (awb,)
        ).fetchall()
        history = [{"role": r["role"], "text": r["text"]} for r in history_rows]

        save_message(conn, awb, "user", body.message)
        result = run_agent_turn(shipment, history, body.message, tms)
        save_message(conn, awb, "assistant", result["reply"])

        WRITE_BACK_ACTIONS = {"opt_out", "reattempt", "address_update", "prepaid", "rto"}
        new_status = row["status"]
        new_action = row["action_taken"]

        if result["action"] == "opt_out":
            new_status = "OPTED_OUT"
            new_action = "opt_out"
        elif result["escalated"]:
            new_status = "ESCALATED"
            new_action = result["action"]
        elif result["resolved"]:
            new_status = "RESOLVED"
            if result["action"] in WRITE_BACK_ACTIONS:
                new_action = result["action"]
        elif row["status"] == "RESOLVED":
            new_status = "OPEN"

        total_cost = float(row["cost_inr"]) + float(result.get("cost_inr", 0.0))
        conn.execute(
            """UPDATE shipments
               SET status = ?, action_taken = ?, escalated = ?, cost_inr = ?, updated_at = ?
               WHERE awb = ?""",
            (new_status, new_action, int(result["escalated"]), total_cost, now_iso(), awb),
        )

    return {
        "awb": awb,
        "reply": result["reply"],
        "action": new_action,
        "status": new_status,
        "cost_inr": round(total_cost, 4),
    }

@app.get("/api/shipments")
def list_shipments():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM shipments ORDER BY updated_at DESC").fetchall()
        out = []
        for r in rows:
            msgs = conn.execute(
                "SELECT role, text, created_at FROM messages WHERE awb = ? ORDER BY id", (r["awb"],)
            ).fetchall()
            out.append({
                "awb": r["awb"],
                "shipment": json.loads(r["payload_json"]),
                "status": r["status"],
                "action_taken": r["action_taken"],
                "escalated": bool(r["escalated"]),
                "cost_inr": round(float(r["cost_inr"]), 4),
                "messages": [dict(m) for m in msgs],
            })
    return {"shipments": out}

# --- 5. Operations Desk UI (Cool Mist / Porcelain White / Muted Indigo Hierarchy) ---
@app.get("/", response_class=HTMLResponse)
def ops_console():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Dellivery NDR Rescue — Operations Desk</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif; background: #F4F6F9; color: #0F172A; margin: 0; font-size: 14px; }
    .topbar { background: #FCFDFE; border-bottom: 1px solid #E2E8F0; padding: 12px 24px; display: flex; justify-content: space-between; align-items: center; }
    .brand { font-weight: 700; font-size: 15px; letter-spacing: -0.01em; display: flex; align-items: center; gap: 10px; color: #0F172A; }
    .pill-db { font-size: 11px; font-weight: 600; background: #EEF2F6; color: #475569; padding: 3px 9px; border-radius: 99px; border: 1px solid #E2E8F0; font-family: ui-monospace, monospace; }
    .kpis { display: flex; gap: 22px; font-size: 12px; color: #64748B; align-items: center; }
    .kpis strong { color: #0F172A; font-size: 13px; font-weight: 600; }
    .docs-link { font-size: 12px; font-weight: 600; color: #4338CA; text-decoration: none; background: #EEF2FF; padding: 4px 10px; border-radius: 6px; border: 1px solid #C7D2FE; }
    .layout { max-width: 1320px; margin: 18px auto; padding: 0 18px; display: grid; grid-template-columns: 320px 1fr 290px; gap: 16px; height: calc(100vh - 86px); }
    .panel { background: #FCFDFE; border: 1px solid #E2E8F0; border-radius: 10px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03); }
    .panel-head { padding: 12px 14px; border-bottom: 1px solid #E2E8F0; display: flex; justify-content: space-between; align-items: center; font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; color: #64748B; background: #FCFDFE; }
    .builder { padding: 10px 12px; border-bottom: 1px solid #E2E8F0; background: #F8FAFC; display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .field { display: flex; flex-direction: column; gap: 3px; }
    .field label { font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: #64748B; }
    .field select, .field input { padding: 6px 8px; border: 1px solid #E2E8F0; border-radius: 6px; font-size: 12px; background: #FCFDFE; color: #0F172A; font-family: inherit; width: 100%; }
    .btn-sim { background: #1E293B; color: #FCFDFE; border: none; padding: 8px 10px; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer; transition: background 0.15s; grid-column: span 2; }
    .btn-sim:hover { background: #0F172A; }
    .btn-send { background: #4338CA; color: #FCFDFE; border: none; padding: 9px 16px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer; transition: background 0.15s; }
    .btn-send:hover { background: #3730A3; }
    .queue-list { overflow-y: auto; flex: 1; }
    .q-item { padding: 12px 14px; border-bottom: 1px solid #E2E8F0; border-left: 3px solid transparent; cursor: pointer; transition: background 0.12s; }
    .q-item:hover { background: #EEF2F6; }
    .q-item.active { background: #EEF2FF; border-left: 3px solid #4338CA; }
    .awb { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 700; font-size: 13px; color: #0F172A; }
    .badge { font-size: 10px; font-weight: 700; padding: 2px 8px; border-radius: 4px; letter-spacing: 0.03em; border: 1px solid transparent; }
    .OPEN { background: #FEF3C7; color: #B45309; border-color: #FDE68A; }
    .RESOLVED { background: #ECFDF5; color: #047857; border-color: #A7F3D0; }
    .ESCALATED { background: #FEF2F2; color: #B91C1C; border-color: #FECACA; }
    .OPTED_OUT { background: #F1F5F9; color: #475569; border-color: #CBD5E1; }
    .chat-box { flex: 1; overflow-y: auto; padding: 16px; display: flex; flex-direction: column; gap: 10px; background: #F4F6F9; }
    .bubble { max-width: 75%; padding: 10px 14px; border-radius: 10px; font-size: 13.5px; line-height: 1.48; }
    .assistant { background: #FCFDFE; border: 1px solid #E2E8F0; align-self: flex-start; color: #0F172A; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03); }
    .user { background: #4338CA; color: #FCFDFE; align-self: flex-end; box-shadow: 0 1px 2px rgba(67, 56, 202, 0.18); }
    .composer { padding: 12px; border-top: 1px solid #E2E8F0; display: flex; gap: 8px; background: #FCFDFE; }
    .composer input { flex: 1; padding: 9px 12px; border: 1px solid #E2E8F0; background: #EEF2F6; color: #0F172A; border-radius: 6px; font-size: 13.5px; outline: none; transition: border-color 0.15s, background 0.15s; }
    .composer input:focus { background: #FCFDFE; border-color: #4338CA; }
    .composer input::placeholder { color: #64748B; }
    .meta-body { padding: 14px; display: flex; flex-direction: column; gap: 13px; overflow-y: auto; }
    .kv label { display: block; font-size: 11px; color: #64748B; text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 3px; font-weight: 600; }
    .kv div { font-size: 13px; font-weight: 600; color: #0F172A; }
    .kv .sub { color: #475569; font-weight: 500; }
    code.box { display: block; background: #EEF2F6; border: 1px solid #E2E8F0; padding: 9px; border-radius: 6px; font-size: 11.5px; color: #475569; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, monospace; }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="brand">Dellivery NDR Rescue Desk <span class="pill-db">SQLite: ndr_rescue.db</span></div>
    <div class="kpis">
      <span>Total Cases: <strong id="k-total">0</strong></span>
      <span>Resolved: <strong id="k-res">0</strong></span>
      <span>Total AI Cost: <strong id="k-cost">₹0.00</strong></span>
      <a class="docs-link" href="/docs" target="_blank">API Swagger (/docs)</a>
    </div>
  </div>
  <div class="layout">
    <div class="panel">
      <div class="panel-head"><span>Active NDR Queue</span><span style="font-size:10px;color:#64748B;">Custom Case</span></div>
      <div class="builder">
        <div class="field" style="grid-column: span 2;">
          <label>AWB / Order Code (Blank = New, Existing = Resume)</label>
          <input id="sim-awb" placeholder="e.g. DLV6845 to resume old chat" />
        </div>
        <div class="field">
          <label>NDR Reason</label>
          <select id="sim-reason">
            <option value="COD_NOT_READY">COD_NOT_READY</option>
            <option value="ADDRESS_ISSUE">ADDRESS_ISSUE</option>
            <option value="CUSTOMER_NOT_REACHABLE">NOT_REACHABLE</option>
            <option value="CUSTOMER_REFUSED">CUSTOMER_REFUSED</option>
          </select>
        </div>
        <div class="field">
          <label>Language</label>
          <select id="sim-lang">
            <option value="en">English (en)</option>
            <option value="hi">Hindi (hi)</option>
            <option value="ta">Tamil (ta)</option>
          </select>
        </div>
        <div class="field">
          <label>COD Amount (₹)</label>
          <input id="sim-cod" type="number" value="1299" placeholder="0 = Prepaid" />
        </div>
        <div class="field">
          <label>City</label>
          <input id="sim-city" value="Mumbai" placeholder="City" />
        </div>
        <button class="btn-sim" onclick="seedCustom()">+ Open / Resume NDR Case</button>
      </div>
      <div class="queue-list" id="list"></div>
    </div>
    <div class="panel">
      <div class="panel-head"><span id="chat-title" style="color:#0F172A;">Select or Create an AWB Case</span><span id="chat-sub" style="color:#64748B;"></span></div>
      <div class="chat-box" id="chat"></div>
      <div class="composer">
        <input id="inp" placeholder="Reply as customer (English, Hinglish, Hindi, Tamil, or STOP)..." onkeydown="if(event.key==='Enter')sendMsg()" />
        <button class="btn-send" onclick="sendMsg()">Send</button>
      </div>
    </div>
    <div class="panel">
      <div class="panel-head"><span>Shipment &amp; TMS State</span></div>
      <div class="meta-body" id="inspector"><div style="color:#64748B;font-size:12.5px;">Select an AWB from the left queue to inspect its persisted SQLite state and TMS write-back status.</div></div>
    </div>
  </div>
<script>
let shipments = [], selected = null;
async function seedCustom() {
  const customAwb = document.getElementById("sim-awb").value.trim().toUpperCase();
  const reason = document.getElementById("sim-reason").value;
  const lang = document.getElementById("sim-lang").value;
  const cod = Number(document.getElementById("sim-cod").value || 0);
  const city = document.getElementById("sim-city").value.trim() || "Mumbai";
  const names = { en: "Rohan Sharma", hi: "Priya Verma", ta: "Karthik R" };
  const pins = { Mumbai: "400001", Pune: "411001", Chennai: "600001", Delhi: "110001" };
  const awb = customAwb || ("DLV" + Math.floor(1000 + Math.random() * 9000));
  const pick = {
    awb,
    brand: cod > 0 ? "Nykaa" : "Boat",
    reason_code: reason,
    cod_amount: cod,
    customer: { name: names[lang] || "Customer", phone: "9876543210", preferred_language: lang },
    address: { city, pincode: pins[city] || "400001" }
  };
  await fetch("/webhook/ndr", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(pick) });
  document.getElementById("sim-awb").value = "";
  await loadShipments();
  selectAwb(awb);
}
async function loadShipments() {
  const res = await fetch("/api/shipments");
  const data = await res.json();
  shipments = data.shipments || [];
  document.getElementById("k-total").innerText = shipments.length;
  document.getElementById("k-res").innerText = shipments.filter(s => s.status === "RESOLVED").length;
  const cost = shipments.reduce((a, b) => a + (b.cost_inr || 0), 0);
  document.getElementById("k-cost").innerText = "₹" + cost.toFixed(2);
  document.getElementById("list").innerHTML = shipments.map(s => `
    <div class="q-item ${selected===s.awb?'active':''}" onclick="selectAwb('${s.awb}')">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <span class="awb">${s.awb}</span>
        <span class="badge ${s.status}">${s.status}</span>
      </div>
      <div style="font-size:12px;color:#475569;margin-top:4px;font-weight:500;">${s.shipment.brand} • ${s.shipment.reason_code}</div>
      <div style="font-size:11px;color:#64748B;margin-top:2px;">Lang: ${(s.shipment.customer?.preferred_language||'en').toUpperCase()} • Cost: ₹${s.cost_inr}</div>
    </div>`).join("");
  if (selected) renderSelected();
}
function selectAwb(awb) { selected = awb; loadShipments(); }
function renderSelected() {
  const s = shipments.find(x => x.awb === selected);
  if (!s) return;
  document.getElementById("chat-title").innerText = `${s.awb} — ${s.shipment.brand}`;
  document.getElementById("chat-sub").innerText = s.shipment.reason_code;
  const box = document.getElementById("chat");
  box.innerHTML = s.messages.map(m => `<div class="bubble ${m.role}">${m.text}</div>`).join("");
  box.scrollTop = box.scrollHeight;
  document.getElementById("inspector").innerHTML = `
    <div class="kv"><label>Resolution Status</label><div><span class="badge ${s.status}">${s.status}</span></div></div>
    <div class="kv"><label>TMS Write-Back Action</label><div>${s.action_taken || "Pending confirmation"}</div></div>
    <div class="kv"><label>Customer (Local PII Only)</label><div>${s.shipment.customer?.name || "-"} <span class="sub">(${s.shipment.customer?.phone || "-"})</span></div></div>
    <div class="kv"><label>Destination &amp; COD</label><div>${s.shipment.address?.city || "-"} (${s.shipment.address?.pincode || "-"}) • ₹${s.shipment.cod_amount || 0}</div></div>
    <div class="kv"><label>Turn LLM Cost</label><div>₹${s.cost_inr}</div></div>
    <div class="kv"><label>Persisted Webhook Payload</label><code class="box">${JSON.stringify(s.shipment, null, 2)}</code></div>`;
}
async function sendMsg() {
  if (!selected) return;
  const inp = document.getElementById("inp");
  const text = inp.value.trim();
  if (!text) return;
  inp.value = "";
  await fetch(`/chat/${selected}`, { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({ message: text }) });
  await loadShipments();
}
loadShipments();
</script>
</body>
</html>"""
