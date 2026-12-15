# Anchorline Capital – News-Driven Paper-Trading Pilot
## DESIGN.md (v2 – for approval before any further code changes)

Status: the zip you supplied already contains a working first build. This v2 design (a) restates
scope against your brief, (b) lists how every rule is interpreted and where it is enforced, and
(c) lists the gaps I found in the supplied build, which I propose to fix. Nothing in the code has
been changed yet.

---

## 1. Scope

**In:** Alpaca PAPER only; long-only US stocks; news-driven entries from 4 sources; LLM proposes,
plain code decides; 15-minute idempotent "ticks" on GitHub Actions; state committed to the repo;
email agent (daily report + inbox rule changes); static dashboard on GitHub Pages (Karthik /
Family / Mr Anand views); offline simulation; README; "Setup check" workflow.

**Out:** live trading, margin, shorting, options, crypto, pre/after-hours orders, logins per
family, any guarantee of profit.

**Pilot window:** trading days 14–18 Dec 2026 (per the case PDF; supersedes the 15–20 Dec in the typed brief). New entries happen on
Tue 15, Wed 16, Thu 17 and Fri 18 Dec. The system keeps running afterwards until every position
is sold by its own 3-day deadline (last possible sale: Tue 22 Dec).

## 2. Hard rules → how interpreted → where enforced (all in plain code)

| # | Rule | Interpretation | Enforced in |
|---|---|---|---|
| 1 | Trade needs a news event | Candidate can only be created from a stored news item with source, headline, URL, publish time. No URL = rejected. | `signals.py`, `trading.check_and_size` |
| 2 | Sell within 3 trading days | Entry day = day 1; sold by close of day 3 (Alpaca calendar, holidays respected). Forced exit in the last 45 min of the deadline day; anything past deadline is sold immediately. Open positions are NOT force-closed at pilot end. | `trading.manage_exits` |
| 3 | ≤10% per stock | New entries ≤8%. If a position drifts above 9.8% it is trimmed to 9% (partial sell). | `trading.check_and_size`, `trading.enforce_caps` |
| 4 | Never out of cash | `max_margin_multiplier=1`, `no_shorting=true` set by Setup check. Buys sized from CASH minus pending buys, minus 10% reserve, minus 1% slippage buffer. Long only. | `trading.check_and_size`, `scripts/check_setup.py` |
| 5 | ≥20 completed trades, but quality first | Score threshold 0.55; quiet days allowed and reported. Stop-loss −4% / take-profit +6% recycle capital. | `signals.py`, `trading.manage_exits` |
| 6 | Written reason per trade | News + LLM rationale + confidence + source trust + risk checks + order IDs; trade ID inside Alpaca `client_order_id` (timestamp suffix keeps it unique). | `state.json`, dashboard |
| 7 | Regular session only | Orders only while Alpaca clock `is_open`; no entries in last 60 min. Pre-market used only for reading and planning. | `main.tick` |

Other gates: max 8 entries/day, max 12 open positions, price ≥ $5, avg daily traded value ≥ $10M
(SIP bars, IEX fallback), NYSE/NASDAQ/ARCA/AMEX/BATS only, not already held, skip if already up
>8% vs previous close. Every rejected candidate is logged with its reason.

Learning loop: trust += 0.08·tanh(return%/3), clamped to [0.10, 0.90]; priors sec_8k 0.60,
benzinga 0.55, press wires 0.50; score = confidence × trust/0.5; history kept.

## 3. Email agent
- Daily report ~19:00–19:45 IST (75 min before open) to squad_1@pg27.mesaschool.co, even on quiet days.
- Inbox read every run. Only the authorised address can change rules; LLM maps the email onto a
  **whitelist** with safety bounds; margin/shorting/live can never be enabled; ambiguous →
  clarification reply, rules unchanged; changes are logged and confirmed old → new.
- Others (incl. "Mr Anand says go all-in") are logged and ignored. Public dashboard masks
  non-authorised addresses.

## 4. Dashboard and cost
Static `docs/index.html` reads `docs/data/dashboard.json` written every tick. Karthik view: trades
+ reasons, positions/weights, equity chart, source trust, rules + change log, emails, reports,
rejected signals, daily cost (tokens × price per call). Family view: 14 families, fixed random
contributions totalling $100,000. Mr Anand view: summary + why money is spread.

## 5. Audit of the supplied build – gaps I propose to fix

| # | Finding | Proposed fix |
|---|---|---|
| G1 | `settings.json` pilot dates are 14–18 Dec; brief said 15–20 Dec but the case PDF says 14–18 Dec. | Keep 14–18 Dec (PDF is authoritative). |
| G2 | Old DESIGN.md named files that do not exist (`risk.py`, `execution.py`, `setup_account.py`) and said a 30-min exit window; code uses 45. | This document replaces it. |
| G3 | Email auth: only an explicit `fail` is rejected; a mail with no auth header is trusted. A spoof of the authorised address could slip through. | Require an auth **pass** (DMARC, or SPF/DKIM aligned) before changing rules; otherwise log + ask for confirmation. (Needs your choice – see questions.) |
| G4 | Bug: inbox mails are marked read BEFORE the LLM runs. If the LLM fails, the "retry next run" never happens and Karthik's change is lost. | Mark read only after successful processing. |
| G5 | Simulation does not test a spoofed mail *from the authorised address with failed DMARC*, and only prints (does not assert) max position weight, entries/day, last-60-min entries, 10% reserve. Broker fills instantly (no partial fills/cancels). | Add the spoof case and assertions for every rule; add partial-fill / unfilled-exit scenarios. |
| G6 | Trim order IDs are not shown in the order-ID list. | Include them. |
| G7 | LLM model names/prices in settings are from an older generation. | Confirm model + price (see questions). |
| G8 | GitHub cron can run late or skip a run. | Already mitigated by extra close-time runs and "past deadline → sell immediately"; keep, and add a "missed tick" note in the report. |

## 6. Process from here
1. You approve this design (and answer the questions).
2. I apply fixes G1–G8 in small steps and explain each file for your viva.
3. I run the offline simulation and show the rule-check summary.
4. I update the README, then walk you through GitHub / Alpaca / Gmail setup with GUI steps.

**Time warning:** the first session opens tonight at 20:00 IST (09:30 ET). Alpaca keys, Gmail app
password, GitHub repo + secrets and Pages must exist before then for 15 Dec to count.
