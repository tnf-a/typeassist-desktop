"""LLM provider backends: Anthropic (SDK), Google Gemini and OpenAI-compatible (HTTP)."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


class ProviderError(Exception):
    pass


def _resolve_key(cfg: dict) -> str:
    key = (cfg.get("api_key") or "").strip()
    if key.endswith("..."):  # placeholder from the example config
        key = ""
    env = cfg.get("api_key_env") or ""
    if not key and env:
        key = os.environ.get(env, "")
    return key


def _post_json(url: str, headers: dict, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        raise ProviderError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise ProviderError(f"Verbindungsfehler: {e.reason}") from e


class AnthropicProvider:
    def __init__(self, cfg: dict):
        import anthropic

        self._anthropic = anthropic
        kwargs = {"timeout": float(cfg.get("timeout", 60)), "max_retries": 2}
        key = _resolve_key(cfg)
        if key:
            kwargs["api_key"] = key
        if cfg.get("base_url"):
            kwargs["base_url"] = cfg["base_url"]
        self.client = anthropic.Anthropic(**kwargs)
        self.model = cfg.get("model", "claude-haiku-5-5")
        self.effort = cfg.get("effort", "low")
        self.fallbacks = bool(cfg.get("fallbacks", False))

    def complete(self, system: str, user: str) -> str:
        a = self._anthropic
        params = dict(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        if self.effort:
            params["output_config"] = {"effort": self.effort}
        try:
            if self.fallbacks:
                resp = self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params
                )
            else:
                resp = self.client.messages.create(**params)
        except a.AuthenticationError as e:
            raise ProviderError("Anthropic: API-Key ungültig oder fehlt") from e
        except a.RateLimitError as e:
            raise ProviderError("Anthropic: Rate-Limit erreicht") from e
        except a.APIStatusError as e:
            raise ProviderError(f"Anthropic HTTP {e.status_code}: {e.message}") from e
        except a.APIConnectionError as e:
            raise ProviderError("Anthropic: Verbindungsfehler") from e
        if resp.stop_reason == "refusal":
            raise ProviderError("Anthropic: Anfrage abgelehnt (refusal)")
        text = "".join(b.text for b in resp.content if b.type == "text")
        if not text.strip():
            raise ProviderError("Anthropic: leere Antwort")
        return text


class GeminiProvider:
    def __init__(self, cfg: dict):
        self.key = _resolve_key(cfg)
        self.model = cfg.get("model", "gemini-2.5-flash")
        self.timeout = float(cfg.get("timeout", 60))
        self.base = (cfg.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")

    def complete(self, system: str, user: str) -> str:
        if not self.key:
            raise ProviderError("Gemini: kein API-Key konfiguriert")
        data = _post_json(
            f"{self.base}/models/{self.model}:generateContent",
            {"x-goog-api-key": self.key},
            {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
            },
            self.timeout,
        )
        try:
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        except (KeyError, IndexError) as e:
            raise ProviderError(f"Gemini: unerwartete Antwort (Felder: {sorted(data)})") from e


class OpenAICompatProvider:
    """Any /chat/completions endpoint: OpenAI, OpenRouter, Mistral, Ollama, LM Studio, ..."""

    def __init__(self, cfg: dict):
        self.key = _resolve_key(cfg)
        self.model = cfg.get("model", "gpt-4o-mini")
        self.timeout = float(cfg.get("timeout", 60))
        self.base = (cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")

    def complete(self, system: str, user: str) -> str:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        data = _post_json(
            f"{self.base}/chat/completions",
            headers,
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            self.timeout,
        )
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            raise ProviderError(f"Unerwartete Antwort (Felder: {sorted(data)})") from e


class TestProvider:
    """Offline provider for testing: returns the text upper-cased after a short delay."""

    def __init__(self, cfg: dict):
        self.delay = float(cfg.get("delay", 0.5))

    def complete(self, system: str, user: str) -> str:
        import time

        time.sleep(self.delay)
        return user.split("Text:\n", 1)[-1].upper()


PROVIDERS = {
    "test": TestProvider,
    "anthropic": AnthropicProvider,
    "gemini": GeminiProvider,
    "openai": OpenAICompatProvider,
}


def make_provider(cfg: dict):
    kind = cfg.get("type", "anthropic")
    if kind not in PROVIDERS:
        raise ProviderError(f"Unbekannter Provider-Typ '{kind}' (erlaubt: {', '.join(PROVIDERS)})")
    return PROVIDERS[kind](cfg)
