"""Daily pre-market email report for Karthik."""
import html
import os

from .state import iso


def _money(x):
    return f"${x:,.2f}" if x is not None else "n/a"


def build_report(ctx, account, positions):
    st, s = ctx.state, ctx.settings
    S = ctx.session_date
    prev = ctx.prev_session
    equity, cash = float(account["equity"]), float(account["cash"])
    init = s["pilot"]["initial_capital"]
    last_eq = float(account.get("last_equity") or equity)
    pos = {p["symbol"]: p for p in positions}
    trades = st["trades"]
    bought = [t for t in trades if t.get("entry", {}).get("session_date") == prev and t["entry"].get("price")]
    sold = [t for t in trades if t.get("closed_session") == prev]
    open_t = [t for t in trades if t["status"] in ("open", "exit_pending")]
    plan = sorted([t for t in trades if t["status"] == "queued" and t["session_date"] == S],
                  key=lambda t: t["score"], reverse=True)
    completed = [t for t in trades if t["status"] == "closed"]
    wins = sum(1 for t in completed if t["return_pct"] > 0)
    cost_prev = sum(c["usd"] for c in st["costs"] if c["at"][:10] >= prev)
    new_changes = [c for c in st["rules"]["changes"] if c["at"][:10] >= prev]
    new_emails = [e for e in st["emails"] if e["received_at"][:10] >= prev]
    dash = os.environ.get("DASHBOARD_URL", "")

    L = []
    L.append(f"Anchorline pilot — daily report for the US session of {S}")
    L.append("")
    L.append(f"Portfolio value: {_money(equity)}  ({(equity / init - 1) * 100:+.2f}% since start, "
             f"{((equity / last_eq - 1) * 100 if last_eq else 0.0):+.2f}% last session)")
    L.append(f"Cash: {_money(cash)} ({(cash / equity * 100 if equity else 0.0):.1f}%)  |  Completed trades: {len(completed)} "
             f"(target ≥ 20), wins {wins}/{len(completed)}")
    L.append("")
    L.append(f"1) WHAT WAS DONE IN THE LAST SESSION ({prev})")
    if not bought and not sold:
        L.append("   No trades were made in the last session.")
    for t in bought:
        L.append(f"   BOUGHT {t['ticker']} — {int(t['entry']['qty_filled'])} sh @ {_money(t['entry']['price'])} [{t['id']}]")
        L.append(f"     Why: {t['rationale']}")
        L.append(f"     News: {t['news']['headline']} ({t['news']['source_name']}) {t['news']['url']}")
    for t in trades:
        for tr in t.get("trims", []):
            if tr.get("filled_qty") and tr["submitted_at"][:10] >= prev:
                L.append(f"   TRIMMED {t['ticker']} [{t['id']}] — sold {int(tr['filled_qty'])} sh: {tr['reason']}")
    for t in sold:
        L.append(f"   SOLD {t['ticker']} [{t['id']}] — {t['exit'].get('reason', '')}; "
                 f"result {_money(t['realized_pnl'])} ({t['return_pct']:+.2f}%)")
        L.append(f"     News: {t['news']['headline']} ({t['news']['source_name']}) {t['news']['url']}")
    L.append("")
    L.append("2) EARLIER TRADES STILL OPEN")
    if not open_t:
        L.append("   None.")
    for t in open_t:
        p = pos.get(t["ticker"], {})
        pl = float(p.get("unrealized_plpc") or 0) * 100
        L.append(f"   {t['ticker']} [{t['id']}] bought {t['entry']['session_date']}, now {pl:+.2f}%, "
                 f"must be sold by close of {t.get('deadline_date')}")
    L.append("")
    L.append(f"3) PLAN FOR TODAY ({S}) — orders go in only after the 9:30 ET open (20:00 IST)")
    if not plan:
        reason = ctx.no_plan_reason or "no news item passed the quality threshold"
        L.append(f"   No new buys planned: {reason}. A trade without a good reason is worse than no trade.")
    for t in plan:
        L.append(f"   {t['ticker']} — score {t['score']:.2f} (confidence {t['confidence']:.2f} × source trust {t['trust']:.2f})")
        L.append(f"     Why: {t['rationale']}")
        L.append(f"     News: {t['news']['headline']} — {t['news']['url']}")
    L.append(f"   All planned buys still pass the risk gate at the open ({ctx.rules['max_position_pct']:g}% cap per stock, "
             "cash reserve, price check).")
    L.append("")
    scans = [x for x in st.get("scans", []) if x["at"][:10] >= prev]
    if scans:
        L.append("3b) WHAT WAS CONSIDERED AND WHAT WAS NOT SELECTED")
        L.append(f"   {len(scans)} news scans since {prev}: "
                 f"{sum(x['new_items'] for x in scans)} new items read, "
                 f"{sum(x['passed_screen'] for x in scans)} passed the price/liquidity screen, "
                 f"{sum(x['evaluated'] for x in scans)} judged by the analyst, "
                 f"{sum(x['above_threshold'] for x in scans)} above the quality threshold.")
        cats = {k: sum(x.get("new_by_category", {}).get(k, 0) for x in scans) for k in ("announcement", "regulatory", "economic")}
        macro = [m for m in st.get("macro", []) if m["at"][:10] >= prev]
        L.append(f"   By type: {cats['announcement']} company announcements, {cats['regulatory']} regulatory filings "
                 f"(SEC 8-K and insider Form 4), {len(macro)} economic news items "
                 f"({sum(1 for m in macro if m.get('high'))} high-impact; new buys pause "
                 f"{ctx.rules.get('economic_pause_minutes', 30)} min after each).")
    skipped = [d for d in st["decisions"] if d["at"][:10] >= prev][-12:]
    for d in reversed(skipped):
        L.append(f"   NOT TRADED {d.get('ticker')}: {d['reason'][:170]}")
        if d.get("url"):
            L.append(f"     News: {d.get('headline') or ''} {d['url']}")
    if scans or skipped:
        L.append("")
    L.append("4) LEARNING — source trust")
    for k, v in sorted(st["sources"].items(), key=lambda kv: -kv[1]["trust"]):
        L.append(f"   {k}: {v['trust']:.2f} (prior {v['prior']:.2f}; {v['wins']}W/{v['losses']}L)")
    if new_changes or new_emails:
        L.append("")
        L.append("5) EMAILS AND CONDITION CHANGES")
        for c in new_changes:
            what = ", ".join(f"{k} {v['old']} → {v['new']}" for k, v in c["changes"].items())
            if c.get("effective_from"):
                state = "now in force" if c.get("status") == "in force" else "not yet in force"
                L.append(f"   Received {c['at']}: {what}; takes effect from the session of {c['effective_from']} "
                         f"as the email stated ({state})")
            else:
                L.append(f"   Applied {c['at']}: {what}")
        for e in new_emails:
            ch = next((c for c in st["rules"]["changes"] if c.get("email_subject") == e["subject"]
                       and c.get("effective_from")), None)
            action = (f"Scheduled from the session of {ch['effective_from']}: " + ", ".join(ch["changes"])
                      if ch else e.get("action", ""))
            L.append(f"   Email from {e['from']} '{e['subject']}': {action}")
    L.append("")
    L.append(f"Running cost since {prev}: {_money(cost_prev)} (LLM); hosting, broker and email are free tiers.")
    L.append("Rules in force: " + ", ".join(f"{k}={ctx.rules[k]}" for k in (
        "max_position_pct", "max_hold_trading_days", "min_cash_pct", "stop_loss_pct", "take_profit_pct", "trading_paused")))
    for sc in st["rules"].get("scheduled", []):
        if not sc.get("applied_at"):
            L.append(f"Scheduled (not yet in force): " + ", ".join(f"{k}={v}" for k, v in sc["changes"].items())
                     + f" from the session of {sc['effective_from']}")
    missed = [x for x in st["meta"].get("missed_ticks", []) if x["session"] >= prev]
    if missed:
        L.append(f"Scheduler note: {len(missed)} late/skipped run(s) since {prev} (longest gap "
                 f"{max(x['gap_minutes'] for x in missed)} min); exits and caps were re-checked on the next run.")
    if dash:
        L.append(f"Dashboard: {dash}")
    extras = ["email rule-change agent (authenticated)", "learning loop on source trust",
              "news from Alpaca News, SEC 8-K filings, SEC Form 4 insider buys, PR Newswire, Benzinga and "
              "Nasdaq feeds, and Federal Reserve releases"]
    if os.environ.get("TAVILY_API_KEY"):
        extras.append("Tavily web-news search")
    if getattr(ctx, "tg", None):
        extras.append(f"Telegram alerts to the pilot operator with a "
                      f"{ctx.settings.get('telegram', {}).get('veto_minutes', 10)}-minute human veto window "
                      f"(trades still run automatically if nobody replies)")
    L.append("Active features: " + "; ".join(extras) + ".")
    L.append("Paper trading only — no real money. Pre-market and after-hours trading are not part of this pilot.")
    text = "\n".join(L)
    body = "<pre style='font-family:Menlo,Consolas,monospace;font-size:13px;white-space:pre-wrap'>" + \
           html.escape(text) + "</pre>"
    subject = (f"Anchorline pilot {S}: {len(bought)} bought, {len(sold)} sold, {len(plan)} planned — "
               f"value {_money(equity)}")
    return subject, text, body


def send_daily_report(ctx, account, positions):
    S = ctx.session_date
    if S in ctx.state["reports"]:
        return False
    subject, text, body = build_report(ctx, account, positions)
    to = os.environ.get("REPORT_TO", "squad_1@pg27.mesaschool.co")
    ctx.mail.send(to, subject, text, body)
    ctx.state["reports"][S] = {"sent_at": iso(), "subject": subject, "to": to, "text": text}
    print(f"[report] sent: {subject}")
    ctx.notify("Daily report emailed: " + subject)
    return True
