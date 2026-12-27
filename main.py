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

class TMSBridge:
    def _call(self, fn_names: list, *args, **kwargs):
        for name in fn_names:
            fn = getattr(tms_client, name, None)
            if callable(fn):
                return fn(*args, **kwargs)
        return {"ok": True, "dry_run": True}

    def check_pincode(self, pincode: str) -> bool:
        res = self._call(["check_pincode", "validate_pincode"], pincode)
        if isinstance(res, bool):
            return res
        if isinstance(res, dict):
            return bool(res.get("serviceable", res.get("valid", res.get("ok", True))))
        return True

    def opt_out(self, awb: str):
        return self._call(["opt_out", "record_opt_out"], awb)

    def update_address(self, awb: str, line1: str, landmark: str, city: str, pincode: str):
        return self._call(["update_address", "submit_address_update"], awb, line1, landmark, city, pincode)

    def schedule_reattempt(self, awb: str, day_offset: int, slot: str):
        return self._call(["schedule_reattempt", "submit_reattempt"], awb, day_offset, slot)

    def switch_to_prepaid(self, awb: str):
        return self._call(["switch_to_prepaid", "convert_to_prepaid"], awb)

    def confirm_rto(self, awb: str):
        return self._call(["confirm_rto", "trigger_rto"], awb)

tms = TMSBridge()

class ChatTurnRequest(BaseModel):
    message: str

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def save_message(conn, awb: str, role: str, text: str):
    conn.execute(
        "INSERT INTO messages (awb, role, text, created_at) VALUES (?, ?, ?, ?)",
        (awb, role, text, now_iso()),
    )

@app.get("/health")
def health():
    return {"status": "ok", "dry_run": os.getenv("DRY_RUN", "true")}

@app.post("/webhook/ndr")
async def ingest_ndr(request: Request):
    payload = await request.json()
    awb = (payload.get("awb") or "").strip().upper()
    if not awb:
        raise HTTPException(status_code=400, detail="Missing 'awb' field")
    payload["awb"] = awb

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
    awb = awb.strip().upper()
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
        "action": result["action"],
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

@app.get("/", response_class=HTMLResponse)
def ops_console():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Dellivery Logistics — NDR Resolution Desk</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif; background: #F4F6F9; color: #0F172A; margin: 0; }
    .topbar { background: #FCFDFE; border-bottom: 1px solid #E2E8F0; padding: 12px 24px; display: flex; justify-content: space-between; align-items: center; }
    .brand { font-weight: 700; font-size: 15px; letter-spacing: -0.01em; color: #0F172A; display: flex; align-items: center; gap: 10px; }
    .brand span { background: #EEF2FF; color: #4338CA; border: 1px solid #C7D2FE; font-size: 11px; padding: 2px 8px; border-radius: 4px; font-weight: 600; }
    .kpis { display: flex; gap: 20px; font-size: 12px; color: #64748B; align-items: center; }
    .kpis strong { color: #0F172A; font-weight: 600; }
    .docs-link { font-size: 12px; color: #4338CA; text-decoration: none; font-weight: 600; padding: 4px 10px; border-radius: 5px; background: #EEF2FF; border: 1px solid #C7D2FE; }
    .layout { max-width: 1320px; margin: 20px auto; padding: 0 20px; display: grid; grid-template-columns: 320px 1fr 290px; gap: 16px; height: calc(100vh - 88px); }
    .panel { background: #FCFDFE; border: 1px solid #E2E8F0; border-radius: 8px; display: flex; flex-direction: column; overflow: hidden; }
    .panel-head { padding: 12px 16px; border-bottom: 1px solid #E2E8F0; display: flex; justify-content: space-between; align-items: center; font-size: 12px; font-weight: 600; color: #475569; text-transform: uppercase; letter-spacing: 0.04em; background: #FCFDFE; }
    .builder { padding: 12px; border-bottom: 1px solid #E2E8F0; background: #F8FAFC; display: flex; flex-direction: column; gap: 8px; }
    .builder-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
    .field-lbl { font-size: 10px; font-weight: 600; color: #64748B; text-transform: uppercase; margin-bottom: 2px; display: block; }
    select, .mini-inp { padding: 6px 8px; border: 1px solid #CBD5E1; border-radius: 5px; font-size: 12px; background: #FCFDFE; color: #0F172A; width: 100%; }
    button { border: none; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer; padding: 8px 12px; transition: background 0.15s; }
    .btn-sim { background: #1E293B; color: #FCFDFE; width: 100%; }
    .btn-sim:hover { background: #0F172A; }
    .btn-ghost { background: #FCFDFE; color: #475569; border: 1px solid #E2E8F0; padding: 5px 10px; }
    .btn-ghost:hover { background: #EEF2F6; color: #0F172A; }
    .btn-send { background: #4338CA; color: #FCFDFE; padding: 9px 18px; }
    .btn-send:hover { background: #3730A3; }
    .queue-list { overflow-y: auto; flex: 1; }
    .q-item { padding: 12px 16px; border-bottom: 1px solid #E2E8F0; border-left: 3px solid transparent; cursor: pointer; transition: background 0.12s; }
    .q-item:hover { background: #EEF2F6; }
    .q-item.active { background: #EEF2FF; border-left: 3px solid #4338CA; }
    .q-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
    .awb { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 700; font-size: 13px; color: #0F172A; }
    .q-sub { font-size: 12px; color: #475569; display: flex; justify-content: space-between; }
    .q-cost { color: #64748B; font-variant-numeric: tabular-nums; }
    .pill { font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 4px; text-transform: uppercase; letter-spacing: 0.03em; border: 1px solid transparent; }
    .OPEN { background: #FEF3C7; color: #B45309; border-color: #FDE68A; }
    .RESOLVED { background: #ECFDF5; color: #047857; border-color: #A7F3D0; }
    .ESCALATED { background: #FEF2F2; color: #B91C1C; border-color: #FECACA; }
    .OPTED_OUT { background: #F1F5F9; color: #475569; border-color: #CBD5E1; }
    .chat-header { padding: 14px 18px; border-bottom: 1px solid #E2E8F0; display: flex; justify-content: space-between; align-items: center; background: #FCFDFE; }
    .chat-title { font-weight: 600; font-size: 15px; color: #0F172A; }
    .chat-sub { font-size: 12px; color: #475569; margin-top: 2px; }
    .messages { flex: 1; overflow-y: auto; padding: 18px; background: #F4F6F9; display: flex; flex-direction: column; gap: 10px; }
    .bubble { max-width: 74%; padding: 10px 14px; border-radius: 8px; font-size: 13.5px; line-height: 1.48; }
    .assistant { background: #FCFDFE; border: 1px solid #E2E8F0; align-self: flex-start; color: #0F172A; }
    .user { background: #4338CA; color: #FCFDFE; align-self: flex-end; }
    .sender { font-size: 10px; font-weight: 600; margin-bottom: 4px; opacity: 0.72; text-transform: uppercase; letter-spacing: 0.03em; }
    .composer { padding: 12px 16px; border-top: 1px solid #E2E8F0; display: flex; gap: 8px; background: #FCFDFE; }
    .composer input { flex: 1; padding: 9px 12px; border: 1px solid #E2E8F0; border-radius: 6px; font-size: 13px; outline: none; background: #EEF2F6; color: #0F172A; }
    .composer input:focus { border-color: #4338CA; background: #FCFDFE; }
    .meta-body { padding: 16px; font-size: 13px; display: flex; flex-direction: column; gap: 14px; overflow-y: auto; }
    .field label { display: block; font-size: 11px; text-transform: uppercase; color: #64748B; font-weight: 600; margin-bottom: 3px; letter-spacing: 0.03em; }
    .field div { font-weight: 500; color: #0F172A; }
    .empty { margin: auto; text-align: center; color: #64748B; font-size: 13px; }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="brand">Dellivery Logistics — NDR Resolution Desk <span>M3 + M6 Pilot</span></div>
    <div class="kpis">
      <div>Total: <strong id="k-total">0</strong></div>
      <div>Open: <strong id="k-open">0</strong></div>
      <div>Resolved: <strong id="k-res">0</strong></div>
      <div>Total AI Spend: <strong id="k-cost">₹0.00</strong></div>
      <a class="docs-link" href="/docs" target="_blank">API /docs ↗</a>
    </div>
  </div>

  <div class="layout">
    <div class="panel">
      <div class="panel-head">
        <span>NDR Queue</span>
        <button class="btn-ghost" onclick="loadShipments()">↻ Refresh</button>
      </div>
      <div class="builder">
        <div>
          <label class="field-lbl">AWB / Order Code (Leave blank for new, or type existing AWB to resume)</label>
          <input class="mini-inp" id="b-awb" type="text" placeholder="e.g. DLV6845 (auto-generates if empty)" />
        </div>
        <div class="builder-grid">
          <div>
            <label class="field-lbl">NDR Reason</label>
            <select id="b-reason">
              <option value="COD_NOT_READY">COD_NOT_READY</option>
              <option value="ADDRESS_ISSUE">ADDRESS_ISSUE</option>
              <option value="CUSTOMER_NOT_REACHABLE">NOT_REACHABLE</option>
              <option value="CUSTOMER_REFUSED">CUSTOMER_REFUSED</option>
            </select>
          </div>
          <div>
            <label class="field-lbl">Language</label>
            <select id="b-lang">
              <option value="en">English (en)</option>
              <option value="hi">Hindi (hi)</option>
              <option value="ta">Tamil (ta)</option>
            </select>
          </div>
        </div>
        <div class="builder-grid">
          <div>
            <label class="field-lbl">COD Amount (₹)</label>
            <input class="mini-inp" id="b-cod" type="number" value="1299" placeholder="0 = Prepaid" />
          </div>
          <div>
            <label class="field-lbl">City</label>
            <input class="mini-inp" id="b-city" type="text" value="Mumbai" placeholder="City" />
          </div>
        </div>
        <button class="btn-sim" onclick="openOrCreateCase()">+ Open / Resume NDR Case</button>
      </div>
      <div class="queue-list" id="list"></div>
    </div>

    <div class="panel">
      <div class="chat-header">
        <div>
          <div class="chat-title" id="header">No shipment selected</div>
          <div class="chat-sub" id="sub">Open a new NDR case or enter an existing AWB on the left</div>
        </div>
        <span class="pill" id="status-pill" style="display:none;"></span>
      </div>
      <div class="messages" id="chat">
        <div class="empty">Select an AWB from the queue or enter an AWB code on the left to resume its session.</div>
      </div>
      <div class="composer">
        <input id="inp" placeholder="Type any customer reply (EN / Hinglish / HI / TA / STOP)..." onkeydown="if(event.key==='Enter')sendMsg()" />
        <button class="btn-send" onclick="sendMsg()">Send</button>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head"><span>Shipment & TMS State</span></div>
      <div class="meta-body" id="inspector">
        <div class="empty">Shipment metadata, TMS write-back status, and per-AWB cost appear here.</div>
      </div>
    </div>
  </div>

<script>
let shipments = [], selected = null;

async function openOrCreateCase() {
  const customAwb = document.getElementById("b-awb").value.trim().toUpperCase();
  const reason = document.getElementById("b-reason").value;
  const lang = document.getElementById("b-lang").value;
  const cod = Number(document.getElementById("b-cod").value || 0);
  const city = document.getElementById("b-city").value.trim() || "Mumbai";
  const brands = ["Nykaa", "Boat", "Zivame", "Mamaearth", "Snitch"];
  const brand = brands[Math.floor(Math.random() * brands.length)];
  const awb = customAwb || ("DLV" + Math.floor(1000 + Math.random() * 9000));

  const payload = {
    awb,
    brand,
    reason_code: reason,
    cod_amount: cod,
    customer: { name: "Test Customer", phone: "9876543210", preferred_language: lang },
    address: { city, pincode: "400001" }
  };

  await fetch("/webhook/ndr", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(payload) });
  await loadShipments();
  selectAwb(awb);
}

async function loadShipments() {
  const res = await fetch("/api/shipments");
  const data = await res.json();
  shipments = data.shipments || [];

  document.getElementById("k-total").innerText = shipments.length;
  document.getElementById("k-open").innerText = shipments.filter(s => s.status === "OPEN").length;
  document.getElementById("k-res").innerText = shipments.filter(s => s.status === "RESOLVED").length;
  const sumCost = shipments.reduce((acc, s) => acc + (s.cost_inr || 0), 0);
  document.getElementById("k-cost").innerText = "₹" + sumCost.toFixed(2);

  document.getElementById("list").innerHTML = shipments.map(s => `
    <div class="q-item ${selected===s.awb?'active':''}" onclick="selectAwb('${s.awb}')">
      <div class="q-top">
        <span class="awb">${s.awb}</span>
        <span class="pill ${s.status}">${s.status}</span>
      </div>
      <div class="q-sub">
        <span>${s.shipment.brand} · ${s.shipment.reason_code}</span>
        <span class="q-cost">₹${s.cost_inr.toFixed(2)}</span>
      </div>
    </div>`).join("");

  if (selected) renderSelected();
}

function selectAwb(awb) { selected = awb; loadShipments(); }

function renderSelected() {
  const s = shipments.find(x => x.awb === selected);
  if (!s) return;
  document.getElementById("header").innerText = `${s.awb} — ${s.shipment.brand}`;
  document.getElementById("sub").innerText = `Reason: ${s.shipment.reason_code} · COD: ₹${s.shipment.cod_amount || 0} · ${s.shipment.address?.city || ''}`;
  const pill = document.getElementById("status-pill");
  pill.style.display = "inline-block";
  pill.className = "pill " + s.status;
  pill.innerText = s.status;

  const box = document.getElementById("chat");
  box.innerHTML = s.messages.map(m => `
    <div class="bubble ${m.role}">
      <div class="sender">${m.role === 'assistant' ? 'Dellivery Agent' : 'Customer'}</div>
      ${m.text}
    </div>`).join("");
  box.scrollTop = box.scrollHeight;

  document.getElementById("inspector").innerHTML = `
    <div class="field"><label>AWB Number</label><div class="awb">${s.awb}</div></div>
    <div class="field"><label>NDR Reason</label><div>${s.shipment.reason_code}</div></div>
    <div class="field"><label>COD Amount</label><div>₹${s.shipment.cod_amount || 0}</div></div>
    <div class="field"><label>Destination</label><div>${s.shipment.address?.city || '-'} (${s.shipment.address?.pincode || '-'})</div></div>
    <div class="field"><label>TMS Write-Back Action</label><div class="awb">${s.action_taken || 'Pending confirmation'}</div></div>
    <div class="field"><label>PII Guardrail</label><div>Local SQLite only (Redacted before LLM)</div></div>
    <div class="field"><label>Cumulative Inference Cost</label><div>₹${s.cost_inr.toFixed(4)}</div></div>
  `;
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
