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

RSS_FEEDS = {
    "prnewswire": ("PR Newswire", "https://www.prnewswire.com/rss/news-releases-list.rss"),
    "globenewswire": ("GlobeNewswire",
                      "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/"
                      "GlobeNewswire%20-%20News%20about%20Public%20Companies"),
}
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


def fetch_sec(since):
    r = requests.get(SEC_FEED, headers={"User-Agent": SEC_UA}, timeout=20)
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(r.content)
    cmap = _cik_map()
    out = []
    for e in root.findall("a:entry", ns):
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


def fetch_rss(key, since):
    name, url = RSS_FEEDS[key]
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 AnchorlinePilot"}, timeout=20)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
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
        out.append({
            "id": f"{key}-" + _hid(link or title),
            "source_key": key,
            "source_name": name,
            "headline": title,
            "summary": _clean(desc_raw),
            "url": link,
            "published_at": _iso(pub),
            "tickers": tickers[:3],
        })
    return out


def gather(alpaca, max_age_hours, disabled, log):
    """Fetch from every enabled source. A failing source is logged and skipped."""
    since = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    items = []
    jobs = [("alpaca_benzinga", lambda: fetch_alpaca(alpaca, since)),
            ("sec_8k", lambda: fetch_sec(since))]
    jobs += [(k, (lambda k=k: fetch_rss(k, since))) for k in RSS_FEEDS]
    for key, fn in jobs:
        if key in disabled:
            continue
        try:
            got = fn()
            print(f"[news] {key}: {len(got)} items")
            items.extend(got)
        except Exception as e:  # noqa: BLE001 - one bad feed must not stop the run
            log(f"news:{key}", e)
    return items
