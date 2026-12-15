"""Telegram: alerts to a human, plus a veto channel.

The system NEVER waits for a human. A planned buy is announced here and goes ahead automatically
after the veto window unless the authorised chat replies /stop. Telegram can only veto or ask for
status; it cannot change any rule (rule changes come only from the authorised email address)."""
import os
import re

import requests


class Telegram:
    def __init__(self):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
        if not self.token or not self.chat_id:
            raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
        self.api = f"https://api.telegram.org/bot{self.token}"

    def send(self, text):
        r = requests.post(f"{self.api}/sendMessage", timeout=20,
                          json={"chat_id": self.chat_id, "text": text[:3900], "disable_web_page_preview": True})
        r.raise_for_status()

    def updates(self, offset=None):
        """New messages from the authorised chat only. Returns (list of texts, next_offset)."""
        params = {"timeout": 0, "allowed_updates": '["message"]'}
        if offset:
            params["offset"] = offset
        r = requests.get(f"{self.api}/getUpdates", params=params, timeout=20)
        r.raise_for_status()
        texts, nxt = [], offset
        for u in r.json().get("result", []):
            nxt = u["update_id"] + 1
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != self.chat_id:
                continue                      # anyone else is ignored
            if m.get("text"):
                texts.append(m["text"].strip())
        return texts, nxt


STOP_RE = re.compile(r"^/?stop(?:\s+(T\d{4}))?\s*$", re.I)


def parse_command(text):
    """('stop', 'T0002' | None) / ('status', None) / (None, None). Text is data, only these forms count."""
    m = STOP_RE.match(text or "")
    if m:
        return "stop", (m.group(1).upper() if m.group(1) else None)
    if re.match(r"^/?status\s*$", text or "", re.I):
        return "status", None
    return None, None
