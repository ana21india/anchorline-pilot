"""Unit tests for parsing and safety logic. Run: python -m pytest -q"""
import email
import os
import sys
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import inbox, news, signals  # noqa: E402
from src.alpaca import Alpaca, AlpacaError  # noqa: E402
from src.emailer import auth_verdict, parse_message  # noqa: E402

RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Acme Corp (NASDAQ: ACME) Wins $2 Billion Contract</title><link>https://www.prnewswire.com/a</link>
<description>Acme Corp (NASDAQ: ACME) announced today...</description><pubDate>Tue, 15 Dec 2026 12:00:00 GMT</pubDate></item>
<item><title>Private firm news</title><link>https://www.prnewswire.com/b</link><description>no ticker</description>
<pubDate>Tue, 15 Dec 2026 12:00:00 GMT</pubDate></item>
</channel></rss>"""

SEC = b"""<?xml version="1.0" encoding="ISO-8859-1" ?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>8-K - APPLE INC (0000320193) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/320193/x-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-12-15 &lt;b&gt;AccNo:&lt;/b&gt; 1 &lt;b&gt;Size:&lt;/b&gt; 1 MB
&lt;br&gt;Item 2.02: Results of Operations and Financial Condition&lt;br&gt;Item 9.01: Financial Statements and Exhibits</summary>
<updated>2026-12-15T07:01:02-05:00</updated></entry>
<entry><title>4 - SOMEONE (0000000001) (Reporting)</title><link href="x"/><updated>2026-12-15T07:01:02-05:00</updated></entry>
</feed>"""


class R:
    def __init__(self, content=b"", js=None):
        self.content, self._js, self.status_code = content, js, 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._js


def test_rss_ticker_parsing():
    since = datetime(2026, 12, 15, tzinfo=timezone.utc)
    with mock.patch("src.news.requests.get", return_value=R(RSS)):
        items = news.fetch_rss("prnewswire", since)
    assert len(items) == 1 and items[0]["tickers"] == ["ACME"] and items[0]["url"].startswith("https://")


def test_sec_parsing():
    since = datetime(2026, 12, 15, tzinfo=timezone.utc)

    def fake_get(url, **kw):
        if "company_tickers" in url:
            return R(js={"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}})
        return R(SEC)
    with mock.patch("src.news.requests.get", side_effect=fake_get):
        items = news.fetch_sec(since)
    assert len(items) == 1 and items[0]["tickers"] == ["AAPL"]
    assert "Item 2.02" in items[0]["summary"]


def test_form4_purchase_only():
    xml = ("<ownershipDocument><issuer><issuerTradingSymbol>ABCD</issuerTradingSymbol></issuer><reportingOwner>"
           "<reportingOwnerId><rptOwnerName>DOE JANE</rptOwnerName></reportingOwnerId><reportingOwnerRelationship>"
           "<officerTitle>CEO</officerTitle></reportingOwnerRelationship></reportingOwner><nonDerivativeTable>"
           "<nonDerivativeTransaction><transactionCoding><transactionCode>{c}</transactionCode></transactionCoding>"
           "<transactionAmounts><transactionShares><value>5000</value></transactionShares><transactionPricePerShare>"
           "<value>40.5</value></transactionPricePerShare></transactionAmounts></nonDerivativeTransaction>"
           "</nonDerivativeTable></ownershipDocument>")
    assert news.parse_form4(xml.format(c="P")) == ("ABCD", "Doe Jane", "CEO", 202500.0)
    assert news.parse_form4(xml.format(c="S")) is None      # a sale is not a buy signal


def test_high_impact_economic_headlines():
    assert news.HIGH_IMPACT_RE.search("Federal Reserve issues FOMC statement")
    assert news.HIGH_IMPACT_RE.search("US consumer price index rises 0.3%")
    assert not news.HIGH_IMPACT_RE.search("Federal Reserve Board announces enforcement action against a bank")


def test_live_url_refused():
    try:
        Alpaca("k", "s", "https://api.alpaca.markets")
        assert False, "live URL must be refused"
    except AlpacaError:
        pass


def test_auth_verdict():
    dom = "squad_1@pg27.mesaschool.co"
    assert auth_verdict("mx.google.com; dkim=pass header.i=@pg27.mesaschool.co; spf=pass; dmarc=pass", dom) == "pass"
    assert auth_verdict("mx.google.com; spf=pass smtp.mailfrom=evil.com; dmarc=fail header.from=pg27.mesaschool.co", dom) == "fail"
    assert auth_verdict("mx.google.com; dkim=pass header.i=@evil.com", dom) == "none"
    assert auth_verdict("", dom) == "none"


def test_sanitize_whitelist_and_bounds():
    ok, refused = inbox.sanitize({"max_position_pct": 50, "use_margin": True, "banned_tickers": "tsla, nvda",
                                  "max_hold_trading_days": "2"}, {"max_position_pct": 10})
    assert ok["max_position_pct"] == 20.0          # clamped to safety bound
    assert ok["banned_tickers"] == ["NVDA", "TSLA"]
    assert ok["max_hold_trading_days"] == 2
    assert any("use_margin" in r for r in refused)


def test_parse_message_strips_quotes():
    raw = (b"From: Karthik <squad_1@pg27.mesaschool.co>\r\nSubject: Change\r\nMessage-ID: <x@y>\r\n"
           b"Content-Type: text/plain\r\n\r\nNew cap is 5%.\n\nOn Mon, Dec 14 2026 bot wrote:\n> old report")
    m = parse_message(email.message_from_bytes(raw))
    assert m["from_addr"] == "squad_1@pg27.mesaschool.co" and m["body"] == "New cap is 5%."


def test_prompts_format():
    signals.SYSTEM.format(guidance="x")
    inbox.SYSTEM.format(whitelist="{}", current="{}", context="{}")
