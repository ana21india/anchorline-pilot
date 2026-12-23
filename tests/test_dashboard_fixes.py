"""Tests for the six dashboard / report / learning fixes. Fakes only (see tests/test_fixes.py)."""
import json
import random

import pytest

from tests.test_fixes import ScriptedBroker, make_ctx, queue_trade, _Clock, timedelta  # noqa: F401
from src import dashboard, report, trading
from src import state as state_mod


@pytest.fixture
def out_file(tmp_path, monkeypatch):
    p = tmp_path / "dashboard.json"
    monkeypatch.setattr(dashboard, "OUT", str(p))      # never write docs/data/
    return p


def _sold_trade():
    b = ScriptedBroker()
    ctx = make_ctx(b, session="2026-12-16")
    t = queue_trade(ctx)
    trading.execute_entries(ctx)
    trading.reconcile(ctx)
    trading.submit_exit(ctx, t, "stop-loss hit (-5.0%)")
    trading.reconcile(ctx)
    assert t["status"] == "closed"
    return ctx, b, t


def test_sold_line_has_news_link():
    ctx, b, t = _sold_trade()
    ctx.session_date, ctx.prev_session = "2026-12-17", "2026-12-16"      # the next morning's report
    _, text, _ = report.build_report(ctx, b.account(), b.positions())
    lines = text.splitlines()
    i = next(k for k, l in enumerate(lines) if l.strip().startswith(f"SOLD {t['ticker']}"))
    assert t["news"]["url"] in lines[i + 1] and lines[i + 1].strip().startswith("News:"), lines[i:i + 2]


def test_family_values_add_up(out_file):
    rnd = random.Random(1)
    ctx = make_ctx(ScriptedBroker())
    for _ in range(300):
        eq = round(rnd.uniform(95000, 105000), 2)
        acct = {"equity": str(eq), "cash": str(eq), "last_equity": str(eq)}
        dashboard.export(ctx, acct, [])
        fams = json.loads(out_file.read_text())["families"]
        assert len(fams) == 14
        total = sum(round(f["value"] * 100) for f in fams)
        assert total == round(eq * 100), f"equity {eq}: families add up to {total / 100}"


def test_cost_row_for_every_session(out_file):
    ctx = make_ctx(ScriptedBroker(), session="2026-12-16")
    assert not ctx.state["costs"]
    b = ScriptedBroker()
    dashboard.export(ctx, b.account(), [])
    costs = json.loads(out_file.read_text())["costs"]
    days = [c["date"] for c in costs]
    assert days == ["2026-12-14", "2026-12-15", "2026-12-16"], days
    for c in costs:
        for k in ("hosting_usd", "data_usd", "email_usd"):
            assert k in c, (k, c)


def _learn(return_pct, reason):
    ctx = make_ctx(ScriptedBroker())
    t = {"id": "T9", "ticker": "AAA", "news": {"source_key": "alpaca_benzinga"}, "return_pct": return_pct,
         "exit": {"reason": reason}}
    before = dict(ctx.state["sources"]["alpaca_benzinga"])
    trading.learn(ctx, t)
    after = ctx.state["sources"]["alpaca_benzinga"]
    keys = ("trust", "wins", "losses", "trades")
    return {k: before[k] for k in keys}, {k: after[k] for k in keys}


def test_forced_sale_not_scored():
    before, after = _learn(-3.0, "pilot conditions changed: sector now banned (ENERGY)")
    assert before == after, (before, after)


def test_zero_return_not_scored():
    before, after = _learn(0.0, "holding limit: 3 trading days reached")
    assert before == after, (before, after)


def test_normal_loss_still_scored():
    before, after = _learn(-5.0, "stop-loss hit (-5.0%)")
    assert after["trust"] < before["trust"] and after["losses"] == before["losses"] + 1


@pytest.mark.parametrize("eq,last", [("0", "0"), ("0", "100000"), ("100000", "0")])
def test_zero_equity_does_not_crash(out_file, eq, last):
    b = ScriptedBroker()
    ctx = make_ctx(b, session="2026-12-17")
    acct = {"equity": eq, "cash": eq, "last_equity": last}
    pos = [{"symbol": "AAA", "qty": "0", "avg_entry_price": "50", "current_price": "50", "market_value": "0",
            "unrealized_pl": "0", "unrealized_plpc": "0"}]
    dashboard.export(ctx, acct, pos)
    d = json.loads(out_file.read_text())
    assert d["summary"]["cash_pct"] == 0 or float(eq) > 0
    assert d["positions"][0]["weight_pct"] == 0 or float(eq) > 0
    report.build_report(ctx, acct, pos)


# ---- emailed changes with a later start date
def _karthik_5pct(ctx, eff="2026-12-21"):
    from tests.test_fixes import _Mail, _LLM, _msg
    from src import inbox
    ctx.mail = _Mail([_msg("From the US trading session of Monday 21 December 2026, no single stock may be more than "
                           "5% of the portfolio (it was 10%).", subject="Change to pilot conditions: 5% limit per stock")])
    ctx._llm = _LLM({"category": "condition_change", "changes": {"max_position_pct": 5}, "unsupported": [],
                     "effective_date": eff, "summary": "5% from 21 Dec", "reply": ""})
    inbox.process_inbox(ctx)
    return inbox


def test_future_change_is_scheduled_not_applied():
    ctx = make_ctx(ScriptedBroker(), session="2026-12-18")
    inbox = _karthik_5pct(ctx)
    assert ctx.rules["max_position_pct"] == 10 and "max_position_pct" not in ctx.state["rules"]["overrides"]
    text = ctx.mail.sent[0]["text"]
    assert "Monday 21 December 2026" in text and "from the next run" not in text, text
    ctx.session_date = "2026-12-21"
    inbox.apply_scheduled(ctx)
    assert ctx.rules["max_position_pct"] == 5


def test_change_with_no_start_date_still_applies_now():
    ctx = make_ctx(ScriptedBroker(), session="2026-12-18")
    _karthik_5pct(ctx, eff=None)
    assert ctx.rules["max_position_pct"] == 5


def test_past_or_today_start_date_applies_now():
    ctx = make_ctx(ScriptedBroker(), session="2026-12-18")
    _karthik_5pct(ctx, eff="2026-12-18")
    assert ctx.rules["max_position_pct"] == 5


def test_repair_moves_the_misapplied_change_back():
    from src import inbox
    from tests.test_fixes import _Mail
    ctx = make_ctx(ScriptedBroker(), session="2026-12-18")
    ctx.state["rules"]["changes"].append({"at": "2026-12-18T12:20:54Z", "email_subject": "Change to pilot conditions: 5% limit per stock",
                                          "changes": {"max_position_pct": {"old": 10.0, "new": 5.0}}, "refused": []})
    ctx.state["rules"]["overrides"]["max_position_pct"] = 5.0
    ctx.rules["max_position_pct"] = 5.0
    ctx.mail = _Mail([])
    inbox.repair_misapplied(ctx)
    inbox.repair_misapplied(ctx)            # second run: nothing more happens
    inbox.apply_scheduled(ctx)
    assert ctx.rules["max_position_pct"] == 10 and len(ctx.state["rules"]["scheduled"]) == 1
    assert len(ctx.mail.sent) == 1 and "Correction" in ctx.mail.sent[0]["text"]
    ctx.session_date = "2026-12-21"
    inbox.apply_scheduled(ctx)
    assert ctx.rules["max_position_pct"] == 5


def test_report_shows_scheduled_change_and_current_cap():
    from src import inbox
    from tests.test_fixes import _Mail
    b = ScriptedBroker()
    ctx = make_ctx(b, session="2026-12-18")
    ctx.state["rules"]["changes"].append({"at": "2026-12-18T12:20:54Z", "email_subject": "Change to pilot conditions: 5% limit per stock",
                                          "changes": {"max_position_pct": {"old": 10.0, "new": 5.0}}, "refused": []})
    ctx.state["emails"].append({"received_at": "2026-12-18T12:20:54Z", "from": "squad_1@pg27.mesaschool.co",
                                "subject": "Change to pilot conditions: 5% limit per stock", "action": "Applied: max_position_pct"})
    ctx.state["rules"]["overrides"]["max_position_pct"] = 5.0
    ctx.rules["max_position_pct"] = 5.0
    ctx.mail = _Mail([])
    inbox.repair_misapplied(ctx)
    ctx.session_date, ctx.prev_session = "2026-12-21", "2026-12-18"
    inbox.apply_scheduled(ctx)
    queue_trade(ctx)
    _, text, _ = report.build_report(ctx, b.account(), b.positions())
    assert "takes effect from the session of 2026-12-21" in text and "now in force" in text, text
    assert "Scheduled from the session of 2026-12-21" in text and "Applied: max_position_pct" not in text
    assert "5% cap per stock" in text and "10% cap" not in text
