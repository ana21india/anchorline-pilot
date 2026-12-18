"""One 'tick' of the autonomous system. Run every ~15 minutes by GitHub Actions.
Every tick is idempotent: it checks the market clock and saved state and does what is due."""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from . import dashboard, inbox, report, signals, trading
from .alpaca import snapshot_price
from .state import iso, load_settings, load_state, log_error, now_utc, save_state


class Context:
    def __init__(self, settings, state, broker, llm=None, mail=None, fetch_news=None, tg=None):
        self.settings, self.state, self.broker = settings, state, broker
        self.tg = tg
        self.rules = state["rules"]["active"]
        self._llm, self.mail = llm, mail
        self.fetch_news = fetch_news or signals.default_fetch(self)
        self.no_plan_reason = None
        self.imap_since = datetime.strptime(settings["pilot"]["start_date"], "%Y-%m-%d").strftime("%d-%b-%Y")

    @property
    def llm(self):
        if self._llm is None:
            from .llm import LLM
            self._llm = LLM(self.settings, self.state)
        return self._llm

    def log(self, where, err):
        log_error(self.state, where, err)

    def notify(self, text):
        """Telegram alert. Never allowed to break a run."""
        self.state.setdefault("alerts", []).append({"at": iso(), "text": text[:1500]})
        if not self.tg:
            return
        try:
            self.tg.send(text)
        except Exception as e:  # noqa: BLE001
            log_error(self.state, "telegram:send", e)

    def notify_daily(self, kind, text):
        """A trouble alert (alert list, Telegram, and an email to the report address) at most once a day per kind."""
        day = iso()[:10]
        sent = self.state["meta"].setdefault("daily_alerts", {})
        key = f"{kind}:{day}"
        if key in sent:
            return False
        sent[key] = iso()
        for k in [k for k in sent if not k.endswith(day)]:      # keep only today's keys
            del sent[k]
        self.notify(text)
        if self.mail:
            try:
                self.mail.send(os.environ.get("REPORT_TO") or os.environ.get("AUTHORISED_EMAIL", "squad_1@pg27.mesaschool.co"),
                               "[Anchorline ALERT] " + text.split(":")[0][:80], text + "\n\n— Anchorline Pilot System (automated)")
            except Exception as e:  # noqa: BLE001
                log_error(self.state, "alert:email", e)
        return True

    def decision(self, item, reason):
        self.state["decisions"].append({"at": iso(), "ticker": item.get("ticker"), "reason": reason,
                                        "score": item.get("score"), "confidence": item.get("confidence"),
                                        "headline": item.get("news", {}).get("headline"),
                                        "url": item.get("news", {}).get("url"),
                                        "source": item.get("news", {}).get("source_key"),
                                        "category": item.get("news", {}).get("category")})


def handle_tick_error(ctx, e):
    """A run failed. Record it; a rejected broker key gets its own once-a-day alert."""
    log_error(ctx.state, "tick", e)
    msg = str(e)
    if "-> 401" in msg or "-> 403" in msg:
        ctx.notify_daily("broker-key", "BROKER KEY PROBLEM: Alpaca refused the API key (401/403). No trading or "
                                       "monitoring is possible until the keys in GitHub secrets are fixed.")


def _parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def setup_clock(ctx):
    c = ctx.broker.clock()
    now = _parse(c["timestamp"])
    ctx.now = now
    ctx.is_open = bool(c["is_open"])
    nxt_open, nxt_close = _parse(c["next_open"]), _parse(c["next_close"])
    ctx.minutes_to_close = (nxt_close - now).total_seconds() / 60 if ctx.is_open else 0
    ctx.minutes_to_open = 0 if ctx.is_open else (nxt_open - now).total_seconds() / 60
    p = ctx.settings["pilot"]
    start = (datetime.strptime(p["start_date"], "%Y-%m-%d") - timedelta(days=20)).strftime("%Y-%m-%d")
    end = (datetime.strptime(p["end_date"], "%Y-%m-%d") + timedelta(days=25)).strftime("%Y-%m-%d")
    ctx.trading_days = [d["date"] for d in ctx.broker.calendar(start, end)]
    ctx.et = nxt_close.tzinfo  # Alpaca returns times with the US/Eastern offset
    ctx.session_date = (now if ctx.is_open else nxt_open).astimezone(ctx.et).date().isoformat()
    earlier = [d for d in ctx.trading_days if d < ctx.session_date]
    ctx.prev_session = earlier[-1] if earlier else ctx.session_date


def in_window(ctx):
    p = ctx.settings["pilot"]
    return p["start_date"] <= ctx.session_date <= p["end_date"]


def scan_due(ctx):
    last = ctx.state["meta"].get("last_scan_at")
    if not last:
        return True
    mins = (now_utc() - _parse(last)).total_seconds() / 60
    return mins >= ctx.settings["schedule"]["scan_interval_minutes"]


def run_scan(ctx):
    ctx.state["meta"]["last_scan_at"] = iso()
    try:
        return signals.scan(ctx)
    except Exception as e:  # noqa: BLE001
        ctx.log("scan", e)
        ctx.state["meta"]["last_scan_at"] = None   # failed scan: try again on the next tick
        return []


def tick(ctx):
    st = ctx.state
    setup_clock(ctx)
    r = ctx.rules
    print(f"[tick] {iso()} open={ctx.is_open} session={ctx.session_date} "
          f"to_open={ctx.minutes_to_open:.0f}m to_close={ctx.minutes_to_close:.0f}m")
    trading.expire_stale_queue(ctx)
    last = st["meta"].get("last_tick_at")
    if last and ctx.is_open:
        gap = (ctx.now - _parse(last)).total_seconds() / 60
        if gap > 40:   # GitHub cron can run late or skip runs; record it, catch-up logic below still applies
            st["meta"].setdefault("missed_ticks", []).append(
                {"at": iso(), "gap_minutes": round(gap), "session": ctx.session_date})

    inbox.repair_misapplied(ctx)
    inbox.apply_scheduled(ctx)
    if ctx.mail:
        inbox.process_inbox(ctx)
    if ctx.tg:
        trading.process_telegram(ctx)
    trading.reconcile(ctx)
    account = ctx.broker.account()
    positions = ctx.broker.positions()
    has_open = any(t["status"] in ("open", "exit_pending", "entry_pending") for t in st["trades"])
    can_enter = in_window(ctx) and not r.get("trading_paused")
    # keep reporting while positions are open, plus one final report after the last exits
    report_needed = in_window(ctx) or has_open or any(
        t.get("closed_session") == ctx.prev_session for t in st["trades"])

    if ctx.is_open:
        trading.manage_exits(ctx, positions)
        trading.enforce_caps(ctx, account, positions)
        cp = r.get("close_positions") or []
        if cp:
            left = [x for x in cp if any(t["ticker"] == x and t["status"] in ("queued", "entry_pending", "open", "exit_pending")
                                         for t in st["trades"])]
            if left != cp:
                r["close_positions"] = left
                st["rules"]["overrides"]["close_positions"] = left
        if r.get("close_all_positions") and not any(t["status"] in ("open", "entry_pending") for t in st["trades"]):
            r["close_all_positions"] = False
            st["rules"]["overrides"]["close_all_positions"] = False
        if r.get("close_all_positions"):
            can_enter = False
        if ctx.mail and ctx.session_date not in st["reports"] and report_needed:
            ctx.no_plan_reason = "report delayed; plan executed at the open"
            _safe_report(ctx, account, positions)
        extra = []
        if can_enter and ctx.minutes_to_close > r["no_entries_last_minutes"] and scan_due(ctx):
            extra = run_scan(ctx)
        trading.exit_on_news(ctx)
        hold = signals.econ_hold(ctx) if can_enter else None
        if hold:
            key = "econ_hold_" + hold["id"]
            if not st["meta"].get(key):
                st["meta"][key] = iso()
                ctx.notify(f"NEW BUYS PAUSED {r.get('economic_pause_minutes', 30)} min: economic release \"{hold['headline'][:110]}\". Exits continue as normal.")
            can_enter = False
        if can_enter:
            placed = trading.execute_entries(ctx, extra)
            if placed:
                time.sleep(float(os.environ.get("FILL_WAIT_SECONDS", "6")))
        trading.reconcile(ctx)
        trading.reconcile_positions(ctx, ctx.broker.positions())
    else:
        due = ctx.minutes_to_open <= ctx.settings["schedule"]["report_minutes_before_open"]
        if due and ctx.session_date not in st["reports"] and report_needed:
            if can_enter:
                cands = run_scan(ctx)
                n = trading.queue_candidates(ctx, cands)
                if not n:
                    ctx.no_plan_reason = "no news item in the last scan passed the quality threshold"
            elif r.get("trading_paused"):
                ctx.no_plan_reason = "trading is paused under the current pilot conditions"
            else:
                ctx.no_plan_reason = "the pilot window for new entries has ended; only exits remain"
            if ctx.mail:
                _safe_report(ctx, account, positions)

    if ctx.mail:
        _maybe_digest(ctx)
    account = ctx.broker.account()
    positions = ctx.broker.positions()
    spy = None
    try:   # S&P 500 proxy for the dashboard's benchmark line; must never break a run
        spy = snapshot_price(ctx.broker.snapshots(["SPY"]).get("SPY"))
    except Exception as e:  # noqa: BLE001
        ctx.log("benchmark", e)
    st["snapshots"].append({"at": iso(), "equity": float(account["equity"]), "cash": float(account["cash"]),
                            "positions": len(positions), "open": ctx.is_open, "spy": spy})
    st["meta"]["last_tick_at"] = iso()
    dashboard.export(ctx, account, positions)


def _maybe_digest(ctx):
    """After each session closes: email the squad everything that was alerted (trades, vetoes, rule changes)."""
    st = ctx.state
    local = ctx.now.astimezone(ctx.et)
    day = local.date().isoformat()
    if ctx.is_open or local.hour < 16 or day not in ctx.trading_days:
        return
    if day in st["meta"].setdefault("digests", {}) or not (ctx.settings["pilot"]["start_date"] <= day):
        return
    since = st["meta"].get("digest_upto", "")
    new = [a for a in st["alerts"] if a["at"] > since]
    key_alerts = [a for a in new if not a["text"].startswith("NEWS SCAN")]
    scans = len(new) - len(key_alerts)
    if not key_alerts:
        st["meta"]["digests"][day] = {"sent_at": iso(), "alerts": 0}
        return
    body = [f"Anchorline pilot - alerts digest for the US session of {day}",
            f"{len(key_alerts)} alerts and {scans} news-scan updates were raised (also sent live to the operator on Telegram).", ""]
    body += [f"[{a['at'][11:16]} UTC] {a['text']}\n" for a in key_alerts[-60:]]
    body.append("Full detail: dashboard, Investment Head view. Paper trading only.")
    try:
        ctx.mail.send(os.environ.get("REPORT_TO", "squad_1@pg27.mesaschool.co"),
                      f"Anchorline alerts digest {day}: {len(key_alerts)} alerts", "\n".join(body))
        st["meta"]["digests"][day] = {"sent_at": iso(), "alerts": len(key_alerts)}
        st["meta"]["digest_upto"] = iso()
    except Exception as e:  # noqa: BLE001
        ctx.log("digest", e)


def _safe_report(ctx, account, positions):
    try:
        report.send_daily_report(ctx, account, positions)
    except Exception as e:  # noqa: BLE001
        ctx.log("report", e)


def main():
    from . import inbox as _inbox
    try:
        _inbox.trusted_address()
    except _inbox.ConfigError as e:
        print(f"[fatal] {e}")
        return 2
    from . import alpaca as _alpaca
    Alpaca = _alpaca.Alpaca
    settings = load_settings()
    st = load_state(settings)
    broker = Alpaca()
    mail = None
    try:
        from .emailer import Mailbox
        mail = Mailbox()
    except Exception as e:  # noqa: BLE001
        log_error(st, "email:init", e)
    tg = None
    try:
        from .telegram import Telegram
        tg = Telegram()
    except Exception as e:  # noqa: BLE001  (not configured = no alerts, system still runs)
        if os.environ.get("TELEGRAM_BOT_TOKEN"):
            log_error(st, "telegram:init", e)
    ctx = Context(settings, st, broker, mail=mail, tg=tg)
    try:
        tick(ctx)
    except Exception as e:  # noqa: BLE001
        handle_tick_error(ctx, e)
        save_state(st)
        raise
    save_state(st)


if __name__ == "__main__":
    sys.exit(main())
