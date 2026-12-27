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
app = FastAPI(title="Dellivery NDR Operations Console")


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
    return {
        "status": "ok",
        "db_path": os.path.abspath(DB_PATH),
        "dry_run": os.getenv("DRY_RUN", "true"),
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

        new_status = row["status"]
        if result["action"] == "opt_out":
            new_status = "OPTED_OUT"
        elif result["escalated"]:
            new_status = "ESCALATED"
        elif result["resolved"]:
            new_status = "RESOLVED"

        total_cost = float(row["cost_inr"]) + float(result.get("cost_inr", 0.0))
        conn.execute(
            """UPDATE shipments
               SET status = ?, action_taken = ?, escalated = ?, cost_inr = ?, updated_at = ?
               WHERE awb = ?""",
            (new_status, result["action"], int(result["escalated"]), total_cost, now_iso(), awb),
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
                "updated_at": r["updated_at"],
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
  <title>Dellivery | NDR Resolution Desk</title>
  <style>
    :root {
      --canvas: #F4F6F9;
      --surface: #FCFDFE;
      --soft-ice: #EEF2F6;
      --border: #E2E8F0;
      --text-primary: #0F172A;
      --text-secondary: #475569;
      --text-tertiary: #64748B;
      --indigo: #4338CA;
      --indigo-hover: #3730A3;
      --ice-indigo: #EEF2FF;
      --slate-cta: #1E293B;
    }
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--canvas);
      color: var(--text-primary);
      margin: 0;
      font-size: 13px;
      -webkit-font-smoothing: antialiased;
    }
    .topbar {
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 12px 24px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .brand {
      font-weight: 700;
      font-size: 15px;
      letter-spacing: -0.01em;
      color: var(--text-primary);
      display: flex;
      align-items: center;
      gap: 9px;
    }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: #047857; }
    .kpis { display: flex; gap: 22px; font-size: 12px; color: var(--text-tertiary); align-items: center; }
    .kpis strong { color: var(--text-primary); font-weight: 600; }
    .kpis a { color: var(--indigo); text-decoration: none; font-weight: 600; }
    .shell {
      max-width: 1280px;
      margin: 18px auto;
      padding: 0 20px;
      display: grid;
      grid-template-columns: 350px 1fr 290px;
      gap: 16px;
      height: calc(100vh - 86px);
    }
    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .panel-head {
      padding: 11px 14px;
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 600;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-tertiary);
    }
    .builder {
      padding: 10px 12px;
      background: var(--soft-ice);
      border-bottom: 1px solid var(--border);
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 7px;
    }
    .builder select, .builder input {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 5px;
      padding: 5px 7px;
      font-size: 11.5px;
      color: var(--text-primary);
      width: 100%;
    }
    .btn-sim {
      grid-column: span 2;
      background: var(--slate-cta);
      color: #FCFDFE;
      border: none;
      padding: 7px 11px;
      border-radius: 5px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-sim:hover { opacity: 0.92; }
    .btn-send {
      background: var(--indigo);
      color: #FCFDFE;
      border: none;
      padding: 8px 16px;
      border-radius: 6px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-send:hover { background: var(--indigo-hover); }
    .btn-ghost {
      background: var(--surface);
      color: var(--text-secondary);
      border: 1px solid var(--border);
      padding: 4px 8px;
      border-radius: 5px;
      font-size: 11.5px;
      cursor: pointer;
    }
    .queue-list { overflow-y: auto; flex: 1; }
    .q-row {
      padding: 11px 14px;
      border-bottom: 1px solid var(--border);
      cursor: pointer;
      border-left: 3px solid transparent;
    }
    .q-row:hover { background: var(--soft-ice); }
    .q-row.active {
      background: var(--ice-indigo);
      border-left: 3px solid var(--indigo);
    }
    .q-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
    .awb-id {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12.5px;
      font-weight: 600;
      color: var(--text-primary);
    }
    .tag {
      font-size: 10px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 4px;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      border: 1px solid transparent;
    }
    .OPEN { background: #FEF3C7; color: #B45309; border-color: #FDE68A; }
    .RESOLVED { background: #ECFDF5; color: #047857; border-color: #A7F3D0; }
    .ESCALATED { background: #FEE2E2; color: #991B1B; border-color: #FECACA; }
    .OPTED_OUT { background: var(--soft-ice); color: var(--text-secondary); border-color: var(--border); }
    .q-sub { display: flex; justify-content: space-between; font-size: 12px; }
    .q-brand { color: var(--text-secondary); }
    .q-cost { color: var(--text-tertiary); font-variant-numeric: tabular-nums; }

    .chat-head {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: var(--surface);
    }
    .chat-title { font-weight: 600; font-size: 14px; color: var(--text-primary); }
    .chat-sub { font-size: 12px; color: var(--text-secondary); margin-top: 2px; }
    .chat-body {
      flex: 1;
      overflow-y: auto;
      padding: 16px;
      background: var(--canvas);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .bubble {
      max-width: 76%;
      padding: 9px 13px;
      border-radius: 8px;
      line-height: 1.45;
      font-size: 13px;
    }
    .bubble.assistant {
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--text-primary);
      align-self: flex-start;
    }
    .bubble.user {
      background: var(--indigo);
      color: #FCFDFE;
      align-self: flex-end;
    }
    .b-meta { font-size: 10px; color: var(--text-tertiary); margin-bottom: 3px; }
    .bubble.user .b-meta { color: #C7D2FE; text-align: right; }
    .chat-foot {
      padding: 12px;
      border-top: 1px solid var(--border);
      background: var(--surface);
      display: flex;
      gap: 8px;
    }
    .chat-foot input {
      flex: 1;
      background: var(--soft-ice);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 12px;
      font-size: 13px;
      color: var(--text-primary);
      outline: none;
    }
    .chat-foot input:focus {
      background: var(--surface);
      border-color: var(--indigo);
    }

    .kv-list { padding: 14px; overflow-y: auto; flex: 1; }
    .kv { margin-bottom: 13px; }
    .kv-label { font-size: 11px; color: var(--text-tertiary); margin-bottom: 2px; }
    .kv-val { font-weight: 500; font-size: 12.5px; color: var(--text-primary); word-break: break-word; }
    .kv-sub { color: var(--text-secondary); font-size: 12px; }
    .divider { height: 1px; background: var(--border); margin: 13px 0; }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="brand"><span class="dot"></span> Dellivery Logistics — NDR Resolution Desk</div>
    <div class="kpis">
      <span>Total: <strong id="k-total">0</strong></span>
      <span>Open: <strong id="k-open">0</strong></span>
      <span>Resolved: <strong id="k-res">0</strong></span>
      <span>AI Cost: <strong id="k-cost">₹0.00</strong></span>
      <a href="/docs" target="_blank">API Docs (/docs) ↗</a>
    </div>
  </div>

  <div class="shell">
    <div class="panel">
      <div class="panel-head">
        <span>NDR Queue</span>
        <button class="btn-ghost" onclick="loadShipments()">↻ Refresh</button>
      </div>
      <div class="builder">
        <select id="b-reason" title="NDR Reason Code">
          <option value="COD_NOT_READY">COD_NOT_READY</option>
          <option value="ADDRESS_ISSUE">ADDRESS_ISSUE</option>
          <option value="CUSTOMER_NOT_REACHABLE">CUSTOMER_NOT_REACHABLE</option>
          <option value="CUSTOMER_REFUSED">CUSTOMER_REFUSED</option>
        </select>
        <select id="b-lang" title="Initial Language">
          <option value="en">Lang: English (en)</option>
          <option value="hi">Lang: Hindi (hi)</option>
          <option value="ta">Lang: Tamil (ta)</option>
        </select>
        <input id="b-cod" type="number" value="1299" placeholder="COD ₹ (0=Prepaid)" title="COD Amount" />
        <input id="b-city" type="text" value="Mumbai" placeholder="City" title="City" />
        <button class="btn-sim" onclick="createCustomNdr()">+ Create Test NDR Case</button>
      </div>
      <div class="queue-list" id="list"></div>
    </div>

    <div class="panel">
      <div class="chat-head">
        <div>
          <div class="chat-title" id="c-title">No shipment selected</div>
          <div class="chat-sub" id="c-sub">Configure any scenario on the left or POST directly to /webhook/ndr</div>
        </div>
        <span id="c-badge"></span>
      </div>
      <div class="chat-body" id="chat"></div>
      <div class="chat-foot">
        <input id="inp" placeholder="Type any customer reply (EN / Hinglish / HI / TA / STOP)..." onkeydown="if(event.key==='Enter')sendMsg()" />
        <button class="btn-send" onclick="sendMsg()">Send</button>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head"><span>Shipment & TMS State</span></div>
      <div class="kv-list" id="inspector">
        <div style="color:var(--text-tertiary);font-size:12px;">Select an AWB to inspect payload, PII redaction status, and TMS write-back action.</div>
      </div>
    </div>
  </div>

<script>
let shipments = [], selected = null;

async function createCustomNdr() {
  const reason = document.getElementById("b-reason").value;
  const lang = document.getElementById("b-lang").value;
  const cod = parseFloat(document.getElementById("b-cod").value || "0");
  const city = (document.getElementById("b-city").value || "Mumbai").trim();
  const pinMap = { Mumbai: "400001", Pune: "411001", Chennai: "600001", Bengaluru: "560001", Delhi: "110001" };

  const payload = {
    awb: "DLV" + Math.floor(1000 + Math.random() * 9000),
    brand: "Nykaa",
    reason_code: reason,
    cod_amount: cod,
    customer: { name: "Test Customer", phone: "9876543210", preferred_language: lang },
    address: { city: city, pincode: pinMap[city] || "400001" }
  };

  await fetch("/webhook/ndr", {
    method: "POST",
    headers: {"Content-Type":"application/json"},
    body: JSON.stringify(payload)
  });
  await loadShipments();
  selectAwb(payload.awb);
}

async function loadShipments() {
  const res = await fetch("/api/shipments");
  const data = await res.json();
  shipments = data.shipments || [];

  document.getElementById("k-total").innerText = shipments.length;
  document.getElementById("k-open").innerText = shipments.filter(s => s.status === "OPEN").length;
  document.getElementById("k-res").innerText = shipments.filter(s => s.status === "RESOLVED").length;
  const totalCost = shipments.reduce((acc, s) => acc + (s.cost_inr || 0), 0);
  document.getElementById("k-cost").innerText = "₹" + totalCost.toFixed(2);

  document.getElementById("list").innerHTML = shipments.map(s => `
    <div class="q-row ${selected===s.awb?'active':''}" onclick="selectAwb('${s.awb}')">
      <div class="q-top">
        <span class="awb-id">${s.awb}</span>
        <span class="tag ${s.status}">${s.status}</span>
      </div>
      <div class="q-sub">
        <span class="q-brand">${s.shipment.brand} · ${s.shipment.reason_code}</span>
        <span class="q-cost">₹${s.cost_inr.toFixed(2)}</span>
      </div>
    </div>`).join("");

  if (selected) renderDetail();
}

function selectAwb(awb) {
  selected = awb;
  loadShipments();
}

function renderDetail() {
  const s = shipments.find(x => x.awb === selected);
  if (!s) return;

  document.getElementById("c-title").innerText = `${s.awb} — ${s.shipment.brand}`;
  document.getElementById("c-sub").innerText = `Reason: ${s.shipment.reason_code} · COD: ₹${s.shipment.cod_amount || 0} · ${s.shipment.address.city}`;
  document.getElementById("c-badge").innerHTML = `<span class="tag ${s.status}">${s.status}</span>`;

  const box = document.getElementById("chat");
  box.innerHTML = s.messages.map(m => `
    <div class="bubble ${m.role}">
      <div class="b-meta">${m.role === 'assistant' ? 'Dellivery Agent' : 'Customer'}</div>
      <div>${m.text}</div>
    </div>`).join("");
  box.scrollTop = box.scrollHeight;

  document.getElementById("inspector").innerHTML = `
    <div class="kv"><div class="kv-label">AWB Number</div><div class="kv-val awb-id">${s.awb}</div></div>
    <div class="kv"><div class="kv-label">NDR Reason</div><div class="kv-val kv-sub">${s.shipment.reason_code}</div></div>
    <div class="kv"><div class="kv-label">COD Amount</div><div class="kv-val">₹${s.shipment.cod_amount || 0}</div></div>
    <div class="kv"><div class="kv-label">Destination</div><div class="kv-val kv-sub">${s.shipment.address.city} (${s.shipment.address.pincode})</div></div>
    <div class="divider"></div>
    <div class="kv"><div class="kv-label">TMS Write-Back Action</div><div class="kv-val awb-id">${s.action_taken || 'PENDING'}</div></div>
    <div class="kv"><div class="kv-label">PII Guardrail</div><div class="kv-val kv-sub">Local SQLite only (Redacted before LLM)</div></div>
    <div class="kv"><div class="kv-label">Cumulative Inference Cost</div><div class="kv-val" style="color:var(--text-tertiary);">₹${s.cost_inr.toFixed(4)}</div></div>
  `;
}

async function sendMsg() {
  if (!selected) return;
  const inp = document.getElementById("inp");
  const text = inp.value.trim();
  if (!text) return;
  inp.value = "";
  await fetch(`/chat/${selected}`, {
    method: "POST",
    headers: {"Content-Type":"application/json"},
    body: JSON.stringify({ message: text })
  });
  await loadShipments();
}

loadShipments();
</script>
</body>
</html>"""
