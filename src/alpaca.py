"""Minimal Alpaca client. PAPER ONLY - the live URL is refused."""
import os
import time

import requests

PAPER_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"


class AlpacaError(Exception):
    pass


class Alpaca:
    def __init__(self, key=None, secret=None, base_url=None):
        self.key = key or os.environ.get("ALPACA_API_KEY", "")
        self.secret = secret or os.environ.get("ALPACA_SECRET_KEY", "")
        base = (base_url or os.environ.get("ALPACA_BASE_URL") or PAPER_URL).rstrip("/")
        if base.endswith("/v2"):
            base = base[:-3]
        if "paper-api" not in base:
            raise AlpacaError("Refusing to run: only the Alpaca PAPER endpoint is allowed.")
        self.base = base
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret})

    def _req(self, method, url, **kw):
        for attempt in range(3):
            try:
                r = self.s.request(method, url, timeout=20, **kw)
            except requests.RequestException as e:
                if attempt == 2:
                    raise AlpacaError(f"{method} {url}: {e}")
                time.sleep(2)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 + attempt * 2)
                continue
            if r.status_code >= 400:
                raise AlpacaError(f"{method} {url} -> {r.status_code}: {r.text[:300]}")
            return r.json() if r.text else {}
        raise AlpacaError(f"{method} {url}: retries exhausted")

    # ---- trading API
    def account(self):
        return self._req("GET", f"{self.base}/v2/account")

    def clock(self):
        return self._req("GET", f"{self.base}/v2/clock")

    def calendar(self, start, end):
        return self._req("GET", f"{self.base}/v2/calendar", params={"start": start, "end": end})

    def positions(self):
        return self._req("GET", f"{self.base}/v2/positions")

    def order(self, order_id):
        return self._req("GET", f"{self.base}/v2/orders/{order_id}")

    def open_orders(self):
        return self._req("GET", f"{self.base}/v2/orders", params={"status": "open", "limit": 500})

    def order_by_client_id(self, client_order_id):
        """The order we sent with this client id, or None when the broker has no such order (404)."""
        try:
            return self._req("GET", f"{self.base}/v2/orders:by_client_order_id",
                             params={"client_order_id": client_order_id})
        except AlpacaError as e:
            if "-> 404" in str(e):
                return None
            raise

    def submit_order(self, symbol, qty, side, client_order_id):
        body = {"symbol": symbol, "qty": str(int(qty)), "side": side, "type": "market",
                "time_in_force": "day", "client_order_id": client_order_id[:120]}
        return self._req("POST", f"{self.base}/v2/orders", json=body)

    def cancel_order(self, order_id):
        return self._req("DELETE", f"{self.base}/v2/orders/{order_id}")

    def asset(self, symbol):
        return self._req("GET", f"{self.base}/v2/assets/{symbol}")

    def get_config(self):
        return self._req("GET", f"{self.base}/v2/account/configurations")

    def set_config(self, **cfg):
        return self._req("PATCH", f"{self.base}/v2/account/configurations", json=cfg)

    # ---- market data API
    def snapshots(self, symbols):
        out = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 50):
            chunk = symbols[i:i + 50]
            try:
                data = self._req("GET", f"{DATA_URL}/v2/stocks/snapshots",
                                 params={"symbols": ",".join(chunk), "feed": "iex"})
                out.update(data or {})
            except AlpacaError:
                # one bad symbol must not kill the whole scan: retry one by one, skip the bad ones
                for sym in chunk:
                    try:
                        out.update(self._req("GET", f"{DATA_URL}/v2/stocks/snapshots",
                                             params={"symbols": sym, "feed": "iex"}) or {})
                    except AlpacaError as e:
                        print(f"[warn] snapshot skipped for {sym}: {e}")
        return out

    def daily_dollar_volume(self, symbols, start_iso, end_iso):
        """Average daily traded value per symbol from consolidated (SIP) daily bars.
        The free plan allows SIP data older than 15 minutes, so end_iso must be >15 min ago.
        Returns {} on failure (caller falls back to IEX snapshot volume)."""
        out = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 50):
            chunk = symbols[i:i + 50]
            try:
                data = self._req("GET", f"{DATA_URL}/v2/stocks/bars",
                                 params={"symbols": ",".join(chunk), "timeframe": "1Day",
                                         "start": start_iso, "end": end_iso, "feed": "sip",
                                         "limit": 1000, "adjustment": "raw"})
            except AlpacaError as e:
                print(f"[warn] SIP bars unavailable: {e}")
                return out
            for sym, bars in (data.get("bars") or {}).items():
                vals = [float(b["v"]) * float(b["c"]) for b in bars if b.get("v") and b.get("c")]
                if vals:
                    out[sym] = sum(vals) / len(vals)
        return out

    def news(self, start_iso, limit=50, pages=3):
        items, token = [], None
        for _ in range(pages):
            params = {"start": start_iso, "limit": limit, "sort": "desc", "include_content": "false"}
            if token:
                params["page_token"] = token
            data = self._req("GET", f"{DATA_URL}/v1beta1/news", params=params)
            items.extend(data.get("news", []))
            token = data.get("next_page_token")
            if not token:
                break
        return items


def snapshot_price(snap):
    """Best current price from a snapshot (latest trade, else quote mid, else daily close)."""
    if not snap:
        return None
    lt = (snap.get("latestTrade") or {}).get("p")
    if lt:
        return float(lt)
    q = snap.get("latestQuote") or {}
    if q.get("ap") and q.get("bp"):
        return (float(q["ap"]) + float(q["bp"])) / 2
    db = snap.get("dailyBar") or {}
    return float(db["c"]) if db.get("c") else None


def snapshot_prev_close(snap):
    pb = (snap or {}).get("prevDailyBar") or {}
    return float(pb["c"]) if pb.get("c") else None


def snapshot_dollar_volume(snap):
    pb = (snap or {}).get("prevDailyBar") or {}
    try:
        return float(pb.get("v", 0)) * float(pb.get("c", 0))
    except (TypeError, ValueError):
        return 0.0
