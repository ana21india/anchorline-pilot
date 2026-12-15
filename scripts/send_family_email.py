"""Send a family / stakeholder report by email. Started from the dashboard's "Email this stakeholder" pop-up
(via the Send family email workflow). ALL mail goes to REPORT_TO (the squad address); the chosen stakeholder is
shown as "requested for" - the demo stakeholder addresses are simulated and are never mailed.

  python -m scripts.send_family_email --family 4 --stakeholder family --kind holdings --note "text"
"""
import argparse
import csv
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.emailer import Mailbox  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "data", "dashboard.json")
KINDS = ("holdings", "performance", "full")


def money(x):
    return f"${x:,.2f}"


def build(d, fam, who, kind, note):
    init = d["pilot"]["initial_capital"]
    share = fam["contribution"] / init
    S = d["summary"]
    lines = [f"Anchorline Capital - {fam['name']} {kind} report", "",
             f"Requested for: {who['name']} <{who['email']}> (demo address; delivered to the squad address)",
             f"Family contact: {fam['contact_name']} <{fam['contact_email']}> (demo)", ""]
    if note:
        lines += [f"Note from the requester: {note}", ""]
    lines += [f"Contribution at start: {money(fam['contribution'])}  ({share * 100:.2f}% of the pool)",
              f"Value today: {money(share * S['equity'])}   Gain/loss: {money(share * (S['equity'] - init))} "
              f"({S['return_pct']:+.2f}%)",
              f"Pool: {money(S['equity'])}, cash {S['cash_pct']}%, completed trades {S['completed_trades']}/20, "
              f"win rate {S['win_rate'] if S['win_rate'] is not None else 'n/a'}%", ""]
    rows = [["type", "symbol", "family_shares", "family_value_usd", "pool_pnl_pct"]]
    if kind in ("holdings", "full"):
        lines.append("HOLDINGS (this family's pro-rata portion of each position)")
        for p in d["positions"]:
            lines.append(f"  {p['symbol']}: {p['qty'] * share:.2f} sh, {money(p['value'] * share)}, {p['pnl_pct']:+.2f}%")
            rows.append(["stock", p["symbol"], round(p["qty"] * share, 4), round(p["value"] * share, 2), p["pnl_pct"]])
        lines.append(f"  Cash: {money(S['cash'] * share)}")
        rows.append(["cash", "USD", "", round(S["cash"] * share, 2), ""])
        lines.append("")
    if kind in ("performance", "full"):
        lines.append("RECENT TRADES (pool-level, with this family's portion of the result)")
        for t in d["trades"][:12]:
            pnl = t.get("pnl")
            lines.append(f"  {t['id']} {t['ticker']} [{t['status']}] {('portion ' + money(pnl * share)) if pnl is not None else ''}"
                         f" - {t['news']['headline'][:80]} {t['news']['url']}")
        lines.append("")
    if kind == "full" and d.get("reports"):
        lines += ["LATEST DAILY REPORT", d["reports"][0]["text"][:3000], ""]
    lines.append("Paper trading only - pretend money. Learning exercise, not investment advice.")
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return "\n".join(lines), buf.getvalue().encode("utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--family", type=int, required=True)
    ap.add_argument("--stakeholder", default="family")
    ap.add_argument("--kind", default="holdings")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    if a.kind not in KINDS:
        sys.exit(f"bad kind {a.kind}")
    d = json.load(open(DATA, encoding="utf-8"))
    fam = next((f for f in d["families"] if f["id"] == a.family), None)
    if not fam:
        sys.exit("unknown family")
    people = {"family": {"name": fam["contact_name"], "email": fam["contact_email"]}}
    people.update({s["id"]: s for s in d["stakeholders"]})
    who = people.get(a.stakeholder)
    if not who:
        sys.exit("unknown stakeholder")
    note = "".join(ch for ch in a.note if ch.isprintable())[:300]
    text, csv_bytes = build(d, fam, who, a.kind, note)
    to = os.environ.get("REPORT_TO", "squad_1@pg27.mesaschool.co")
    atts = [(f"{fam['name'].replace(' ', '_')}_holdings.csv", csv_bytes, "text/csv")] if a.kind != "performance" else None
    Mailbox().send(to, f"[Anchorline] {fam['name']} {a.kind} report (requested for {who['name']})", text, attachments=atts)
    print(f"sent to {to}")


if __name__ == "__main__":
    main()
