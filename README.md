# Anchorline Capital — Autonomous News-Driven Paper-Trading Pilot

An AI system that reads company news and SEC filings before and during each US market session,
decides which stocks to buy, trades them in an **Alpaca paper account** under hard risk rules,
learns which news sources to trust, emails a daily report, follows rule changes sent by email,
and publishes a live dashboard for three audiences. It runs on its own via GitHub Actions.

See **[DESIGN.md](DESIGN.md)** for the full specification: scope, rule interpretations, architecture.

```
GitHub Actions (every 15 min, Mon–Fri 17:30–03:15 IST)
   └─ python -m src.main  (one idempotent "tick")
        ├─ inbox.py      read email → apply whitelisted rule changes from the authorised address
        ├─ trading.py    reconcile orders/fills → exits (stop, target, 3-day limit) → 10% cap trims
        ├─ signals.py    news.py sources → price/liquidity screen → LLM evaluation → score × source trust
        ├─ trading.py    risk gate (cap, cash reserve, no margin, tradability) → market orders
        ├─ trading.py    learning loop: source trust updated after every closed trade
        ├─ report.py     daily email before the open (also on quiet days)
        └─ dashboard.py  writes docs/data/dashboard.json → GitHub Pages dashboard (docs/index.html)
   state/state.json is committed back to the repo after every run (full audit trail).
```

---

## Setup (about 45 minutes)

### 1. Alpaca paper account
1. Sign up at https://alpaca.markets and open the **Paper** account (never a live account).
2. In the paper dashboard choose **API Keys → Generate**. Copy the **Key ID** and **Secret Key**.
3. Check the paper balance is $100,000 with no positions. If not, reset the paper account.

### 2. A Gmail account for the system
1. Create a new Gmail address just for the bot (e.g. `anchorline.pilot.yourname@gmail.com`).
2. Turn on **2-Step Verification** (Google Account → Security).
3. Create an **App password** (Google Account → Security → App passwords). Copy the 16 characters.
   This is what the system uses to send and read mail (SMTP/IMAP). IMAP is on by default in Gmail.

### 3. An LLM API key (one of these)
- **Anthropic (default):** https://console.anthropic.com → API Keys → create key, add a few dollars of
  credit. Default model `claude-haiku-4-5` (priced in `config/settings.json`; check the current price at
  https://docs.claude.com/en/docs/about-claude/pricing and update `price_per_mtok` if different).
- **Google Gemini (free tier):** https://aistudio.google.com → Get API key. Used automatically if no
  Anthropic key is set. Override the model with a repository variable `LLM_MODEL` if needed.

Expected cost with Haiku: roughly $0.05–$0.50 per trading day.

### 4. GitHub repository
1. Create a **public** repository, e.g. `anchorline-pilot` (public = free Actions minutes and free Pages;
   your keys stay private in Secrets).
2. Upload this folder. Easiest with git:
   ```bash
   cd anchorline-pilot
   git init && git add . && git commit -m "Anchorline pilot"
   git branch -M main
   git remote add origin https://github.com/<you>/anchorline-pilot.git
   git push -u origin main
   ```
   (If you use the web "Upload files" page, make sure the hidden `.github` folder is uploaded too.)
3. **Settings → Secrets and variables → Actions → Secrets → New repository secret**, add:
   | Name | Value |
   |---|---|
   | `ALPACA_API_KEY` | Alpaca paper Key ID |
   | `ALPACA_SECRET_KEY` | Alpaca paper Secret |
   | `ANTHROPIC_API_KEY` *or* `GEMINI_API_KEY` | LLM key |
   | `EMAIL_ADDRESS` | the bot Gmail address |
   | `EMAIL_APP_PASSWORD` | the 16-character app password |
4. Same page → **Variables** tab, add:
   | Name | Value |
   |---|---|
   | `DASHBOARD_URL` | `https://<you>.github.io/anchorline-pilot/` |
   | `SEC_USER_AGENT` | `Anchorline Pilot <your name> <your email>` (SEC asks for a contact) |
   | `REPORT_TO` | optional; defaults to `squad_1@pg27.mesaschool.co` |
5. **Settings → Actions → General → Workflow permissions → Read and write permissions → Save.**
6. **Settings → Pages → Source: Deploy from a branch → Branch `main`, folder `/docs` → Save.**

### 5. Check everything works
1. **Actions → Setup check → Run workflow** (tick "Send a test email"). Every line should say `OK`.
   This also switches the paper account's margin **off** and disables short selling.
2. **Actions → Pilot tick → Run workflow** once. Open your `DASHBOARD_URL` — it should show data.
3. From then on the schedule runs by itself. Nothing needs to be pressed.

### 6. Pilot dates
Set `pilot.start_date` / `pilot.end_date` in `config/settings.json` to the test window
(US dates). New entries happen only inside the window; exits continue until every position is sold.

### What to submit
- Live system / dashboard: `https://<you>.github.io/anchorline-pilot/`
  (views: `#karthik`, `#family?f=1`, `#anand`)
- GitHub repository URL
- Alpaca paper Key ID + Secret (in the form provided)
- The bot's email address

---

## Running locally (optional)
```bash
pip install -r requirements.txt
export ALPACA_API_KEY=... ALPACA_SECRET_KEY=... ANTHROPIC_API_KEY=... EMAIL_ADDRESS=... EMAIL_APP_PASSWORD=...
python -m scripts.check_setup          # connections
python -m src.main                      # one tick
python -m tests.simulate                # offline 7-day simulation with fake broker/news/LLM
python -m pytest -q tests/test_units.py # unit tests
```

## Rule changes by email
Email from the authorised address (default `squad_1@pg27.mesaschool.co`) is read every 15 minutes.
The LLM maps the request onto whitelisted settings (position cap, holding days, cash reserve,
stop/target, daily trade limit, banned tickers/sectors, pause, close all, guidance for stock selection).
Changes apply from that moment, are logged on the dashboard and in the next report, and are acknowledged
by reply. Margin, shorting and live trading can never be enabled. Mail from other addresses, or
instructions from people other than the investment head (e.g. "the owner says go all-in"), are logged
and not acted on.

## Safety
- Paper only: the Alpaca client refuses any non-paper URL.
- Long only, margin off, buys sized from cash with a 10% reserve.
- Regular session only: no pre-market or after-hours orders.
- Every decision (including rejected ones) is recorded with its reason.

*Learning exercise. Nothing here is investment advice.*

---

## Notes added in v2
- **Pilot dates** are 14–18 Dec 2026 (`config/settings.json`, per the case PDF). Positions opened late in the window are sold by their own 3-day deadlines (last: 22 Dec). Telegram and Tavily are optional extras; the system runs fully without them.
- **Email security:** a rule-change email from Karthik's address is only obeyed if Gmail shows an authentication **pass** (DMARC/SPF/DKIM). A failed check is logged as a spoof; "no result" is logged as *unverified* and the system emails Karthik asking him to resend. To relax this, add a repository variable `REQUIRE_AUTH_PASS` = `0` (Settings → Secrets and variables → Actions → Variables).
- **Gemini:** if the default model has been retired, the system automatically tries the fallback models in `settings.json`. Run **Setup check** to see which model works; token cost for unlisted models uses a default price.
- **Daily report** is sent ~19:00 IST (60 minutes before the US open).
- Run the offline simulation with `python tests/simulate.py` — it ends with `ALL RULE ASSERTIONS PASSED`.

## Telegram alerts + veto window (optional)
1. In Telegram open **@BotFather** → `/newbot` → copy the bot token. 2. Send any message to your new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `"chat":{"id": ...}`.
3. Add GitHub secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
The bot alerts on every news scan, planned buy, buy, sell, closed trade, rule change and ignored email.
A planned buy is announced first and goes ahead automatically ~10 minutes later (`telegram.veto_minutes`) unless the chat
replies `/stop <trade id>`. The system never waits for a human; Telegram can veto or ask `/status`, nothing else.
Only the configured chat id is listened to.

## Optional extra news: Tavily
Add secret `TAVILY_API_KEY`; Tavily web-news results that name a US-listed ticker become a fifth source ("tavily").

## News categories and the economic-news guard
Every news item is tagged **Company announcement**, **Regulatory filing** (SEC 8-K, latest 300, plus insider open-market buys of $100k+ from Form 4) or **Economic news** (Federal Reserve releases, plus CPI/jobs/GDP headlines via Tavily when a key is set). Economic news has no ticker, so no stock is bought on it. It is shown to the analyst as context, and a high-impact release pauses *new buys* for `economic_pause_minutes` (30). Exits are never paused. The daily report and the Investment Head > News tab show the split.
