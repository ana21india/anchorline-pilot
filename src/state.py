"""Persistent state (one JSON file committed to the repo by every run) and settings."""
import copy
import json
import os
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.environ.get("STATE_DIR", os.path.join(ROOT, "state"))
STATE_FILE = os.path.join(STATE_DIR, "state.json")
SETTINGS_FILE = os.path.join(ROOT, "config", "settings.json")
FAMILIES_FILE = os.path.join(ROOT, "config", "families.json")


_CLOCK = None  # tests can set this to a function returning a fake "now"


def set_clock(fn):
    global _CLOCK
    _CLOCK = fn


def now_utc():
    return _CLOCK() if _CLOCK else datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now_utc()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default):
    if not os.path.exists(path):
        return copy.deepcopy(default)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=False, default=str)
    os.replace(tmp, path)


def load_settings():
    return load_json(SETTINGS_FILE, {})


def load_families():
    return load_json(FAMILIES_FILE, {"families": []})


EMPTY_STATE = {
    "version": 1,
    "trades": [],            # every trade (queued -> open -> closed), the audit trail
    "decisions": [],         # rejected / skipped candidates with reasons
    "sources": {},           # source_key -> {trust, wins, losses, trades, history[]}
    "rules": {"active": {}, "changes": []},
    "emails": [],            # emails seen and what was done
    "processed_message_ids": [],
    "costs": [],             # one row per LLM call
    "snapshots": [],         # portfolio snapshots
    "news_seen": {},         # news id -> first seen time
    "alerts": [],            # every Telegram/email alert (also used for the evening digest)
    "reports": {},           # session date -> {sent_at, subject}
    "meta": {"last_scan_at": None, "last_tick_at": None, "trade_seq": 0, "errors": []},
}


def load_state(settings):
    st = load_json(STATE_FILE, EMPTY_STATE)
    for k, v in EMPTY_STATE.items():
        st.setdefault(k, copy.deepcopy(v))
    # active rules = defaults from settings, overridden by email changes
    base = copy.deepcopy(settings.get("rules", {}))
    base.update(st["rules"].get("overrides", {}))
    st["rules"]["active"] = base
    st["rules"].setdefault("overrides", {})
    for key, prior in settings.get("source_priors", {}).items():
        st["sources"].setdefault(key, {"trust": prior, "prior": prior, "wins": 0, "losses": 0,
                                       "trades": 0, "history": []})
    return st


def save_state(st):
    # keep the file bounded
    st["decisions"] = st["decisions"][-1500:]
    st["alerts"] = st.get("alerts", [])[-400:]
    st["costs"] = st["costs"][-3000:]
    st["meta"]["errors"] = st["meta"]["errors"][-50:]
    st["processed_message_ids"] = st["processed_message_ids"][-500:]
    if len(st["news_seen"]) > 4000:
        items = sorted(st["news_seen"].items(), key=lambda kv: kv[1])[-3000:]
        st["news_seen"] = dict(items)
    save_json(STATE_FILE, st)


def next_trade_id(st):
    st["meta"]["trade_seq"] = st["meta"].get("trade_seq", 0) + 1
    return f"T{st['meta']['trade_seq']:04d}"


def log_error(st, where, err):
    st["meta"]["errors"].append({"at": iso(), "where": where, "error": str(err)[:500]})
    print(f"[error] {where}: {err}")
