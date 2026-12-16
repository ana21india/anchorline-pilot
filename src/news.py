"""News sources. Each source returns normalised items:
{id, source_key, source_name, headline, summary, url, published_at, tickers}
"""
import hashlib
import html
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

SEC_UA = os.environ.get("SEC_USER_AGENT", "Anchorline Pilot research contact@example.com")
TICKER_RE = re.compile(
    r"\((?:NASDAQ|Nasdaq|NYSE|NYSE American|NYSE MKT|NYSE Arca|Cboe BZX|CBOE|AMEX|Nasdaq GS|Nasdaq GM|Nasdaq CM)"
    r"(?:\s*[A-Za-z]*)?\s*:\s*([A-Z]{1,5}(?:\.[A-Z])?)\s*\)")
TAG_RE = re.compile(r"<[^>]+>")

# What kind of news each source brings. Dashboard and report group everything under these three.
CATEGORY = {"sec_8k": "regulatory", "sec_form4": "regulatory", "fed": "economic", "tavily_econ": "economic"}
CATEGORY_LABELS = {"announcement": "Company announcement", "regulatory": "Regulatory filing", "economic": "Economic news"}
HIGH_IMPACT_RE = re.compile(
    r"\bFOMC\b|federal funds rate|interest rate decision|rate (?:cut|hike|decision)|consumer price|\bCPI\b|inflation report|"
    r"nonfarm|non-farm|employment situation|jobs report|unemployment rate|gross domestic product|\bGDP\b|\bPCE\b|"
    r"retail sales|monetary policy", re.I)
FED_FEED = "https://www.federalreserve.gov/feeds/press_all.xml"
ECON_QUERIES = ["Federal Reserve FOMC interest rate decision today",
                "US CPI inflation jobs report GDP economic data released today"]

PRN = "https://www.prnewswire.com/rss/"
RSS_FEEDS = {
    "prnewswire": ("PR Newswire", [
        PRN + "news-releases-list.rss",
        PRN + "financial-services-latest-news/financial-services-latest-news-list.rss",
        PRN + "health-latest-news/health-latest-news-list.rss",
        PRN + "technology-latest-news/technology-latest-news-list.rss",
        PRN + "energy-latest-news/energy-latest-news-list.rss"]),
    "benzinga_rss": ("Benzinga (RSS)", ["https://www.benzinga.com/feed"]),
    "nasdaq_com": ("Nasdaq.com", ["https://www.nasdaq.com/feed/rssoutbound?category=Stocks",
                                  "https://www.nasdaq.com/feed/rssoutbound?category=Earnings"]),
    "globenewswire": ("GlobeNewswire", [
        "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/"
        "GlobeNewswire%20-%20News%20about%20Public%20Companies"]),
}
TAVILY_QUERIES = [
    "NASDAQ NYSE company announces FDA approval",
    "NASDAQ NYSE company raises guidance beats earnings expectations",
    "NASDAQ NYSE company awarded major contract partnership",
    "NASDAQ NYSE company to be acquired premium per share",
]
SEC_FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb="
            "&owner=include&start=0&count=100&output=atom")
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"


def _clean(text, limit=600):
    text = html.unescape(TAG_RE.sub(" ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _hid(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_alpaca(alpaca, since):
    out = []
    for n in alpaca.news(_iso(since)):
        syms = [s for s in (n.get("symbols") or []) if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", s)]
        src = (n.get("source") or "benzinga").lower()
        out.append({
            "id": f"alp-{n.get('id')}",
            "source_key": "alpaca_benzinga" if src == "benzinga" else f"alpaca_{src}",
            "source_name": f"Alpaca News ({src.title()})",
            "headline": _clean(n.get("headline"), 300),
            "summary": _clean(n.get("summary")),
            "url": n.get("url") or "",
            "published_at": n.get("created_at") or n.get("updated_at"),
            "tickers": syms[:5],
        })
    return out


def _cik_map():
    r = requests.get(SEC_TICKERS, headers={"User-Agent": SEC_UA}, timeout=20)
    r.raise_for_status()
    return {int(v["cik_str"]): v["ticker"].upper() for v in r.json().values()
            if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", v["ticker"].upper())}   # drops preferreds like COF-PN


def fetch_sec(since, pages=3):
    """Latest 8-K filings (current-events reports), `pages` x 100 deep so busy hours are not cut off."""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries, ok, last_err = [], 0, None
    for n in range(pages):
        try:
            r = requests.get(SEC_FEED.replace("start=0", f"start={n * 100}"), headers={"User-Agent": SEC_UA}, timeout=20)
            r.raise_for_status()
            entries += ET.fromstring(r.content).findall("a:entry", ns)
            ok += 1
        except Exception as e:  # noqa: BLE001
            last_err = e
            break
    if not ok:
        raise last_err
    cmap = _cik_map()
    out, seen = [], set()
    for e in entries:
        title = (e.findtext("a:title", default="", namespaces=ns) or "").strip()
        m = re.search(r"^(\S+)\s+-\s+(.*?)\s+\((\d{10})\)", title)
        if not m or not m.group(1).startswith("8-K"):
            continue
        cik = int(m.group(3))
        ticker = cmap.get(cik)
        if not ticker:
            continue
        updated = e.findtext("a:updated", default="", namespaces=ns)
        try:
            pub = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        except ValueError:
            continue
        if pub < since:
            continue
        link_el = e.find("a:link", ns)
        url = link_el.get("href") if link_el is not None else ""
        if url in seen:
            continue
        seen.add(url)
        summary = _clean(e.findtext("a:summary", default="", namespaces=ns))
        items = "; ".join(re.findall(r"Item \d+\.\d+:[^;]*?(?=Item \d+\.\d+:|$)", summary)) or summary
        out.append({
            "id": "sec-" + _hid(url),
            "source_key": "sec_8k",
            "source_name": "SEC EDGAR 8-K filing",
            "headline": f"{m.group(2)} filed {m.group(1)}",
            "summary": items[:600],
            "url": url,
            "published_at": _iso(pub),
            "tickers": [ticker],
        })
    return out


FORM4_FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&company=&dateb="
              "&owner=include&start=0&count=100&output=atom")
MIN_INSIDER_BUY_USD = 100_000


def parse_form4(xml_text):
    """Open-market purchases in one Form 4 -> (symbol, owner, role, usd) or None. Sales/awards/option exercises ignored."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    sym = (root.findtext(".//issuerTradingSymbol") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", sym):
        return None
    usd = 0.0
    for tx in root.iter("nonDerivativeTransaction"):
        if (tx.findtext(".//transactionCode") or "").strip() != "P":
            continue
        try:
            usd += float(tx.findtext(".//transactionShares/value")) * float(tx.findtext(".//transactionPricePerShare/value"))
        except (TypeError, ValueError):
            continue
    if usd < MIN_INSIDER_BUY_USD:
        return None
    owner = (root.findtext(".//reportingOwner//rptOwnerName") or "an insider").strip().title()
    role = (root.findtext(".//reportingOwner//officerTitle") or "").strip()
    if not role:
        role = "director" if (root.findtext(".//reportingOwner//isDirector") or "").strip() in ("1", "true") else "insider"
    return sym, owner, role, usd


def fetch_sec_form4(since, max_filings=25):
    """Insider open-market buying (Form 4) from the newest filings only; each candidate costs two SEC requests."""
    import time
    ns = {"a": "http://www.w3.org/2005/Atom"}
    since = max(since, datetime.now(timezone.utc) - timedelta(minutes=40))
    r = requests.get(FORM4_FEED, headers={"User-Agent": SEC_UA}, timeout=20)
    r.raise_for_status()
    out, seen = [], set()
    for e in ET.fromstring(r.content).findall("a:entry", ns):
        title = (e.findtext("a:title", default="", namespaces=ns) or "")
        if "(Issuer)" not in title:
            continue
        try:
            pub = datetime.fromisoformat((e.findtext("a:updated", default="", namespaces=ns) or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        link_el = e.find("a:link", ns)
        url = link_el.get("href") if link_el is not None else ""
        if pub < since or not url or url in seen:
            continue
        seen.add(url)
        if len(seen) > max_filings:
            break
        try:
            idx = requests.get(url, headers={"User-Agent": SEC_UA}, timeout=20).text
            hrefs = [h for h in re.findall(r'href="([^"]+\.xml)"', idx) if "xsl" not in h.lower()]
            if not hrefs:
                continue
            doc = requests.get("https://www.sec.gov" + hrefs[0], headers={"User-Agent": SEC_UA}, timeout=20).text
            time.sleep(0.15)
        except requests.RequestException:
            continue
        got = parse_form4(doc)
        if not got:
            continue
        sym, owner, role, usd = got
        head = f"Insider buying: {owner} ({role}) bought ${usd:,.0f} of {sym} stock in the open market"
        out.append({"id": "sec4-" + _hid(url), "source_key": "sec_form4", "source_name": "SEC EDGAR Form 4 (insider trade)",
                    "headline": head, "summary": head + ". Form 4 filings must be reported within two business days.",
                    "url": url, "published_at": _iso(pub), "tickers": [sym]})
    return out


def fetch_fed(since):
    """Federal Reserve press releases (rate decisions, statements). Economic news: no ticker, used as context and as a trading guard."""
    r = requests.get(FED_FEED, headers={"User-Agent": "AnchorlinePilot student-project"}, timeout=20)
    r.raise_for_status()
    out = []
    for it in ET.fromstring(r.content.lstrip(b"\xef\xbb\xbf")).iter("item"):
        title = _clean(it.findtext("title"), 300)
        link = (it.findtext("link") or "").strip()
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate") or "")
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if pub < since or not link:
            continue
        out.append({"id": "fed-" + _hid(link), "source_key": "fed", "source_name": "Federal Reserve",
                    "headline": title, "summary": _clean(it.findtext("description")), "url": link,
                    "published_at": _iso(pub), "tickers": []})
    return out


def fetch_tavily_econ(since):
    """Macro headlines via Tavily (needs TAVILY_API_KEY): CPI, jobs, GDP, Fed. Economic news: no ticker needed."""
    key = os.environ.get("TAVILY_API_KEY", "")
    if not key:
        return []
    out, seen = [], set()
    for q in ECON_QUERIES:
        r = requests.post("https://api.tavily.com/search", timeout=30,
                          headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                          json={"query": q, "topic": "news", "time_range": "day", "max_results": 8, "search_depth": "basic"})
        r.raise_for_status()
        for it in r.json().get("results", []):
            url, title = it.get("url") or "", _clean(it.get("title"), 300)
            try:
                pub = parsedate_to_datetime(it["published_date"])
                if pub.tzinfo is None:
                    pub = pub.replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            if not url or url in seen or pub < since:
                continue
            seen.add(url)
            out.append({"id": "tave-" + _hid(url), "source_key": "tavily_econ", "source_name": "Tavily (economic news)",
                        "headline": title, "summary": _clean(it.get("content"), 600), "url": url,
                        "published_at": _iso(pub), "tickers": []})
    return out


def fetch_rss(key, since):
    name, urls = RSS_FEEDS[key]
    out, seen = [], set()
    ok = 0
    last_err = None
    for url in urls:
        try:
            r = requests.get(url, headers={"User-Agent": "AnchorlinePilot student-project"}, timeout=20)
            r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as e:  # noqa: BLE001 - one bad feed URL must not hide the others
            last_err = e
            continue
        ok += 1
        for it in root.iter("item"):
            title = _clean(it.findtext("title"), 300)
            desc_raw = it.findtext("description") or ""
            link = (it.findtext("link") or "").strip()
            try:
                pub = parsedate_to_datetime(it.findtext("pubDate") or "")
                if pub.tzinfo is None:
                    pub = pub.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if pub < since:
                continue
            tickers = list(dict.fromkeys(TICKER_RE.findall(title + " " + html.unescape(desc_raw))))
            if not tickers:
                continue  # press release without a US-listed ticker is not tradable
            iid = f"{key}-" + _hid(link or title)
            if iid in seen:
                continue
            seen.add(iid)
            out.append({
                "id": iid, "source_key": key, "source_name": name,
                "headline": title, "summary": _clean(desc_raw), "url": link,
                "published_at": _iso(pub), "tickers": tickers[:3],
            })
    if not ok and last_err:
        raise last_err        # every URL of this source failed: gather() logs it and skips the source
    return out


def fetch_tavily(since):
    """Tavily web-news search (needs TAVILY_API_KEY). Only results that name a US-listed ticker are kept."""
    key = os.environ.get("TAVILY_API_KEY", "")
    if not key:
        return []
    out, seen = [], set()
    for q in TAVILY_QUERIES:
        r = requests.post("https://api.tavily.com/search", timeout=30,
                          headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                          json={"query": q, "topic": "news", "time_range": "day", "max_results": 15,
                                "search_depth": "basic"})
        r.raise_for_status()
        for it in r.json().get("results", []):
            url = it.get("url") or ""
            title = _clean(it.get("title"), 300)
            body = _clean(it.get("content"), 600)
            tickers = list(dict.fromkeys(TICKER_RE.findall(title + " " + body)))
            if not url or not tickers or url in seen:
                continue
            try:
                pub = parsedate_to_datetime(it["published_date"])
                if pub.tzinfo is None:
                    pub = pub.replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue        # no publish time = cannot show when the news came out: skip
            if pub < since:
                continue
            seen.add(url)
            out.append({"id": "tav-" + _hid(url), "source_key": "tavily", "source_name": "Tavily web news",
                        "headline": title, "summary": body, "url": url,
                        "published_at": _iso(pub), "tickers": tickers[:3]})
    return out


def gather(alpaca, max_age_hours, disabled, log):
    """Fetch from every enabled source. A failing source is logged and skipped."""
    since = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    items = []
    jobs = [("alpaca_benzinga", lambda: fetch_alpaca(alpaca, since)),
            ("sec_8k", lambda: fetch_sec(since)),
            ("sec_form4", lambda: fetch_sec_form4(since)),
            ("fed", lambda: fetch_fed(since))]
    jobs += [(k, (lambda k=k: fetch_rss(k, since))) for k in RSS_FEEDS]
    if os.environ.get("TAVILY_API_KEY"):
        jobs.append(("tavily", lambda: fetch_tavily(since)))
        jobs.append(("tavily_econ", lambda: fetch_tavily_econ(since)))
    for key, fn in jobs:
        if key in disabled:
            continue
        try:
            got = fn()
            for it in got:
                it["category"] = CATEGORY.get(it["source_key"], "announcement")
            print(f"[news] {key}: {len(got)} items")
            items.extend(got)
        except Exception as e:  # noqa: BLE001 - one bad feed must not stop the run
            log(f"news:{key}", e)
    return items


# ---------------------------------------------------------------- sanity checks before an item may start a trade
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_DATELINE = re.compile(r"^.{0,80}?\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(20\d\d)\b",
                       re.I | re.S)


def _http_check(url, **kw):
    r = requests.get(url, timeout=8, stream=True, allow_redirects=True,
                     headers={"User-Agent": "Mozilla/5.0 (compatible; research-bot)"})
    r.close()
    return r


def validate_item(it, now, max_age_hours, check=None):
    """(ok, reason). Rejects an item whose link is dead, whose time is in the future, or whose dateline is old.
    401/403/429, timeouts and server errors mean 'could not check', not 'dead': the item is allowed through."""
    pub = None
    try:
        pub = datetime.fromisoformat(str(it.get("published_at")).replace("Z", "+00:00"))
    except ValueError:
        pass
    if pub and pub > now + timedelta(minutes=10):
        return False, f"published time {it['published_at']} is in the future"
    m = _DATELINE.match(str(it.get("summary") or "")[:160]) or _DATELINE.match(str(it.get("headline") or "")[:160])
    if m:
        try:
            d = datetime(int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2)), tzinfo=timezone.utc)
            if d < now - timedelta(hours=max_age_hours + 24):
                return False, f"old dateline ({d.date().isoformat()}): a story from before the freshness limit"
        except ValueError:
            pass
    try:
        r = (check or _http_check)(it["url"])
    except requests.Timeout:
        return True, "could not check the link (timed out)"
    except requests.RequestException as e:
        return False, f"dead link (host unreachable: {str(e)[:80]})"
    except Exception as e:  # noqa: BLE001
        return True, f"could not check the link ({str(e)[:80]})"
    code = r.status_code
    if code in (404, 410):
        return False, f"dead link (HTTP {code})"
    if code in (401, 403, 429) or code >= 400:
        return True, f"could not check the link (HTTP {code})"
    return True, "ok"
