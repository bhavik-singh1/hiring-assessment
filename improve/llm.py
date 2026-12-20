"""Text-model helper for the judge and the proposer (Gemini generateContent, JSON out)."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

TEXT_MODEL = "gemini-3.8-flash"
# The free tier allows 20 text requests a day per model. When one is used up, the next takes over.
MODEL_POOL = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-flash-latest"]
_exhausted: set[str] = set()
_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def generate(prompt: str, api_key: str, model: str = TEXT_MODEL, json_out: bool = True, temperature: float = 0.2) -> tuple[str, dict]:
    """Returns (text, usage_metadata), trying the model pool in order when a model's daily quota is used up."""
    last = None
    for m in [model] + [x for x in MODEL_POOL if x != model]:
        if m in _exhausted:
            continue
        try:
            return _generate(prompt, api_key, m, json_out, temperature)
        except DailyQuota as exc:
            _exhausted.add(m)
            last = exc
        except RuntimeError as exc:
            last = exc  # an overloaded or failing model: try the next
    raise RuntimeError(f"no text model could answer: {last}")


class DailyQuota(RuntimeError):
    pass


def _generate(prompt: str, api_key: str, model: str, json_out: bool, temperature: float) -> tuple[str, dict]:
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature, **({"responseMimeType": "application/json"} if json_out else {})}}
    req = urllib.request.Request(_URL.format(model=model), data=json.dumps(body).encode(),
                                 headers={"x-goog-api-key": api_key, "Content-Type": "application/json"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                resp = json.load(r)
            text = "".join(p.get("text", "") for p in resp["candidates"][0]["content"]["parts"])
            return text, resp.get("usageMetadata", {})
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", "replace")
            if exc.code == 429 and "PerDay" in body_text:
                raise DailyQuota(f"{model}: daily quota used up") from exc
            if exc.code in (429, 500, 503) and attempt < 3:
                time.sleep(10 * (attempt + 1))
                continue
            raise RuntimeError(f"{model}: HTTP {exc.code} {body_text[:200]!r}") from exc
        except (TimeoutError, OSError) as exc:
            if attempt < 2:
                continue
            raise RuntimeError(f"{model}: {exc!r}") from exc
    raise RuntimeError("unreachable")


def generate_json(prompt: str, api_key: str, model: str = TEXT_MODEL) -> tuple[dict, dict]:
    for attempt in range(3):
        text, usage = generate(prompt, api_key, model)
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        try:
            return json.loads(text), usage
        except ValueError:
            continue
    raise RuntimeError(f"{model} did not return JSON: {text[:300]!r}")
