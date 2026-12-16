"""Regression tests for the fixes in FIXES (phase 1-4). Heavy tests run the offline simulation in subprocesses."""
import copy
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

os.environ.setdefault("AUTHORISED_EMAIL", "squad_1@pg27.mesaschool.co")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_sim(seed, emails=False, end="2026-12-18"):
    env = dict(os.environ, SIM_SEED=str(seed), SIM_EMAILS="1" if emails else "0", SIM_END=end, SIM_JSON="1",
               PYTHONPATH=ROOT)
    out = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "simulate.py")], env=env,
                         capture_output=True, text=True, timeout=600)
    lines = [l for l in out.stdout.splitlines() if l.startswith("SIMJSON ")]
    assert lines, "simulation produced no summary:\n" + out.stdout[-800:] + out.stderr[-800:]
    return json.loads(lines[0][8:])


def test_A_twenty_trades_closed_by_pilot_end_every_seed():
    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(run_sim, range(1, 13)))
    # control: the harness works (trades happen, no broker violations)
    assert all(r["orders"] > 0 and not r["violations"] for r in results), results
    bad = [(i + 1, r["closed"], r["open_positions"]) for i, r in enumerate(results)
           if r["closed"] < 20 or r["open_positions"]]
    assert not bad, f"seed, closed, still-open: {bad}"


# ---------------------------------------------------------------- tiny scripted broker + context for unit-level tests
sys.path.insert(0, ROOT)
from src import state as state_mod  # noqa: E402
from src import trading  # noqa: E402
from src.main import Context  # noqa: E402

DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22"]


class ScriptedBroker:
    """Fills market orders at once. Can accept an order and then lose the reply, like a network timeout."""

    def __init__(self, px=None):
        self.cash, self.pos, self.orders, self.by_cid, self.n = 100000.0, {}, {}, {}, 0
        self.px = dict(px or {"AAA": 50.0, "BBB": 20.0})
        self.lose_reply = set()          # sides whose reply is lost after the broker accepted the order
        self.reject_before_accept = set()
        self.submits = []
        self.partial, self.cancelled = {}, []

    def account(self):
        eq = self.cash + sum(q * self.px[s] for s, q in self.pos.items())
        return {"equity": str(eq), "cash": str(self.cash), "last_equity": str(eq), "status": "ACTIVE"}

    def positions(self):
        return [{"symbol": s, "qty": str(q), "avg_entry_price": str(self.px[s]), "current_price": str(self.px[s]),
                 "market_value": str(q * self.px[s]), "unrealized_pl": "0", "unrealized_plpc": "0"}
                for s, q in self.pos.items() if q]

    def daily_dollar_volume(self, syms, start, end):
        return {s: 5e8 for s in syms}

    def asset(self, s):
        return {"tradable": True, "status": "active", "exchange": "NASDAQ"}

    def snapshots(self, syms):
        return {s: {"latestTrade": {"p": self.px[s]}, "prevDailyBar": {"c": self.px[s], "v": 5e6}} for s in syms}

    def submit_order(self, sym, qty, side, cid):
        self.submits.append((sym, qty, side, cid))
        if side in self.reject_before_accept:
            raise RuntimeError("422 insufficient buying power")
        if cid in self.by_cid:
            raise RuntimeError("422 client_order_id must be unique")
        if side == "sell" and qty > self.pos.get(sym, 0):
            raise RuntimeError("403 insufficient qty available for order (no shorting)")
        self.n += 1
        oid = f"o{self.n}"
        p = self.px[sym]
        self.pos[sym] = self.pos.get(sym, 0) + (qty if side == "buy" else -qty)
        self.cash += -qty * p if side == "buy" else qty * p
        status = "filled"
        if side == "buy" and sym in self.partial:                 # fills only part, the rest keeps working
            fq = self.partial[sym]
            self.pos[sym] += fq - qty
            self.cash += (qty - fq) * p
            qty, status = fq, "partially_filled"
        o = {"id": oid, "client_order_id": cid, "symbol": sym, "side": side, "status": status, "filled_qty": str(qty),
             "filled_avg_price": str(p), "filled_at": state_mod.iso()}
        self.orders[oid] = o
        self.by_cid[cid] = o
        if side in self.lose_reply:
            raise TimeoutError("read timed out; reply lost")
        return o

    def order(self, oid):
        return self.orders[oid]

    def cancel_order(self, oid):
        o = self.orders[oid]
        if o["status"] == "partially_filled":
            o["status"] = "canceled"
        self.cancelled.append(oid)

    def order_by_client_id(self, cid):
        return self.by_cid.get(cid)


def make_ctx(broker, rules=None, session="2026-12-16", minutes_to_close=200):
    settings = state_mod.load_settings()
    st = copy.deepcopy(state_mod.EMPTY_STATE)
    st["rules"]["active"] = copy.deepcopy(settings["rules"])
    st["rules"]["active"].update(rules or {})
    st["rules"].setdefault("overrides", {})
    for k, pr in settings.get("source_priors", {}).items():
        st["sources"][k] = {"trust": pr, "prior": pr, "wins": 0, "losses": 0, "trades": 0, "history": []}
    ctx = Context(settings, st, broker, llm=None, mail=None, fetch_news=lambda r: [], tg=None)
    ctx.is_open, ctx.minutes_to_close, ctx.minutes_to_open = True, minutes_to_close, 0
    ctx.session_date, ctx.prev_session, ctx.trading_days = session, DAYS[DAYS.index(session) - 1], DAYS
    ctx.now = state_mod.now_utc()
    return ctx


def queue_trade(ctx, ticker="AAA", news_id="news-1", sector="Technology", score=0.8):
    c = {"ticker": ticker, "news": {"id": news_id, "source_key": "alpaca_benzinga", "source_name": "Alpaca",
                                    "headline": f"{ticker} wins big contract", "summary": "x",
                                    "url": f"https://example.com/{news_id}", "published_at": state_mod.iso(),
                                    "category": "announcement"},
         "event_type": "contract", "sector": sector, "confidence": 0.8, "trust": 0.5, "score": score,
         "rationale": "because", "key_risk": "none", "price_at_signal": 50.0, "prev_close": 50.0, "dollar_volume": 5e8}
    trading.queue_candidates(ctx, [c])
    return ctx.state["trades"][-1]


def test_B_control_buy_then_sell_without_errors():
    b = ScriptedBroker()
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    assert trading.execute_entries(ctx) == 1 and t["status"] == "entry_pending"
    trading.reconcile(ctx)
    assert t["status"] == "open" and b.pos["AAA"] == t["entry"]["qty_filled"]
    trading.submit_exit(ctx, t, "test exit")
    trading.reconcile(ctx)
    assert t["status"] == "closed" and not b.pos.get("AAA")


def test_B_buy_accepted_but_reply_lost_is_not_rejected():
    b = ScriptedBroker()
    b.lose_reply.add("buy")
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    assert t["status"] == "entry_pending", f"order accepted by broker but trade is {t['status']}: {t.get('note')}"
    trading.reconcile(ctx)
    assert t["status"] == "open" and t["entry"]["qty_filled"] == b.pos["AAA"]
    b.lose_reply.clear()
    trading.submit_exit(ctx, t, "test exit")
    trading.reconcile(ctx)
    assert t["status"] == "closed" and not b.pos.get("AAA")


def test_B_sale_with_lost_reply_ends_closed():
    b = ScriptedBroker()
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    b.lose_reply.add("sell")
    trading.submit_exit(ctx, t, "test exit")
    assert t["status"] == "exit_pending", f"sale accepted but trade is {t['status']}"
    trading.reconcile(ctx)
    assert t["status"] == "closed" and not b.pos.get("AAA")


def test_B_genuinely_rejected_buy_is_still_rejected():
    b = ScriptedBroker()
    b.reject_before_accept.add("buy")
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    assert t["status"] == "rejected" and not b.pos


def test_B_lookup_also_fails_then_resolved_next_run():
    b = ScriptedBroker()
    b.lose_reply.add("buy")
    real_lookup = b.order_by_client_id
    b.order_by_client_id = lambda cid: (_ for _ in ()).throw(RuntimeError("network down"))
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    assert t["status"] == "entry_pending" and t["entry"]["order_id"] is None
    b.order_by_client_id = real_lookup          # network is back on the next run
    trading.reconcile(ctx)
    assert t["status"] == "open" and t["entry"]["qty_filled"] == b.pos["AAA"]


# ---------------------------------------------------------------- C: duplicate orders
from datetime import datetime, timedelta, timezone  # noqa: E402


class _Clock:
    def __enter__(self):
        self.t = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
        state_mod.set_clock(lambda: self.t)
        return self

    def advance(self, minutes):
        self.t += timedelta(minutes=minutes)

    def __exit__(self, *a):
        state_mod.set_clock(None)


def test_C_replaying_a_buy_with_old_state_does_not_double_the_shares():
    with _Clock() as clk:
        b = ScriptedBroker()
        ctx = make_ctx(b)
        queue_trade(ctx)
        old_state = copy.deepcopy(ctx.state)              # the state file as committed BEFORE this run
        trading.execute_entries(ctx)
        trading.reconcile(ctx)
        shares = b.pos["AAA"]
        assert shares > 0 and len(b.orders) == 1           # control: one buy, one order
        clk.advance(15)
        ctx2 = make_ctx(b)
        ctx2.state = old_state                               # state commit was lost: replay the same run
        ctx2.rules = old_state["rules"]["active"]
        trading.execute_entries(ctx2)
        trading.reconcile(ctx2)
        assert b.pos["AAA"] == shares, f"shares doubled: {shares} -> {b.pos['AAA']}"
        assert len(b.orders) == 1, f"a second order was created: {[o['client_order_id'] for o in b.orders.values()]}"
        t = old_state["trades"][0]
        assert t["status"] == "open" and t["entry"]["qty_held"] == shares


def test_C_replaying_a_sale_with_old_state_closes_without_a_second_sell():
    with _Clock() as clk:
        b = ScriptedBroker()
        ctx = make_ctx(b)
        queue_trade(ctx)
        trading.execute_entries(ctx)
        trading.reconcile(ctx)
        old_state = copy.deepcopy(ctx.state)              # open trade, before the sale run
        trading.submit_exit(ctx, ctx.state["trades"][0], "deadline")
        trading.reconcile(ctx)
        assert not b.pos.get("AAA") and ctx.state["trades"][0]["status"] == "closed"
        clk.advance(15)
        ctx2 = make_ctx(b)
        ctx2.state, ctx2.rules = old_state, old_state["rules"]["active"]
        trading.submit_exit(ctx2, old_state["trades"][0], "deadline")
        trading.reconcile(ctx2)
        assert old_state["trades"][0]["status"] == "closed", old_state["trades"][0]["status"]
        assert sum(1 for o in b.orders.values() if o["side"] == "sell") == 1


def test_C_sale_attempts_get_their_own_numbered_ids():
    b = ScriptedBroker()
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    b.orders[next(iter(b.orders))]  # noqa: B018
    trading.submit_exit(ctx, t, "first")
    first = [c for (_, _, s, c) in b.submits if s == "sell"][-1]
    t["status"], t["entry"]["qty_held"] = "open", b.pos.get("AAA", 0) or 10   # the first sale did not fill: retry
    b.pos["AAA"] = t["entry"]["qty_held"]
    trading.submit_exit(ctx, t, "second")
    second = [c for (_, _, s, c) in b.submits if s == "sell"][-1]
    assert first != second and first.endswith("-1") and second.endswith("-2"), (first, second)


def test_C_position_with_no_matching_trade_is_alerted_once_and_sold():
    b = ScriptedBroker()
    b.pos["BBB"] = 40                                        # nobody asked for this
    ctx = make_ctx(b)
    queue_trade(ctx)
    trading.execute_entries(ctx)                              # AAA is a normal, matched position
    trading.reconcile(ctx)
    for _ in range(2):                                        # two runs: one alert, one sale
        trading.reconcile_positions(ctx, b.positions())
    assert not b.pos.get("BBB"), "orphan position was not sold"
    assert b.pos["AAA"] > 0, "a matched position was touched"
    alerts = [a for a in ctx.state["alerts"] if "BBB" in a["text"]]
    assert len(alerts) == 1, alerts


# ---------------------------------------------------------------- D: sector bans
def test_D_queued_buy_in_a_banned_sector_is_dropped():
    b = ScriptedBroker()
    ctx = make_ctx(b)
    ok = queue_trade(ctx, "AAA", "n-ok", sector="Technology")
    ban = queue_trade(ctx, "BBB", "n-ban", sector="Energy & Oil")
    ctx.rules["banned_sectors"] = ["energy"]
    trading.execute_entries(ctx)
    assert ban["status"] == "rejected" and "sector" in ban["note"].lower(), (ban["status"], ban.get("note"))
    assert not b.pos.get("BBB")
    assert ok["status"] == "entry_pending" and b.pos["AAA"] > 0       # control: other sectors still trade


def test_D_held_stock_in_a_banned_sector_is_sold():
    b = ScriptedBroker()
    ctx = make_ctx(b)
    held = queue_trade(ctx, "AAA", "n1", sector="Energy")
    other = queue_trade(ctx, "BBB", "n2", sector="Technology")
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    ctx.rules["banned_sectors"] = ["Energy"]
    trading.manage_exits(ctx, b.positions())
    trading.reconcile(ctx)
    assert held["status"] == "closed" and not b.pos.get("AAA"), held["status"]
    assert "sector" in held["exit"]["reason"].lower()
    assert other["status"] == "open" and b.pos["BBB"] > 0


class _Mail:
    addr = "bot@example.com"

    def __init__(self, msgs):
        self.msgs, self.sent = msgs, []

    def fetch_unseen(self, since_date=None):
        out, self.msgs = self.msgs, []
        return out

    def mark_seen(self, ids):
        pass

    def send(self, to, subject, text, **kw):
        self.sent.append({"to": to, "subject": subject, "text": text})


class _LLM:
    def __init__(self, out):
        self.out = out

    def json(self, purpose, system, user, max_tokens=0):
        return self.out


def _msg(body, mid="<m1>", subject="Change", frm="squad_1@pg27.mesaschool.co"):
    return {"message_id": mid, "from_addr": frm, "from_name": "Karthik", "subject": subject, "date": "", "body": body,
            "auth": "dmarc=pass", "imap_id": "1"}


def test_D_email_reply_says_what_the_sector_ban_will_do():
    from src import inbox
    b = ScriptedBroker()
    ctx = make_ctx(b)
    queue_trade(ctx, "AAA", "n1", sector="Energy")
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    queue_trade(ctx, "BBB", "n2", sector="Energy services")
    ctx.mail = _Mail([_msg("No more energy stocks please.")])
    ctx._llm = _LLM({"category": "condition_change", "changes": {"banned_sectors": ["Energy"]}, "unsupported": [],
                     "summary": "ban energy", "reply": ""})
    inbox.process_inbox(ctx)
    text = ctx.mail.sent[0]["text"]
    assert "AAA" in text and "sell" in text.lower(), text
    assert "BBB" in text and "drop" in text.lower(), text


# ---------------------------------------------------------------- E: one trade per news event
def _cand(ticker, news_id, headline, source="alpaca_benzinga"):
    return {"ticker": ticker, "news": {"id": news_id, "source_key": source, "source_name": source, "headline": headline,
                                       "summary": "x", "url": f"https://example.com/{news_id}",
                                       "published_at": state_mod.iso(), "category": "announcement"},
            "event_type": "contract", "sector": "Technology", "confidence": 0.8, "trust": 0.5, "score": 0.8,
            "rationale": "r", "key_risk": "k", "price_at_signal": 50.0, "prev_close": 50.0, "dollar_volume": 5e8}


def test_E_same_event_from_another_publisher_is_one_trade():
    ctx = make_ctx(ScriptedBroker())
    n = trading.queue_candidates(ctx, [_cand("AAA", "a1", "AAA wins $2 billion defence contract"),
                                       _cand("AAA", "b1", "AAA Wins $2 Billion Defence Contract, Shares Jump", "nasdaq_com")])
    assert n == 1 and len(ctx.state["trades"]) == 1
    assert any("same news event" in d["reason"] for d in ctx.state["decisions"])


def test_E_same_event_after_the_first_trade_was_sold_is_not_traded_again():
    b = ScriptedBroker()
    ctx = make_ctx(b)
    trading.queue_candidates(ctx, [_cand("AAA", "a1", "AAA wins $2 billion defence contract")])
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    trading.submit_exit(ctx, ctx.state["trades"][0], "deadline")
    trading.reconcile(ctx)
    assert ctx.state["trades"][0]["status"] == "closed"
    n = trading.queue_candidates(ctx, [_cand("AAA", "c1", "Why AAA stock jumped today: $2 billion defence contract", "tavily")])
    assert n == 0, "a closed trade's news event was traded a second time"


def test_E_a_genuinely_different_event_for_the_same_stock_is_still_allowed():
    ctx = make_ctx(ScriptedBroker())
    trading.queue_candidates(ctx, [_cand("AAA", "a1", "AAA wins $2 billion defence contract")])
    ctx.state["trades"][0]["status"] = "closed"
    n = trading.queue_candidates(ctx, [_cand("AAA", "d1", "AAA receives FDA approval for new inhaler")])
    assert n == 1


# ---------------------------------------------------------------- F: news on held stocks -> early exit
def _news_item(ticker, nid, headline, url=None):
    return {"id": nid, "source_key": "alpaca_benzinga", "source_name": "Alpaca", "headline": headline, "summary": "s",
            "url": url or f"https://example.com/{nid}", "published_at": state_mod.iso(), "tickers": [ticker],
            "category": "announcement"}


def _open_aaa():
    from src import signals
    b = ScriptedBroker()
    ctx = make_ctx(b)
    queue_trade(ctx, "AAA", "n1")
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    assert ctx.state["trades"][0]["status"] == "open"
    return ctx, b, signals


def test_F_bad_news_on_a_held_stock_triggers_an_early_sale():
    ctx, b, signals = _open_aaa()
    ctx.fetch_news = lambda r: [_news_item("AAA", "bad1", "AAA CEO resigns amid accounting probe")]
    ctx._llm = _LLM({"evaluations": [{"id": "bad1", "exit": True, "reason": "accounting probe and CEO exit"}]})
    trading.exit_on_news(ctx)
    trading.reconcile(ctx)
    t = ctx.state["trades"][0]
    assert t["status"] == "closed" and "adverse news" in t["exit"]["reason"], (t["status"], t.get("exit"))
    assert not b.pos.get("AAA")


def test_F_harmless_news_on_a_held_stock_changes_nothing():
    ctx, b, signals = _open_aaa()
    ctx.fetch_news = lambda r: [_news_item("AAA", "ok1", "AAA to present at industry conference")]
    ctx._llm = _LLM({"evaluations": [{"id": "ok1", "exit": False, "reason": ""}]})
    trading.exit_on_news(ctx)
    assert ctx.state["trades"][0]["status"] == "open" and b.pos["AAA"] > 0


def test_F_old_news_from_before_the_purchase_is_ignored():
    ctx, b, signals = _open_aaa()
    old = _news_item("AAA", "old1", "AAA faces lawsuit")
    old["published_at"] = state_mod.iso(state_mod.now_utc() - timedelta(hours=5))
    ctx.fetch_news = lambda r: [old]
    ctx._llm = _LLM({"evaluations": [{"id": "old1", "exit": True, "reason": "x"}]})
    trading.exit_on_news(ctx)
    assert ctx.state["trades"][0]["status"] == "open"


def test_F_news_about_a_stock_we_do_not_hold_is_ignored_without_error():
    ctx, b, signals = _open_aaa()
    ctx.fetch_news = lambda r: [_news_item("ZZZ", "z1", "ZZZ announces something")]
    ctx._llm = _LLM({"evaluations": []})
    trading.exit_on_news(ctx)
    assert ctx.state["trades"][0]["status"] == "open"


# ---------------------------------------------------------------- G: dead links, future dates, old datelines
from src import news as news_mod  # noqa: E402


class _Resp:
    def __init__(self, code):
        self.status_code = code


def _checker(code=None, exc=None):
    def f(url, **kw):
        if exc:
            raise exc
        return _Resp(code)
    return f


def _item(**kw):
    now = state_mod.now_utc()
    it = {"id": "g1", "headline": "AAA wins contract", "summary": "NEW YORK, Dec. 16, 2026 /PRNewswire/ AAA wins.",
          "url": "https://example.com/a", "published_at": state_mod.iso(now - timedelta(hours=1))}
    it.update(kw)
    return it


def test_G_control_good_item_passes():
    ok, why = news_mod.validate_item(_item(), state_mod.now_utc(), 20, _checker(200))
    assert ok, why


def test_G_dead_link_rejected():
    for code in (404, 410):
        ok, why = news_mod.validate_item(_item(), state_mod.now_utc(), 20, _checker(code))
        assert not ok and "link" in why.lower(), (code, why)


def test_G_unreachable_host_is_dead():
    import requests
    ok, why = news_mod.validate_item(_item(), state_mod.now_utc(), 20, _checker(exc=requests.ConnectionError("dns")))
    assert not ok and "link" in why.lower()


def test_G_blocked_or_throttled_is_could_not_check_not_dead():
    for code in (401, 403, 429):
        ok, why = news_mod.validate_item(_item(), state_mod.now_utc(), 20, _checker(code))
        assert ok and "could not check" in why.lower(), (code, ok, why)


def test_G_timeout_is_could_not_check_not_dead():
    import requests
    ok, why = news_mod.validate_item(_item(), state_mod.now_utc(), 20, _checker(exc=requests.Timeout("slow")))
    assert ok and "could not check" in why.lower()


def test_G_future_publish_time_rejected():
    now = state_mod.now_utc()
    ok, why = news_mod.validate_item(_item(published_at=state_mod.iso(now + timedelta(hours=6))), now, 20, _checker(200))
    assert not ok and "future" in why.lower()


def test_G_small_clock_skew_is_fine():
    now = state_mod.now_utc()
    ok, _ = news_mod.validate_item(_item(published_at=state_mod.iso(now + timedelta(minutes=2))), now, 20, _checker(200))
    assert ok


def test_G_old_dateline_rejected_even_if_publish_time_is_fresh():
    now = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
    it = _item(summary="NEW YORK, Nov. 3, 2026 /PRNewswire/ -- AAA wins contract.",
               published_at=state_mod.iso(now - timedelta(hours=1)))
    ok, why = news_mod.validate_item(it, now, 20, _checker(200))
    assert not ok and "dateline" in why.lower(), why


def test_G_rejected_items_are_not_queued_and_the_reason_is_recorded():
    from src import signals
    b = ScriptedBroker()
    ctx = make_ctx(b)
    now = state_mod.now_utc()
    bad = {"id": "bad", "source_key": "alpaca_benzinga", "source_name": "A", "headline": "AAA soars on deal",
           "summary": "s", "url": "https://example.com/dead", "published_at": state_mod.iso(now - timedelta(hours=1)),
           "tickers": ["AAA"], "category": "announcement"}
    ctx.fetch_news = lambda r: [bad]
    ctx.check_url = _checker(404)
    ctx._llm = _LLM({"evaluations": [{"id": "bad", "actionable": True, "ticker": "AAA", "direction": "long",
                                      "confidence": 0.95, "sector": "Technology", "event_type": "contract",
                                      "rationale": "r", "key_risk": "k"}]})
    out = signals.scan(ctx)
    assert out == [], out
    assert any("link" in d["reason"].lower() for d in ctx.state["decisions"]), ctx.state["decisions"]


# ---------------------------------------------------------------- H: one alert a day for each kind of trouble
def _alerts(ctx, word):
    return [a for a in ctx.state["alerts"] if word in a["text"]]


def test_H_failed_sale_alerts_once_a_day():
    with _Clock() as clk:
        b = ScriptedBroker()
        ctx = make_ctx(b)
        ctx.mail = _Mail([])
        t = queue_trade(ctx)
        trading.execute_entries(ctx)
        trading.reconcile(ctx)
        b.reject_before_accept.add("sell")
        for _ in range(4):                     # four runs, each retries the sale and fails
            trading.submit_exit(ctx, t, "deadline")
            clk.advance(15)
        assert len(_alerts(ctx, "SALE FAILED")) == 1, ctx.state["alerts"]
        assert len([m for m in ctx.mail.sent if "SALE FAILED" in m["subject"]]) == 1
        clk.advance(24 * 60)                   # next day: still failing, tell them again
        trading.submit_exit(ctx, t, "deadline")
        assert len(_alerts(ctx, "SALE FAILED")) == 2
        b.reject_before_accept.clear()         # control: when it works, the sale goes through
        trading.submit_exit(ctx, t, "deadline")
        trading.reconcile(ctx)
        assert t["status"] == "closed"


def test_H_unreadable_inbox_alerts_once_a_day():
    from src import inbox
    with _Clock() as clk:
        ctx = make_ctx(ScriptedBroker())

        class Broken(_Mail):
            def fetch_unseen(self, since_date=None):
                raise OSError("IMAP login failed")
        ctx.mail = Broken([])
        for _ in range(3):
            inbox.process_inbox(ctx)
            clk.advance(15)
        assert len(_alerts(ctx, "INBOX UNREADABLE")) == 1
        clk.advance(24 * 60)
        inbox.process_inbox(ctx)
        assert len(_alerts(ctx, "INBOX UNREADABLE")) == 2


def test_H_bad_broker_key_alerts_once_a_day_and_other_errors_do_not_claim_it():
    from src import main as main_mod
    from src.alpaca import AlpacaError
    with _Clock() as clk:
        ctx = make_ctx(ScriptedBroker())
        ctx.mail = _Mail([])
        for _ in range(3):
            main_mod.handle_tick_error(ctx, AlpacaError("GET https://paper-api.alpaca.markets/v2/clock -> 401: unauthorized"))
            clk.advance(15)
        assert len(_alerts(ctx, "BROKER KEY")) == 1
        main_mod.handle_tick_error(ctx, AlpacaError("GET .../v2/clock -> 500: server error"))
        assert len(_alerts(ctx, "BROKER KEY")) == 1          # a plain outage is not a key problem
        clk.advance(24 * 60)
        main_mod.handle_tick_error(ctx, AlpacaError("GET .../v2/account -> 403: forbidden"))
        assert len(_alerts(ctx, "BROKER KEY")) == 2


# ---------------------------------------------------------------- I: email order, stop at first failure, quoted replies
import email as _email  # noqa: E402

from src.emailer import parse_message  # noqa: E402


def _raw(body):
    return _email.message_from_bytes(
        ("From: Karthik <squad_1@pg27.mesaschool.co>\nTo: bot@example.com\nSubject: Re: x\nMessage-ID: <q@x>\n"
         "Content-Type: text/plain; charset=utf-8\n\n" + body).encode())


def test_I_quote_stripped_single_line_header_control():
    m = parse_message(_raw("Please ban energy.\n\nOn Tue, 15 Dec 2026 at 10:00, Karthik <k@x.com> wrote:\n> old text\n> more"))
    assert m["body"] == "Please ban energy."


def test_I_quote_stripped_when_header_wraps_two_lines():
    body = ("Please ban energy.\n\nOn Tue, 15 Dec 2026 at 10:00, Karthik Raman\n<squad_1@pg27.mesaschool.co> wrote:\n"
            "> Sell everything\n> and buy MSFT")
    m = parse_message(_raw(body))
    assert m["body"] == "Please ban energy.", repr(m["body"])


def test_I_ordinary_sentence_starting_with_on_is_kept():
    m = parse_message(_raw("On Monday we should review the plan.\nThen cap positions at 5%."))
    assert "cap positions at 5%" in m["body"]


def _ordered_ctx(subjects_dates, fail_on=None):
    from src import inbox
    ctx = make_ctx(ScriptedBroker())
    seen_order = []

    class L:
        def json(self, purpose, system, user, max_tokens=0):
            subj = user.split("Subject: ", 1)[1].split("\n", 1)[0]
            seen_order.append(subj)
            if subj == fail_on:
                raise RuntimeError("LLM down")
            return {"category": "other", "summary": "noise", "reply": "ok"}
    msgs = [{"message_id": f"<{s}>", "from_addr": "squad_1@pg27.mesaschool.co", "from_name": "K", "subject": s,
             "date": d, "body": "hello", "auth": "dmarc=pass", "imap_id": str(i)}
            for i, (s, d) in enumerate(subjects_dates, 1)]
    ctx.mail = _Mail(msgs)
    ctx.mail.marked = []
    ctx.mail.mark_seen = lambda ids: ctx.mail.marked.extend(ids)
    ctx._llm = L()
    inbox.process_inbox(ctx)
    return ctx, seen_order


DATES = ["Tue, 15 Dec 2026 10:00:00 +0000", "Tue, 15 Dec 2026 11:00:00 +0000", "Tue, 15 Dec 2026 12:00:00 +0000"]


def test_I_emails_are_handled_oldest_first():
    # delivered newest-first
    ctx, order = _ordered_ctx([("third", DATES[2]), ("first", DATES[0]), ("second", DATES[1])])
    assert order == ["first", "second", "third"], order


def test_I_stops_at_first_failure_and_leaves_the_rest_for_next_run():
    ctx, order = _ordered_ctx([("first", DATES[0]), ("second", DATES[1]), ("third", DATES[2])], fail_on="second")
    assert order == ["first", "second"], f"processing went past the failure: {order}"
    assert "<second>" not in ctx.state["processed_message_ids"] and "<third>" not in ctx.state["processed_message_ids"]
    assert "<first>" in ctx.state["processed_message_ids"]
    assert ctx.mail.marked == ["1"], ctx.mail.marked     # only the first is marked read


# ---------------------------------------------------------------- J: trusted address, limited values
def test_J_trusted_address_valid_control(monkeypatch):
    from src import inbox
    monkeypatch.setenv("AUTHORISED_EMAIL", " Squad_1@PG27.mesaschool.co ")
    assert inbox.trusted_address() == "squad_1@pg27.mesaschool.co"


def test_J_missing_or_invalid_trusted_address_is_refused(monkeypatch):
    import pytest
    from src import inbox
    monkeypatch.delenv("AUTHORISED_EMAIL", raising=False)
    with pytest.raises(inbox.ConfigError):
        inbox.trusted_address()
    for bad in ("", "   ", "not-an-email", "a@b", "two words@x.com", "a@@x.com", "@x.com"):
        monkeypatch.setenv("AUTHORISED_EMAIL", bad)
        with pytest.raises(inbox.ConfigError):
            inbox.trusted_address()


def test_J_main_refuses_to_start_without_a_trusted_address(monkeypatch):
    from src import main as main_mod
    from src import alpaca
    monkeypatch.delenv("AUTHORISED_EMAIL", raising=False)

    def boom(*a, **k):
        raise AssertionError("started trading without a trusted address")
    monkeypatch.setattr(alpaca, "Alpaca", boom)
    assert main_mod.main() == 2


def test_J_reply_says_when_a_requested_value_was_limited():
    from src import inbox
    ctx = make_ctx(ScriptedBroker())
    ctx.mail = _Mail([_msg("Put 35 percent in each stock.")])
    ctx._llm = _LLM({"category": "condition_change", "changes": {"max_position_pct": 35, "stop_loss_pct": 5},
                     "unsupported": [], "summary": "bigger positions", "reply": ""})
    inbox.process_inbox(ctx)
    text = ctx.mail.sent[0]["text"]
    assert "35" in text and "20" in text and "limit" in text.lower(), text
    assert ctx.rules["max_position_pct"] == 20
    assert "stop_loss_pct" in text            # the in-range request is applied and not called limited
    assert "limited" not in text.split("stop_loss_pct")[1].split("\n")[0].lower()


def test_J_limited_value_equal_to_current_still_explained():
    from src import inbox
    ctx = make_ctx(ScriptedBroker(), rules={"max_position_pct": 20})
    ctx.mail = _Mail([_msg("Put 35 percent in each stock.")])
    ctx._llm = _LLM({"category": "condition_change", "changes": {"max_position_pct": 35}, "unsupported": [],
                     "summary": "bigger", "reply": ""})
    inbox.process_inbox(ctx)
    text = ctx.mail.sent[0]["text"]
    assert "35" in text and "20" in text and "limit" in text.lower(), text


# ---------------------------------------------------------------- K: part-filled buys
def _partial_setup(fill=30):
    b = ScriptedBroker()
    b.partial["AAA"] = fill
    ctx = make_ctx(b)
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    return b, ctx, t


def test_K_part_filled_buy_is_left_alone_for_the_first_minutes():
    with _Clock() as clk:
        b, ctx, t = _partial_setup()
        clk.advance(5)
        trading.reconcile(ctx)
        assert t["status"] == "entry_pending" and not b.cancelled


def test_K_rest_of_part_filled_buy_cancelled_after_10_minutes_and_shares_managed():
    with _Clock() as clk:
        b, ctx, t = _partial_setup(30)
        clk.advance(11)
        trading.reconcile(ctx)
        assert b.cancelled, "the unfilled rest of the order was not cancelled"
        assert t["status"] == "open" and t["entry"]["qty_held"] == 30 == b.pos["AAA"], (t["status"], t["entry"])
        assert t["deadline_date"] and t["entry"].get("partial") is True
        trading.submit_exit(ctx, t, "deadline")       # the 30 shares are managed like any position: sold in full
        trading.reconcile(ctx)
        assert t["status"] == "closed" and not b.pos.get("AAA")


def test_K_cancel_that_loses_the_race_to_a_full_fill_is_handled():
    with _Clock() as clk:
        b, ctx, t = _partial_setup(30)
        clk.advance(11)

        def cancel_fails(oid):
            o = b.orders[oid]
            o["status"], o["filled_qty"] = "filled", "75"          # filled completely just before the cancel
            b.pos["AAA"], b.cash = 75, b.cash - 45 * 50
            raise RuntimeError("422 order already filled")
        b.cancel_order = cancel_fails
        trading.reconcile(ctx)
        assert t["status"] == "open" and t["entry"]["qty_held"] == 75 == b.pos["AAA"]


def test_K_control_full_fill_is_unaffected_by_the_ten_minute_rule():
    with _Clock() as clk:
        b = ScriptedBroker()
        ctx = make_ctx(b)
        t = queue_trade(ctx)
        trading.execute_entries(ctx)
        clk.advance(11)
        trading.reconcile(ctx)
        assert t["status"] == "open"      # control: a normal full fill is unaffected by the 10-minute rule


def test_C_open_trade_whose_shares_are_already_sold_is_closed_from_the_broker_record():
    with _Clock() as clk:
        b = ScriptedBroker()
        ctx = make_ctx(b)
        queue_trade(ctx)
        trading.execute_entries(ctx)
        trading.reconcile(ctx)
        old_state = copy.deepcopy(ctx.state)              # committed state still shows the trade open
        trading.submit_exit(ctx, ctx.state["trades"][0], "deadline")
        trading.reconcile(ctx)
        assert not b.pos.get("AAA")
        clk.advance(15)
        ctx2 = make_ctx(b)
        ctx2.state, ctx2.rules = old_state, old_state["rules"]["active"]
        ctx2.mail = _Mail([])
        trading.manage_exits(ctx2, b.positions())         # broker shows no AAA position
        trading.reconcile(ctx2)
        t = old_state["trades"][0]
        assert t["status"] == "closed", t["status"]
        assert sum(1 for o in b.orders.values() if o["side"] == "sell") == 1


def test_C_open_trade_with_no_position_and_no_sale_on_record_alerts_once_a_day():
    with _Clock() as clk:
        b = ScriptedBroker()
        ctx = make_ctx(b)
        ctx.mail = _Mail([])
        t = queue_trade(ctx)
        trading.execute_entries(ctx)
        trading.reconcile(ctx)
        b.pos.clear()                                      # shares vanished without any sale of ours
        for _ in range(3):
            trading.manage_exits(ctx, b.positions())
            clk.advance(15)
        assert t["status"] == "open"
        assert len([a for a in ctx.state["alerts"] if "NO POSITION" in a["text"]]) == 1


# ---------------------------------------------------------------- final: one chaotic week (see chaos_checks in simulate.py)
def _chaos(seed):
    env = dict(os.environ, SIM_SEED=str(seed), SIM_CHAOS="1", SIM_END="2026-12-18", PYTHONPATH=ROOT)
    return subprocess.run([sys.executable, os.path.join(ROOT, "tests", "simulate.py")], env=env, capture_output=True,
                          text=True, timeout=600)


def test_chaos_week_every_hard_rule_holds():
    with ThreadPoolExecutor(3) as ex:
        runs = list(ex.map(_chaos, (7, 3, 11)))
    for r in runs:
        assert "CHAOS WEEK PASSED" in r.stdout, "\n".join(l for l in r.stdout.splitlines() if "FAIL" in l) + r.stderr[-500:]


# ---------------------------------------------------------------- coverage: every source reaches the analyst
class _RecLLM:
    def __init__(self):
        self.seen = []

    def json(self, purpose, system, user, max_tokens=0):
        items = json.loads(user.split("\n", 1)[1])
        self.seen += [it["id"] for it in items]
        return {"evaluations": []}


def _scan_with(items):
    from src import signals
    ctx = make_ctx(ScriptedBroker())
    ctx.fetch_news = lambda r: items
    ctx.check_url = _checker(200)
    ctx._llm = _RecLLM()
    signals.scan(ctx)
    return ctx, ctx._llm.seen


def _it(i, src, summary="s", tk="AAA", minutes_ago=30):
    return {"id": i, "source_key": src, "source_name": src, "headline": f"{tk} item {i}", "summary": summary,
            "url": f"https://example.com/{i}", "published_at": state_mod.iso(state_mod.now_utc() - timedelta(minutes=minutes_ago)),
            "tickers": [tk], "category": "announcement"}


def test_coverage_company_news_is_not_crowded_out_by_filings():
    filings = [_it(f"sec{i}", "sec_8k", "Item 8.01: Other Events", minutes_ago=5) for i in range(150)]
    news = [_it(f"alp{i}", "alpaca_benzinga", minutes_ago=60) for i in range(10)] + \
           [_it(f"rss{i}", "benzinga_rss", minutes_ago=60) for i in range(10)]
    ctx, seen = _scan_with(filings + news)
    missing = [i["id"] for i in news if i["id"] not in seen]
    assert not missing, f"{len(missing)} company-news items never reached the analyst"
    assert any(s.startswith("sec") for s in seen)                  # control: filings still get slots


def test_coverage_routine_only_filings_skip_the_analyst():
    routine = [_it(f"r{i}", "sec_8k", "Item 5.07: Submission of Matters to a Vote of Security Holders; "
                                       "Item 9.01: Financial Statements and Exhibits") for i in range(5)]
    material = [_it("m1", "sec_8k", "Item 2.02: Results of Operations and Financial Condition; Item 9.01: Financial Statements")]
    ctx, seen = _scan_with(routine + material)
    assert "m1" in seen, "a results filing must still be judged"
    assert not [s for s in seen if s.startswith("r")], f"routine filings were sent to the analyst: {seen}"
    assert all(r["id"] in ctx.state["news_seen"] for r in routine)  # not re-screened every scan
