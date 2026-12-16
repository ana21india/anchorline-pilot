"""Risk gate, order execution, reconciliation with the broker, and the learning loop."""
import math
from datetime import timedelta

from .alpaca import snapshot_price, snapshot_prev_close
from .state import iso, next_trade_id, now_utc

ACTIVE = ("queued", "entry_pending", "open", "exit_pending")


# ---------------------------------------------------------------- helpers
def effective_caps(rules):
    cap = float(rules["max_position_pct"])
    return {
        "cap": cap,
        "entry_max": min(float(rules["entry_max_pct"]), cap - 1.0),
        "entry_min": min(float(rules["entry_min_pct"]), cap - 1.5),
        "trim_trigger": min(float(rules["trim_trigger_pct"]), cap - 0.2),
        "trim_to": min(float(rules["trim_to_pct"]), cap - 1.0),
    }


def deadline_date(ctx, entry_date):
    n = max(1, int(ctx.rules["max_hold_trading_days"]))
    days = ctx.trading_days
    if entry_date not in days:
        later = [d for d in days if d >= entry_date]
        if not later:
            return entry_date
        entry_date = later[0]
    i = days.index(entry_date)
    # never later than the last pilot day: positions must be flat when the pilot ends
    return min(days[min(i + n - 1, len(days) - 1)], ctx.settings["pilot"]["end_date"])


def _submit(ctx, sym, qty, side, cid):
    """Send an order. After ANY error, ask the broker whether it got the order before giving up: a timeout or a
    retried POST can leave an accepted order behind, and treating that as 'rejected' loses track of real shares."""
    try:
        return ctx.broker.submit_order(sym, qty, side, cid)
    except Exception as e:  # noqa: BLE001
        try:
            found = ctx.broker.order_by_client_id(cid)
        except Exception as e2:  # noqa: BLE001
            ctx.log(f"order:{side}:lookup", e2)
            return {"id": None, "client_order_id": cid, "status": "unknown"}   # resolved by reconcile
        if found and found.get("symbol", sym) == sym and found.get("side", side) == side:
            ctx.log(f"order:{side} accepted despite error, recovered by client id", e)
            return found
        raise


def sector_banned(rules, sector):
    """The ban that applies to this sector, if any (case-insensitive substring, same rule the scan uses)."""
    for b in rules.get("banned_sectors") or []:
        if b and str(b).lower() in str(sector or "").lower():
            return b
    return None


def buy_cid(t):
    """Same stock + same news story = same id, so a replayed run can never place a second buy."""
    import hashlib
    key = str(t["news"].get("id") or t["news"].get("url") or t["id"])
    return f"anc-b-{t['ticker']}-{hashlib.sha1(key.encode()).hexdigest()[:12]}"


def sell_cid(t):
    """Each sale attempt of a trade has its own number; a replay of attempt n finds the existing order."""
    return f"anc-s-{t['ticker']}-{t['id']}-{t.get('sell_n', 0) + 1}"


def _minutes_since(ts):
    from datetime import datetime
    return (now_utc() - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds() / 60


def _fetch_order(ctx, rec):
    """Current state of an order we sent, by broker id or (when the reply was lost) by client id."""
    if rec.get("order_id"):
        return ctx.broker.order(rec["order_id"])
    o = ctx.broker.order_by_client_id(rec["client_order_id"])
    if o:
        rec["order_id"] = o.get("id")
        return o
    from datetime import datetime
    age = (now_utc() - datetime.fromisoformat(rec["submitted_at"].replace("Z", "+00:00"))).total_seconds() / 60
    if age >= 10:      # the broker never saw it
        return {"status": "canceled", "filled_qty": "0", "filled_avg_price": None}
    return {"status": "new", "filled_qty": "0", "filled_avg_price": None}


def pending_buy_notional(st):
    tot = 0.0
    for t in st["trades"]:
        if t["status"] == "entry_pending":
            tot += t["entry"]["qty_ordered"] * t["entry"]["est_price"]
    return tot


def entries_today(ctx):
    return sum(1 for t in ctx.state["trades"]
               if t.get("entry", {}).get("session_date") == ctx.session_date
               and t["status"] not in ("queued", "expired"))


# ---------------------------------------------------------------- queueing (pre-market)
_STOP = set("the a an and or of to in on for with as at by from is are was were its it this that has have after "
            "will new says said stock stocks shares share why how what today jump jumped jumps surge surges rally "
            "rallies falls announces announced announce reports report".split())


def event_tokens(headline):
    import re
    return {w for w in re.findall(r"[a-z0-9$%.]+", str(headline).lower().replace(",", "")) if len(w) > 2 and w not in _STOP}


def same_event(ticker, tok_a, tok_b):
    a, b = tok_a - {ticker.lower()}, tok_b - {ticker.lower()}
    common = a & b
    return len(common) >= 3 and len(common) / max(1, min(len(a), len(b))) >= 0.6


def already_traded_event(st, c, days=5):
    """A trade (open or already sold) exists for this stock on what is clearly the same news story."""
    tok = event_tokens(c["news"]["headline"])
    for t in st["trades"]:
        if t["ticker"] != c["ticker"] or t["status"] in ("rejected", "expired", "cancelled"):
            continue
        if t["news"].get("id") == c["news"].get("id") or same_event(c["ticker"], tok, event_tokens(t["news"]["headline"])):
            return t
    return None


def queue_candidates(ctx, candidates):
    st = ctx.state
    queued = {t["ticker"] for t in st["trades"] if t["status"] in ACTIVE}
    n = 0
    for c in candidates:
        dup = already_traded_event(st, c)
        if dup:
            ctx.decision(c, f"skipped: same news event already traded as {dup['id']} (another publisher or after its sale)")
            continue
        if c["ticker"] in queued:
            continue
        t = {"id": next_trade_id(st), "ticker": c["ticker"], "status": "queued",
             "created_at": iso(), "session_date": ctx.session_date, **{k: c[k] for k in (
                 "news", "event_type", "sector", "confidence", "trust", "score", "rationale", "key_risk",
                 "price_at_signal", "prev_close", "dollar_volume")},
             "risk_checks": [], "entry": {}, "exit": {}, "trims": [], "realized_pnl": 0.0}
        st["trades"].append(t)
        queued.add(c["ticker"])
        n += 1
    return n


def expire_stale_queue(ctx):
    for t in ctx.state["trades"]:
        if t["status"] == "queued" and t["session_date"] < ctx.session_date:
            t["status"] = "expired"
            t["note"] = "Queued signal not executed in its session; expired (news is now stale)."


# ---------------------------------------------------------------- telegram: veto channel
def process_telegram(ctx):
    from .telegram import parse_command
    st = ctx.state
    try:
        texts, nxt = ctx.tg.updates(st["meta"].get("tg_offset"))
    except Exception as e:  # noqa: BLE001
        ctx.log("telegram:poll", e)
        return
    st["meta"]["tg_offset"] = nxt
    for text in texts:
        cmd, tid = parse_command(text)
        if cmd == "stop":
            hit = [t for t in st["trades"] if t["status"] == "queued" and t.get("announced_at")
                   and (tid is None or t["id"] == tid)]
            for t in hit:
                t["vetoed"] = True
                t["note"] = "Vetoed by a human on Telegram before execution."
            ctx.notify(f"Veto received: {', '.join(t['id'] + ' ' + t['ticker'] for t in hit)} will NOT be bought."
                       if hit else "No pending planned buy to stop.")
        elif cmd == "status":
            snap = st["snapshots"][-1] if st["snapshots"] else {}
            open_t = [t for t in st["trades"] if t["status"] in ("open", "exit_pending", "entry_pending")]
            done = sum(1 for t in st["trades"] if t["status"] == "closed")
            ctx.notify(f"Equity ${snap.get('equity', 0):,.2f}, cash ${snap.get('cash', 0):,.2f}. "
                       f"Open: {', '.join(t['ticker'] for t in open_t) or 'none'}. Completed trades: {done}/20.")


def announce_and_wait(ctx, t):
    """True when the veto window has passed and the trade may proceed to the risk gate."""
    if not ctx.tg:
        return True
    mins = int(ctx.settings.get("telegram", {}).get("veto_minutes", 10))
    if not t.get("announced_at"):
        t["announced_at"] = iso()
        t["veto_until"] = iso(now_utc() + timedelta(minutes=mins))
        n = t["news"]
        ctx.notify(f"PLANNED BUY {t['ticker']} [{t['id']}] score {t['score']:.2f} "
                   f"(confidence {t['confidence']:.2f}, source trust {t['trust']:.2f})\n"
                   f"Why: {t['rationale']}\nNews: {n['headline']} ({n['source_name']}) {n['url']}\n"
                   f"It will be bought automatically in about {mins} minutes (and only if the risk rules pass). "
                   f"Reply /stop {t['id']} to veto.")
        return False
    return iso() >= t["veto_until"]


# ---------------------------------------------------------------- risk gate
def check_and_size(ctx, t, account, open_syms):
    """Return (qty, checks) or (0, checks-with-failure). Every check is recorded."""
    r, st = ctx.rules, ctx.state
    caps = effective_caps(r)
    checks = []

    def fail(msg):
        checks.append("FAIL " + msg)
        return 0, checks

    if r.get("trading_paused"):
        return fail("trading paused by current pilot conditions")
    if not (ctx.settings["pilot"]["start_date"] <= ctx.session_date <= ctx.settings["pilot"]["end_date"]):
        return fail("outside pilot window, no new entries")
    if ctx.minutes_to_close <= r["no_entries_last_minutes"]:
        return fail(f"less than {r['no_entries_last_minutes']} min to close")
    if not t.get("news", {}).get("url"):
        return fail("no news link (rule: every trade needs a news event)")
    checks.append("ok news event with link")
    try:
        from datetime import datetime
        age = (now_utc() - datetime.fromisoformat(t["news"]["published_at"].replace("Z", "+00:00"))).total_seconds() / 3600
        checks.append(f"ok news is {age:.1f} h old (max {r['max_news_age_hours']} h): {t['news']['source_name']}")
    except (KeyError, ValueError, TypeError):
        pass
    checks.append(f"ok quality score {t['score']:.2f} >= {r['min_score']} "
                  f"(confidence {t['confidence']:.2f} x source trust {t['trust']:.2f}/0.50)")
    if t.get("dollar_volume"):
        checks.append(f"ok liquidity: avg daily traded value ${t['dollar_volume'] / 1e6:,.0f}M >= ${r['min_dollar_volume'] / 1e6:,.0f}M")
    if entries_today(ctx) >= r["max_new_trades_per_day"]:
        return fail(f"daily entry limit {r['max_new_trades_per_day']} reached")
    if len(open_syms) >= r["max_open_positions"]:
        return fail(f"max open positions {r['max_open_positions']} reached")
    if t["ticker"] in open_syms:
        return fail("already holding this stock")
    if t["ticker"] in (r.get("banned_tickers") or []):
        return fail("ticker banned by current rules")
    hit = sector_banned(r, t.get("sector"))
    if hit:
        return fail(f"sector banned by current rules ({hit})")
    allowed = r.get("allowed_tickers_only") or []
    if allowed and t["ticker"] not in allowed:
        return fail("ticker not in allowed list")
    try:
        asset = ctx.broker.asset(t["ticker"])
    except Exception as e:  # noqa: BLE001
        return fail(f"asset lookup failed: {e}")
    if not asset.get("tradable") or asset.get("status") != "active":
        return fail("asset not tradable")
    if asset.get("exchange") not in ctx.settings["allowed_exchanges"]:
        return fail(f"exchange {asset.get('exchange')} not allowed (no OTC)")
    checks.append(f"ok tradable on {asset.get('exchange')}")

    snap = ctx.broker.snapshots([t["ticker"]]).get(t["ticker"])
    price = snapshot_price(snap)
    prev = snapshot_prev_close(snap) or t.get("prev_close")
    if not price or price < r["min_price"]:
        return fail(f"price {price} below minimum {r['min_price']}")
    checks.append(f"ok price ${price:,.2f} >= ${r['min_price']:.0f}")
    if prev:
        gap = (price / prev - 1) * 100
        if gap > r["max_gap_pct"]:
            return fail(f"already up {gap:.1f}% vs previous close (> {r['max_gap_pct']}%), news likely priced in")
        checks.append(f"ok move since prev close {gap:+.1f}%")

    equity = float(account["equity"])
    cash = float(account["cash"])
    span = max(1e-9, 1.0 - r["min_score"])
    frac = max(0.0, min(1.0, (t["score"] - r["min_score"]) / span))
    size_pct = caps["entry_min"] + (caps["entry_max"] - caps["entry_min"]) * frac
    notional = equity * size_pct / 100
    reserve = equity * r["min_cash_pct"] / 100
    available = cash - pending_buy_notional(st) - reserve
    if available <= 0:
        return fail(f"cash reserve: available ${available:,.0f} after keeping {r['min_cash_pct']}% cash")
    notional = min(notional, available / 1.01)
    qty = math.floor(notional / (price * 1.01))
    if qty < 1:
        return fail("position too small after cash limits")
    weight = qty * price / equity * 100
    if weight > caps["cap"]:
        return fail(f"would be {weight:.1f}% of portfolio (> {caps['cap']}%)")
    checks.append(f"ok size {weight:.1f}% of portfolio (cap {caps['cap']}%)")
    checks.append(f"ok cash after order ~${cash - pending_buy_notional(st) - qty * price:,.0f} "
                  f"(reserve ${reserve:,.0f}, no margin)")
    t["_price"] = price
    return qty, checks


def execute_entries(ctx, extra_candidates=()):
    st = ctx.state
    queue_candidates(ctx, extra_candidates)
    queued = sorted([t for t in st["trades"] if t["status"] == "queued" and t["session_date"] == ctx.session_date],
                    key=lambda t: t["score"], reverse=True)
    if not queued:
        return 0
    account = ctx.broker.account()
    open_syms = {t["ticker"] for t in st["trades"] if t["status"] in ("entry_pending", "open", "exit_pending")}
    placed = 0
    for t in queued:
        if t.get("vetoed"):
            t["status"] = "rejected"
            ctx.decision(t, "vetoed by a human on Telegram")
            continue
        if not announce_and_wait(ctx, t):
            continue                      # inside the veto window: try again next tick
        qty, checks = check_and_size(ctx, t, account, open_syms)
        t["risk_checks"] = checks
        if qty < 1:
            reason = checks[-1][5:] if checks else "risk check failed"
            # temporary blocks (limits, time) keep it queued for a later tick this session
            if any(k in reason for k in ("daily entry limit", "max open positions", "cash reserve", "min to close")):
                t["last_block"] = reason
                continue
            t["status"] = "rejected"
            t["note"] = "Risk gate: " + reason
            ctx.decision(t, "rejected by risk gate: " + reason)
            ctx.notify(f"NOT BOUGHT {t['ticker']} [{t['id']}]: risk gate - {reason}")
            continue
        try:
            o = _submit(ctx, t["ticker"], qty, "buy", buy_cid(t))
        except Exception as e:  # noqa: BLE001
            t["status"] = "rejected"
            t["note"] = f"Order rejected by broker: {e}"
            ctx.log("order:buy", e)
            continue
        t["status"] = "entry_pending"
        t["entry"] = {"order_id": o.get("id"), "client_order_id": o.get("client_order_id"),
                      "qty_ordered": qty, "est_price": t.pop("_price"), "submitted_at": iso(),
                      "session_date": ctx.session_date}
        open_syms.add(t["ticker"])
        placed += 1
        print(f"[trade] BUY {qty} {t['ticker']} ({t['id']}) score={t['score']}")
        ctx.notify(f"BUY ORDER {t['ticker']} [{t['id']}]: {qty} sh at about ${t['entry']['est_price']:.2f}. "
                   f"Checks: " + "; ".join(c for c in checks if c.startswith('ok'))[:600])
    return placed


# ---------------------------------------------------------------- exits
def submit_exit(ctx, t, reason, qty=None):
    q = int(qty or t["entry"]["qty_held"])
    if q < 1:
        return
    try:
        o = _submit(ctx, t["ticker"], q, "sell", sell_cid(t))
    except Exception as e:  # noqa: BLE001
        ctx.log("order:sell", e)
        ctx.notify_daily(f"sale-failed:{t['ticker']}", f"SALE FAILED for {t['ticker']} [{t['id']}]: the broker did not "
                         f"accept the sell order ({str(e)[:150]}). The system retries every run; check the position.")
        return
    t["sell_n"] = t.get("sell_n", 0) + 1
    if qty is None:
        t["status"] = "exit_pending"
        t["exit"] = {"order_id": o.get("id"), "client_order_id": o.get("client_order_id"),
                     "reason": reason, "submitted_at": iso(), "qty": q}
        print(f"[trade] SELL {q} {t['ticker']} ({t['id']}): {reason}")
        ctx.notify(f"SELL ORDER {t['ticker']} [{t['id']}]: {q} sh. Reason: {reason}")
    else:
        t["trims"].append({"order_id": o.get("id"), "client_order_id": o.get("client_order_id"), "qty": q, "reason": reason, "submitted_at": iso(),
                           "status": "pending"})
        t["trim_pending"] = True
        print(f"[trade] TRIM {q} {t['ticker']} ({t['id']}): {reason}")


CLOSE_REASON = "closed on the investment head's instruction (email)"


def _no_position(ctx, t):
    """Our books say 'open' but the broker holds none (e.g. the state file from before our sale was restored).
    If our sale order exists at the broker, adopt it so the trade closes with the real fill; otherwise alert."""
    if not ctx.is_open:
        return
    cid = sell_cid(t)
    try:
        o = ctx.broker.order_by_client_id(cid)
    except Exception as e:  # noqa: BLE001
        ctx.log(f"book-sync:{t['id']}", e)
        return
    if o and o.get("side", "sell") == "sell":
        t["status"] = "exit_pending"
        t["sell_n"] = t.get("sell_n", 0) + 1
        t["exit"] = {"order_id": o.get("id"), "client_order_id": cid, "submitted_at": iso(),
                     "reason": "sale found at the broker after the saved state was out of date", "qty": t["entry"]["qty_held"]}
        ctx.notify(f"BOOKS RESYNCED {t['ticker']} [{t['id']}]: the sale had already happened at the broker.")
    else:
        ctx.notify_daily(f"no-position:{t['id']}", f"TRADE WITH NO POSITION {t['ticker']} [{t['id']}]: our books show it "
                         "open but the broker holds no shares and has no sale of ours on record. Needs a human look.")


def manage_exits(ctx, positions):
    r = ctx.rules
    pos = {p["symbol"]: p for p in positions}
    for t in ctx.state["trades"]:                     # a planned buy that was told not to happen
        if t["status"] == "queued" and t["ticker"] in (r.get("close_positions") or []):
            t["status"] = "rejected"
            t["note"] = "cancelled before buying: investment head asked to close/avoid this ticker (email)"
            ctx.decision(t, "vetoed: investment head asked to close this ticker (email)")
    for t in ctx.state["trades"]:
        if t["status"] != "open" or t.get("trim_pending"):
            continue
        p = pos.get(t["ticker"])
        if not p:
            _no_position(ctx, t)
            continue
        plpc = float(p.get("unrealized_plpc") or 0) * 100
        t["deadline_date"] = deadline_date(ctx, t["entry"]["session_date"])
        if t["ticker"] in (r.get("close_positions") or []):
            submit_exit(ctx, t, CLOSE_REASON)
        elif r.get("close_all_positions"):
            submit_exit(ctx, t, "pilot conditions changed: close all positions")
        elif t["ticker"] in (r.get("banned_tickers") or []):
            submit_exit(ctx, t, "pilot conditions changed: ticker now banned")
        elif sector_banned(r, t.get("sector")):
            submit_exit(ctx, t, f"pilot conditions changed: sector now banned ({sector_banned(r, t.get('sector'))})")
        elif plpc <= -r["stop_loss_pct"]:
            submit_exit(ctx, t, f"stop-loss hit ({plpc:.1f}%)")
        elif plpc >= r["take_profit_pct"]:
            submit_exit(ctx, t, f"take-profit hit ({plpc:+.1f}%)")
        elif ctx.session_date > t["deadline_date"]:
            submit_exit(ctx, t, "past holding deadline, selling immediately")
        elif ctx.session_date == t["deadline_date"] and ctx.minutes_to_close <= r["exit_window_minutes"]:
            submit_exit(ctx, t, f"holding limit: {r['max_hold_trading_days']} trading days reached")


def enforce_caps(ctx, account, positions):
    caps = effective_caps(ctx.rules)
    equity = float(account["equity"])
    by_sym = {t["ticker"]: t for t in ctx.state["trades"] if t["status"] == "open"}
    for p in positions:
        t = by_sym.get(p["symbol"])
        if not t or t.get("trim_pending"):
            continue
        mv, price = float(p["market_value"]), float(p["current_price"])
        w = mv / equity * 100
        if w > caps["trim_trigger"]:
            q = math.ceil((mv - equity * caps["trim_to"] / 100) / price)
            q = min(q, int(float(p["qty"])))
            if q >= int(float(p["qty"])):
                submit_exit(ctx, t, f"position {w:.1f}% of portfolio exceeds cap")
            elif q >= 1:
                submit_exit(ctx, t, f"trim: position {w:.1f}% > {caps['trim_trigger']}%, back to {caps['trim_to']}%", qty=q)


# ---------------------------------------------------------------- reconciliation
def _filled(o):
    return float(o.get("filled_qty") or 0), float(o.get("filled_avg_price") or 0)


def reconcile(ctx):
    st = ctx.state
    done = ("filled", "canceled", "expired", "rejected", "done_for_day")
    for t in st["trades"]:
        try:
            if t["status"] == "entry_pending":
                o = _fetch_order(ctx, t["entry"])
                q, px = _filled(o)
                if q > 0 and o["status"] not in done and o.get("id") and _minutes_since(t["entry"]["submitted_at"]) >= 10:
                    # part-filled for 10 minutes: stop waiting for the rest, keep and manage what we own
                    try:
                        ctx.broker.cancel_order(o["id"])
                    except Exception as e:  # noqa: BLE001
                        ctx.log(f"cancel-rest:{t['id']}", e)      # e.g. it just filled completely; re-read below
                    o = _fetch_order(ctx, t["entry"])
                    q, px = _filled(o)
                    if o["status"] in done:
                        t["entry"]["partial"] = q < t["entry"].get("qty_ordered", q)
                        if t["entry"]["partial"]:
                            ctx.notify(f"PART FILL {t['ticker']} [{t['id']}]: {q:g} of {t['entry'].get('qty_ordered')} sh "
                                       "bought; the rest of the order was cancelled after 10 minutes.")
                if o["status"] in done or (q > 0 and o["status"] == "filled"):
                    if q > 0:
                        t["status"] = "open"
                        t["entry"].update({"qty_filled": q, "qty_held": q, "price": px,
                                           "filled_at": o.get("filled_at") or iso()})
                        t["deadline_date"] = deadline_date(ctx, t["entry"]["session_date"])
                        t["deadline_at_entry"] = t["deadline_date"]
                        ctx.notify(f"BOUGHT {t['ticker']} [{t['id']}]: {q:g} sh at ${px:,.2f}. "
                                   f"Must be sold by close of {t['deadline_date']}.")
                    else:
                        t["status"] = "cancelled"
                        t["note"] = f"Buy order {o['status']} without fill"
            if t.get("trim_pending"):
                for tr in t["trims"]:
                    if tr["status"] != "pending":
                        continue
                    o = _fetch_order(ctx, tr)
                    if o["status"] in done:
                        q, px = _filled(o)
                        tr.update({"status": "filled" if q else o["status"], "filled_qty": q, "price": px})
                        if q:
                            t["entry"]["qty_held"] -= q
                            t["realized_pnl"] += (px - t["entry"]["price"]) * q
                t["trim_pending"] = any(tr["status"] == "pending" for tr in t["trims"])
            if t["status"] == "exit_pending":
                o = _fetch_order(ctx, t["exit"])
                q, px = _filled(o)
                if o["status"] in done:
                    if q > 0:
                        t["realized_pnl"] += (px - t["entry"]["price"]) * q
                        t["entry"]["qty_held"] -= q
                        t["exit"].update({"price": px, "filled_qty": q, "filled_at": o.get("filled_at") or iso()})
                    if t["entry"]["qty_held"] <= 0:
                        close_trade(ctx, t)
                    else:
                        t["status"] = "open"   # unfilled / partial: retry next tick
        except Exception as e:  # noqa: BLE001
            ctx.log(f"reconcile:{t['id']}", e)


HELD_NEWS_SYSTEM = """You protect a cautious long-only paper portfolio. Each item is NEW news about a stock we currently
hold, which we bought on positive news. Decide if the news is clearly NEGATIVE and material enough that we should sell
now instead of waiting (guidance cut, fraud/probe, CEO exit, offering/dilution, product failure, downgrade with cause,
lawsuit, halted trading, deal collapse). Routine, neutral or positive news: exit=false.
Return JSON only: {"evaluations":[{"id":"<item id>","exit":true|false,"reason":"<one short sentence>"}]}"""


def exit_on_news(ctx):
    """Read fresh news about the stocks we hold; sell early if it is clearly bad. Checked at the normal scan pace."""
    st = ctx.state
    open_t = [t for t in st["trades"] if t["status"] == "open"]
    if not open_t:
        return
    last = st["meta"].get("last_held_news_at")
    if last:
        from datetime import datetime
        age = (now_utc() - datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() / 60
        if age < ctx.settings["schedule"]["scan_interval_minutes"]:
            return
    st["meta"]["last_held_news_at"] = iso()
    items = getattr(ctx, "news_cache", None)
    if items is None:                 # no scan this run (e.g. entries closed): download once ourselves
        try:
            items = ctx.fetch_news(ctx.rules)
            from . import signals
            signals.record_macro(ctx, items)
        except Exception as e:  # noqa: BLE001
            ctx.log("held-news:fetch", e)
            st["meta"]["last_held_news_at"] = last
            return
    seen = st.setdefault("held_news_seen", {})
    by_t = {t["ticker"]: t for t in open_t}
    todo = []
    for it in items:
        if not it.get("url") or it["id"] in seen:
            continue
        for tk in it.get("tickers") or []:
            t = by_t.get(tk)
            if not t:
                continue
            since = (t.get("entry") or {}).get("submitted_at") or t["created_at"]
            if it["id"] != t["news"].get("id") and str(it.get("published_at", "")) >= since:
                todo.append((t, it))
                break
    if not todo:
        return
    import json
    payload = [{"id": it["id"], "ticker": t["ticker"], "published_at": it.get("published_at"),
                "headline": it["headline"], "summary": it.get("summary", "")} for t, it in todo]
    try:
        out = ctx.llm.json("held_news_review", HELD_NEWS_SYSTEM, "Items:\n" + json.dumps(payload, ensure_ascii=False),
                           max_tokens=2000)
    except Exception as e:  # noqa: BLE001
        ctx.log("llm:held_news_review", e)
        return                                   # not marked seen: tried again next time
    for t, it in todo:
        seen[it["id"]] = iso()
    for ev in (out.get("evaluations") if isinstance(out, dict) else out) or []:
        match = next(((t, it) for t, it in todo if it["id"] == str(ev.get("id"))), None)
        if match and ev.get("exit") and match[0]["status"] == "open":
            t, it = match
            ctx.notify(f"ADVERSE NEWS on held {t['ticker']}: {it['headline'][:120]}. Selling early.")
            submit_exit(ctx, t, f"adverse news: {it['headline'][:100]} ({str(ev.get('reason', ''))[:120]})")
    if len(seen) > 1500:
        st["held_news_seen"] = dict(sorted(seen.items(), key=lambda kv: kv[1])[-1000:])


def reconcile_positions(ctx, positions):
    """Every share at the broker must belong to a trade we know. A position with no matching trade (lost state, a
    manual order, a lost reply we could not resolve) is reported once a day and sold, so it can never sit unmanaged."""
    st = ctx.state
    known = {t["ticker"] for t in st["trades"] if t["status"] in ("entry_pending", "open", "exit_pending")}
    sold = st["meta"].setdefault("orphans", {})
    for p in positions:
        sym, qty = p["symbol"], int(float(p.get("qty") or 0))
        if sym in known or qty < 1 or not ctx.is_open:
            continue
        key = f"{sym}:{ctx.session_date}"
        n = sold.get(key, 0)
        if n == 0:
            ctx.notify(f"UNMATCHED POSITION {sym}: {qty} sh at the broker but no trade of ours owns them. Selling them now.")
        try:
            _submit(ctx, sym, qty, "sell", f"anc-orphan-{sym}-{ctx.session_date}-{n + 1}")
            sold[key] = n + 1
        except Exception as e:  # noqa: BLE001
            ctx.log("order:orphan-sell", e)


def close_trade(ctx, t):
    cost = t["entry"]["price"] * t["entry"]["qty_filled"]
    t["status"] = "closed"
    t["realized_pnl"] = round(t["realized_pnl"], 2)
    t["return_pct"] = round(t["realized_pnl"] / cost * 100, 3) if cost else 0.0
    t["closed_at"] = iso()
    t["closed_session"] = ctx.session_date
    learn(ctx, t)
    ctx.notify(f"TRADE CLOSED {t['ticker']} [{t['id']}]: {t['return_pct']:+.2f}% (${t['realized_pnl']:+,.2f}). "
               f"{t.get('exit', {}).get('reason', '')}. {t.get('learning', '')}")
    if t.get("exit", {}).get("reason") == CLOSE_REASON and ctx.mail:
        import os
        try:
            ctx.mail.send(os.environ.get("REPORT_TO", "squad_1@pg27.mesaschool.co"),
                          f"Done: {t['ticker']} position closed",
                          f"As instructed, the {t['ticker']} position is closed.\n\n"
                          f"Sold {t['entry'].get('qty_filled')} shares at ${t['exit'].get('price', 0):,.2f} "
                          f"(bought at ${t['entry'].get('price', 0):,.2f}).\n"
                          f"Result: {t['return_pct']:+.2f}% (${t['realized_pnl']:+,.2f}). Trade {t['id']}.\n"
                          f"Alpaca order ID: {t['exit'].get('order_id')}\n\n— Anchorline Pilot System (automated)")
        except Exception as e:  # noqa: BLE001
            ctx.log("email:close-confirmation", e)


# ---------------------------------------------------------------- learning loop
def learn(ctx, t):
    cfg = ctx.settings["learning"]
    key = t["news"]["source_key"]
    src = ctx.state["sources"].setdefault(key, {"trust": 0.5, "prior": 0.5, "wins": 0, "losses": 0,
                                                "trades": 0, "history": []})
    forced = t.get("exit", {}).get("reason", "").startswith(("pilot conditions changed", CLOSE_REASON))
    if forced or t["return_pct"] == 0:
        t["learning"] = f"source {key} not scored (" + ("sale forced by a rule" if forced else "no gain or loss") + ")"
        return
    old = src["trust"]
    delta = cfg["rate"] * math.tanh(t["return_pct"] / cfg["scale_pct"])
    src["trust"] = round(max(cfg["min_trust"], min(cfg["max_trust"], old + delta)), 4)
    src["trades"] += 1
    src["wins" if t["return_pct"] > 0 else "losses"] += 1
    src["history"].append({"at": iso(), "trade_id": t["id"], "ticker": t["ticker"],
                           "return_pct": t["return_pct"], "old": old, "new": src["trust"]})
    t["learning"] = f"source {key} trust {old:.2f} -> {src['trust']:.2f}"
