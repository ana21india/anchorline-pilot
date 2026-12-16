"""Run once before the pilot (locally or via the 'Setup check' GitHub Action).

  python -m scripts.check_setup            # checks everything, switches margin + shorting OFF
  python -m scripts.check_setup --email    # also sends a test email to REPORT_TO

Checks: Alpaca paper keys, account configuration (margin off, no shorting), market clock,
news sources, LLM key, and the mailbox (IMAP login + optional test send).
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import news  # noqa: E402
from src.alpaca import Alpaca  # noqa: E402
from src.state import load_settings, load_state  # noqa: E402


def step(name, fn):
    try:
        out = fn()
        print(f"  OK   {name}: {out}")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  FAIL {name}: {e}")
        return False


def main():
    settings = load_settings()
    ok = True
    print("Alpaca (paper)")
    a = Alpaca()
    ok &= step("account", lambda: (lambda x: f"status={x['status']} equity=${float(x['equity']):,.2f} "
                                             f"cash=${float(x['cash']):,.2f}")(a.account()))
    ok &= step("switch OFF margin and shorting",
               lambda: (lambda c: f"max_margin_multiplier={c.get('max_margin_multiplier')} "
                                  f"no_shorting={c.get('no_shorting')}")(
                   a.set_config(max_margin_multiplier="1", no_shorting=True)))
    ok &= step("clock", lambda: a.clock())
    ok &= step("positions (should be none at start)", lambda: len(a.positions()))
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    print("News sources")
    step("alpaca news", lambda: len(news.fetch_alpaca(a, since)))
    step("sec 8-K", lambda: len(news.fetch_sec(since)))
    step("sec form 4 (insider buys, last 40 min)", lambda: len(news.fetch_sec_form4(since)))
    step("federal reserve (economic)", lambda: len(news.fetch_fed(since)))
    for k in news.RSS_FEEDS:
        step(k, lambda k=k: len(news.fetch_rss(k, since)))
    if os.environ.get("TAVILY_API_KEY"):
        step("tavily", lambda: len(news.fetch_tavily(since)))
        step("tavily economic", lambda: len(news.fetch_tavily_econ(since)))
    else:
        print("  --   tavily: TAVILY_API_KEY not set (optional)")
    print("LLM")

    def llm_test():
        from src.llm import LLM
        st = load_state(settings)
        out = LLM(settings, st).json("setup_check", "Reply with JSON only.", 'Return {"ok": true}', 50)
        return f"{out} cost=${st['costs'][-1]['usd']:.6f}"
    ok &= step("llm call", llm_test)
    print("Telegram")
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        def tg_test():
            from src.telegram import Telegram
            t = Telegram()
            t.send("Anchorline pilot: Telegram alerts connected. Reply /stop <trade id> to veto a planned buy, /status for a summary.")
            return "test message sent"
        ok &= step("telegram", tg_test)
    else:
        print("  --   telegram: TELEGRAM_BOT_TOKEN not set (optional)")
    print("Email")

    def imap_test():
        from src.emailer import Mailbox
        import imaplib
        m = Mailbox()
        c = imaplib.IMAP4_SSL(m.imap_host, 993)
        c.login(m.addr, m.password)
        c.logout()
        return f"IMAP login ok for {m.addr}"
    ok &= step("imap login", imap_test)
    if "--email" in sys.argv:
        def send_test():
            from src.emailer import Mailbox
            to = os.environ.get("REPORT_TO", "squad_1@pg27.mesaschool.co")
            Mailbox().send(to, "Anchorline pilot: system online",
                           "This is a one-time test message: the Anchorline pilot system is connected and will "
                           "send its daily report before each US market open during the pilot.")
            return f"sent to {to}"
        ok &= step("send test email", send_test)
    print("\nALL CHECKS PASSED" if ok else "\nSOME CHECKS FAILED - fix them before the pilot")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
