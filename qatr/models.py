"""GitHub Models: free inference on the workflow's own token.

No API key of its own, no billing: the Actions run already carries a
GITHUB_TOKEN, and with `permissions: models: read` that token opens
https://models.github.ai/inference. Two calls per lecture at most - the term
pass and the outline - and both are optional: every caller has a local path
that runs when this module returns nothing.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request

log = logging.getLogger("qatr.models")

BASE = "https://models.github.ai/inference/chat/completions"

# Free-tier models, tried in order: a cheap one first, then larger ones that
# hold Arabic better if it is busy or rate-limited.
MODELS = (
    "openai/gpt-4o-mini",
    "meta/Llama-3.3-70B-Instruct",
    "mistral-ai/Mistral-Small-3.1",
)


def token() -> str:
    for name in ("GITHUB_TOKEN", "GH_MODELS_TOKEN", "GITHUB_MODELS_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def available() -> bool:
    return bool(token())


def chat(prompt: str, *, system: str | None = None, models: tuple[str, ...] = MODELS,
         max_tokens: int = 4000, temperature: float = 0.2,
         timeout: int = 180) -> str:
    """The model's answer as text, or "" when every model refused."""
    auth = token()
    if not auth:
        log.info("models: no token in the environment, skipping the call")
        return ""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    for model in models:
        for attempt in range(2):
            body = json.dumps({"model": model, "messages": messages,
                               "max_tokens": max_tokens, "temperature": temperature}).encode()
            request = urllib.request.Request(
                BASE, data=body, method="POST",
                headers={"Authorization": f"Bearer {auth}",
                         "Content-Type": "application/json",
                         "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"})
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    data = json.loads(response.read().decode("utf-8", "replace"))
                choices = data.get("choices") or []
                if choices:
                    text = (choices[0].get("message") or {}).get("content") or ""
                    if text.strip():
                        log.info("models: %s answered (%d chars)", model, len(text))
                        return text
                log.warning("models: %s answered with nothing usable", model)
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:200]
                except Exception:        # noqa: BLE001 - the code is the useful part
                    pass
                log.warning("models: %s HTTP %s %s", model, exc.code, detail)
                if exc.code in (401, 403, 404):
                    break                # no permission or no such model: next model
                time.sleep(2 * (attempt + 1))
            except Exception as exc:     # noqa: BLE001 - a network hiccup is not fatal
                log.warning("models: %s failed (%s)", model, str(exc)[:120])
                time.sleep(2 * (attempt + 1))
    return ""
