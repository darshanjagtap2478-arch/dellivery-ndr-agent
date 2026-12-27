import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
import httpx

BASE_URL = os.getenv("TMS_BASE_URL", "https://cloudfront.net").rstrip("/")
IST = timezone(timedelta(hours=5, minutes=30))

class TMSClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self._last_call = 0.0

    def _pace(self):
        # Stay safely under 30 requests/minute per API key (1 req every 2.1s)
        elapsed = time.time() - self._last_call
        if elapsed < 2.1:
            time.sleep(2.1 - elapsed)
        self._last_call = time.time()

    def _request(self, method: str, path: str, params=None, body=None, idempotent_write=False):
        url = f"{BASE_URL}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if idempotent_write:
            raw = f"{self.api_key}:{path}:{json.dumps(body or {}, sort_keys=True)}"
            headers["Idempotency-Key"] = hashlib.sha256(raw.encode()).hexdigest()[:32]

        for attempt in range(5):
            self._pace()
            try:
                with httpx.Client(timeout=15.0) as client:
                    resp = client.request(method, url, params=params, json=body, headers=headers)
                if resp.status_code == 429:
                    wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                    time.sleep(min(wait, 10.0))
                    continue
                if resp.status_code >= 500:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                return resp.status_code, (resp.json() if resp.text else {})
            except httpx.RequestError:
                # Handles dropped responses on writes safely via Idempotency-Key retry
                time.sleep(0.5 * (2 ** attempt))
        return 503, {"error": "TMS unavailable after retries"}

    def poll_open_ndrs(self, max_pages: int = 2):
        records, page = [], 1
        while page <= max_pages:
            code, data = self._request("GET", "/v1/ndr", params={"status": "open", "page": page, "per_page": 50})
            if code != 200:
                break
            items = data.get("items") or data.get("data") or []
            records.extend(items)
            if not data.get("next_page"):
                break
            page += 1
        return records

    def get_shipment(self, awb: str):
        code, data = self._request("GET", f"/v1/shipments/{awb}")
        if code == 200:
            return data
        # Fallback lookup via /v1/ndr?awb=...
        code2, data2 = self._request("GET", "/v1/ndr", params={"awb": awb})
        items = data2.get("items") or data2.get("data") or []
        return items[0] if items else {}

    def check_pincode(self, pincode: str) -> bool:
        code, data = self._request("GET", f"/v1/pincodes/{pincode}")
        if code != 200:
            return False
        return bool(data.get("serviceable", data.get("valid", True)))

    def schedule_reattempt(self, awb: str, day_offset: int, slot: str, note: str = "Customer confirmed via chat"):
        # Enforce: today to +3 days (IST), never Sunday
        target = datetime.now(IST).date() + timedelta(days=max(0, min(day_offset, 3)))
        if target.weekday() == 6:  # Sunday -> shift to Monday
            target += timedelta(days=1)
        payload = {"date": target.isoformat(), "slot": slot, "note": note}
        return self._request("POST", f"/v1/shipments/{awb}/reattempt", body=payload, idempotent_write=True)

    def update_address(self, awb: str, line1: str, landmark: str, city: str, pincode: str):
        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return self._request("POST", f"/v1/shipments/{awb}/address", body=payload, idempotent_write=True)

    def switch_to_prepaid(self, awb: str):
        return self._request("POST", f"/v1/shipments/{awb}/payment-mode", body={"mode": "prepaid"}, idempotent_write=True)

    def confirm_rto(self, awb: str, reason: str = "Customer refused / did not order"):
        return self._request("POST", f"/v1/shipments/{awb}/rto", body={"reason": reason}, idempotent_write=True)

    def opt_out(self, awb: str):
        return self._request("POST", f"/v1/shipments/{awb}/opt-out", body={}, idempotent_write=True)
