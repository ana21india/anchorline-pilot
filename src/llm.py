"""LLM wrapper: Anthropic (default) or Google Gemini. Returns parsed JSON + logs cost."""
import json
import os
import re
import time

import requests

from .state import iso


class LLMError(Exception):
    pass


class LLM:
    def __init__(self, settings, state):
        cfg = settings.get("llm", {})
        self.prices = cfg.get("price_per_mtok", {})
        self.default_price = cfg.get("default_price_per_mtok", {"in": 0.0, "out": 0.0})
        self.fallbacks = list(cfg.get("gemini_fallbacks", []))
        self.state = state
        if os.environ.get("ANTHROPIC_API_KEY"):
            self.provider, self.model = "anthropic", os.environ.get("LLM_MODEL") or cfg.get("anthropic_model")
        elif os.environ.get("GEMINI_API_KEY"):
            self.provider, self.model = "gemini", os.environ.get("LLM_MODEL") or cfg.get("gemini_model")
        else:
            raise LLMError("No LLM key: set ANTHROPIC_API_KEY or GEMINI_API_KEY")

    def _record(self, purpose, tin, tout):
        p = self.prices.get(self.model) or self.default_price
        cost = tin / 1e6 * p["in"] + tout / 1e6 * p["out"]
        self.state["costs"].append({"at": iso(), "purpose": purpose, "model": self.model,
                                    "tokens_in": tin, "tokens_out": tout, "usd": round(cost, 6)})

    def _call(self, system, user, max_tokens):
        if self.provider == "anthropic":
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=90, headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                "content-type": "application/json"},
                json={"model": self.model, "max_tokens": max_tokens, "system": system,
                      "messages": [{"role": "user", "content": user}]})
            if r.status_code >= 400:
                raise LLMError(f"anthropic {r.status_code}: {r.text[:300]}")
            d = r.json()
            text = "".join(b.get("text", "") for b in d.get("content", []))
            u = d.get("usage", {})
            return text, u.get("input_tokens", 0), u.get("output_tokens", 0)
        last = None
        for model in [self.model] + [m for m in self.fallbacks if m != self.model]:
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                   f"?key={os.environ['GEMINI_API_KEY']}")
            gen = {"maxOutputTokens": max(max_tokens, 2048), "responseMimeType": "application/json", "temperature": 0.2}
            if "2.5" in model:
                gen["thinkingConfig"] = {"thinkingBudget": 0}   # keep output tokens for the JSON answer
            r = requests.post(url, timeout=90, json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": gen})
            if r.status_code == 404:      # model retired: try the next one
                last = LLMError(f"gemini model {model} not found")
                continue
            if r.status_code >= 400:
                raise LLMError(f"gemini {r.status_code}: {r.text[:300]}")
            self.model = model
            d = r.json()
            parts = (d.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts)
            u = d.get("usageMetadata", {})
            return text, u.get("promptTokenCount", 0), (u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))
        raise last or LLMError("gemini: no model available")

    def json(self, purpose, system, user, max_tokens=2000):
        last = None
        for attempt in range(2):
            try:
                text, tin, tout = self._call(system, user, max_tokens)
                self._record(purpose, tin, tout)
                try:
                    return parse_json(text)
                except ValueError:
                    raise ValueError(f"model {self.model} returned no JSON (tokens out={tout}): {text[:150]!r}")
            except (LLMError, ValueError, requests.RequestException) as e:
                last = e
                time.sleep(3)
        raise LLMError(f"{purpose}: {last}")


def parse_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
        if not m:
            raise ValueError("LLM did not return JSON")
        return json.loads(m.group(1))
