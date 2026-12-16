"""Export the data file the static dashboard (docs/index.html) reads."""
import os
from collections import defaultdict
from datetime import datetime, timedelta

from .state import ROOT, iso, load_families, save_json

OUT = os.environ.get("DASHBOARD_DATA", os.path.join(ROOT, "docs", "data", "dashboard.json"))


def _et_date(ts):
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return "unknown"
    return (dt - timedelta(hours=5)).strftime("%Y-%m-%d")


def stage_of(reason):
    r = reason or ""
    for prefix, label in (("screened out", "Screened out (price / liquidity)"),
                          ("not selected by analyst", "Analyst: no clear catalyst"),
                          ("skipped: score", "Below quality threshold"),
                          ("rejected by risk gate", "Blocked by risk gate"),
                          ("vetoed", "Vetoed on Telegram"),
                          ("rejected: sector", "Banned by current rules")):
        if r.startswith(prefix):
            return label
    return "Other"


def decision_counts(decisions):
    out = {}
    for d in decisions:
        k = stage_of(d["reason"])
        out[k] = out.get(k, 0) + 1
    return out


def _pct(part, whole):
    """part as a % of whole; 0 when whole is 0 (an empty account must not crash the export)."""
    return part / whole * 100 if whole else 0.0


def _mask(e):
    """Public dashboard: hide the local part of addresses other than the authorised one."""
    e = dict(e)
    auth = os.environ.get("AUTHORISED_EMAIL", "squad_1@pg27.mesaschool.co").lower()
    if e.get("from") and e["from"] != auth and "@" in e["from"]:
        e["from"] = "***@" + e["from"].split("@")[1]
    return e


def export(ctx, account, positions):
    st, s = ctx.state, ctx.settings
    init = s["pilot"]["initial_capital"]
    equity = float(account["equity"])
    cash = float(account["cash"])
    pos = {p["symbol"]: p for p in positions}

    trades = []
    for t in st["trades"]:
        if t["status"] in ("expired",):
            continue
        p = pos.get(t["ticker"]) if t["status"] in ("open", "exit_pending") else None
        trades.append({
            "id": t["id"], "ticker": t["ticker"], "status": t["status"],
            "signal_at": t["created_at"], "entry_session": t.get("entry", {}).get("session_date"),
            "qty": t.get("entry", {}).get("qty_filled"), "entry_price": t.get("entry", {}).get("price"),
            "exit_price": t.get("exit", {}).get("price"), "exit_reason": t.get("exit", {}).get("reason"),
            "closed_at": t.get("closed_at"), "deadline": t.get("deadline_date"),
            "pnl": t.get("realized_pnl") if t["status"] == "closed" else (float(p["unrealized_pl"]) if p else None),
            "return_pct": t.get("return_pct") if t["status"] == "closed" else
            (round(float(p["unrealized_plpc"]) * 100, 2) if p else None),
            "confidence": t["confidence"], "trust": t["trust"], "score": t["score"],
            "event_type": t.get("event_type"), "sector": t.get("sector"), "rationale": t["rationale"], "key_risk": t.get("key_risk"),
            "news": t["news"], "risk_checks": t.get("risk_checks", []), "note": t.get("note"),
            "learning": t.get("learning"), "trims": t.get("trims", []),
            "order_ids": [x for x in [t.get("entry", {}).get("order_id"), t.get("exit", {}).get("order_id")]
                          + [tr.get("order_id") for tr in t.get("trims", [])] if x],
        })
    closed = [t for t in st["trades"] if t["status"] == "closed"]
    wins = [t for t in closed if t["return_pct"] > 0]

    cost_by_day = defaultdict(lambda: {"llm_usd": 0.0, "calls": 0, "tokens_in": 0, "tokens_out": 0})
    for c in st["costs"]:
        d = cost_by_day[_et_date(c["at"])]
        d["llm_usd"] += c["usd"]
        d["calls"] += 1
        d["tokens_in"] += c["tokens_in"]
        d["tokens_out"] += c["tokens_out"]
    for day in ctx.trading_days:            # a row for every session so far, even with no AI use
        if s["pilot"]["start_date"] <= day <= min(ctx.session_date, s["pilot"]["end_date"]):
            cost_by_day[day]
    by_purpose = {}
    for c in st["costs"]:
        b = by_purpose.setdefault(c.get("purpose", "other"), {"calls": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0})
        b["calls"] += 1
        b["tokens_in"] += c["tokens_in"]
        b["tokens_out"] += c["tokens_out"]
        b["usd"] = round(b["usd"] + c["usd"], 6)
    costs = [{"date": k, **{kk: (round(vv, 4) if isinstance(vv, float) else vv) for kk, vv in v.items()},
              "infra_usd": 0.0, "hosting_usd": 0.0, "data_usd": 0.0, "email_usd": 0.0, "total_usd": round(v["llm_usd"], 4)} for k, v in sorted(cost_by_day.items())]

    families = load_families()["families"]
    cents = round(equity * 100)
    raw = [f["contribution"] / init * cents for f in families]
    parts = [int(x) for x in raw]
    for k in sorted(range(len(raw)), key=lambda k: raw[k] - parts[k], reverse=True)[: cents - sum(parts)]:
        parts[k] += 1          # hand out the leftover cents, so the parts always add up to the total
    fams = [{**f, "share_pct": round(f["contribution"] / init * 100, 3), "value": c / 100,
             "pnl": round(c / 100 - f["contribution"], 2)} for f, c in zip(families, parts)]

    curve = [{"t": x["at"], "equity": x["equity"], "spy": x.get("spy")} for x in st["snapshots"]]
    data = {
        "generated_at": iso(),
        "pilot": s["pilot"],
        "summary": {"equity": equity, "cash": cash, "cash_pct": round(_pct(cash, equity), 2),
                    "invested": round(equity - cash, 2), "return_pct": round((equity / init - 1) * 100, 3),
                    "pnl": round(equity - init, 2),
                    "day_change_pct": round(_pct(equity - float(account.get("last_equity") or 0), float(account.get("last_equity") or 0)), 3),
                    "completed_trades": len(closed), "open_positions": sum(1 for t in st["trades"] if t["status"] in ("open", "exit_pending")),
                    "win_rate": round(len(wins) / len(closed) * 100, 1) if closed else None,
                    "realized_pnl": round(sum(t["realized_pnl"] for t in closed), 2),
                    "target_trades": 20, "market_open": ctx.is_open, "session_date": ctx.session_date,
                    "total_cost_usd": round(sum(c["usd"] for c in st["costs"]), 4)},
        "positions": [{"symbol": p["symbol"], "qty": float(p["qty"]), "avg_entry": float(p["avg_entry_price"]),
                       "price": float(p["current_price"]), "value": float(p["market_value"]),
                       "weight_pct": round(_pct(float(p["market_value"]), equity), 2),
                       "pnl_pct": round(float(p["unrealized_plpc"]) * 100, 2)} for p in positions],
        "trades": list(reversed(trades)),
        "decisions": [{**d, "stage": stage_of(d["reason"])} for d in reversed(st["decisions"][-600:])],
        "decision_counts": decision_counts(st["decisions"]),
        "scan_totals": {"scans": len(st.get("scans", [])),
                        "items_read": sum(x["new_items"] for x in st.get("scans", [])),
                        "judged": sum(x["evaluated"] for x in st.get("scans", [])),
                        "above_threshold": sum(x["above_threshold"] for x in st.get("scans", [])),
                        "traded": sum(1 for t in st["trades"] if t.get("entry", {}).get("order_id")),
                        "by_category": {k: sum(x.get("new_by_category", {}).get(k, 0) for x in st.get("scans", []))
                                        for k in ("announcement", "regulatory", "economic")},
                        "by_source": {k: sum(x.get("new_by_source", {}).get(k, 0) for x in st.get("scans", []))
                                      for k in sorted({k for x in st.get("scans", []) for k in x.get("new_by_source", {})})}},
        "macro": list(reversed(st.get("macro", [])[-30:])),
        "economic_pause_minutes": ctx.rules.get("economic_pause_minutes", 30),
        "stakeholders": [
            {"id": "karthik", "name": "Karthik (Investment Head)", "email": "karthik@anchorline-demo.example"},
            {"id": "anand", "name": "Mr Anand (Owner)", "email": "anand@anchorline-demo.example"},
            {"id": "committee", "name": "Investment Committee", "email": "committee@anchorline-demo.example"}],
        "alerts": list(reversed(st.get("alerts", [])[-80:])),
        "sources": {k: {kk: v[kk] for kk in ("trust", "prior", "wins", "losses", "trades")} |
                    {"history": v["history"][-30:]} for k, v in st["sources"].items()},
        "rules": {"active": ctx.rules, "changes": st["rules"]["changes"]},
        "emails": [_mask(e) for e in reversed(st["emails"][-50:])],
        "reports": [{"session": k, "sent_at": v["sent_at"], "subject": v["subject"], "text": v.get("text", "")}
                    for k, v in sorted(st["reports"].items(), reverse=True)],
        "costs": costs,
        "cost_by_purpose": by_purpose,
        "llm_model": (st["costs"][-1]["model"] if st["costs"] else None),
        "families": fams,
        "equity_curve": curve,
        "errors": st["meta"]["errors"][-10:],
    }
    save_json(OUT, data)
