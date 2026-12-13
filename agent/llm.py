"""Gemini client: on-disk response cache, pacing, 429 backoff, usage capture.

The API key is read from the ``GEMINI_API_KEY`` environment variable, or from
the file named by ``GEMINI_API_KEY_FILE``. It is never logged, cached or traced.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

from . import config

API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
_last_call: dict[str, float] = {}
_exhausted: set[str] = set()


class LLMUnavailable(RuntimeError):
    """No key, or every configured model is out of quota."""


last_quota_note = ""


class DailyQuotaExhausted(RuntimeError):
    pass


def api_key() -> str | None:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("GEMINI_API_KEY_FILE", "").strip()
    if path and Path(path).is_file():
        key = Path(path).read_text(encoding="utf-8").strip()
        return key or None
    return None


def available() -> bool:
    return os.environ.get("CAMPAIGN_LLM_MODE", "live") != "offline" and api_key() is not None


def _redact(text: str) -> str:
    key = api_key()
    if key:
        text = text.replace(key, "[REDACTED]")
    return re.sub(r"key=[A-Za-z0-9_\-]{10,}", "key=[REDACTED]", text)


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cache_key(model: str, system: str, prompt: str, media: list[Path], gen: dict) -> str:
    payload = {"model": model, "system": system, "prompt": prompt,
               "media": [file_sha(p) for p in media], "gen": gen}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _cache_path(key: str) -> Path:
    return config.CACHE_DIR / "llm" / key[:2] / f"{key}.json"


def cache_get(key: str) -> dict | None:
    p = _cache_path(key)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
    return None


def cache_put(key: str, record: dict) -> None:
    p = _cache_path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def list_models() -> list[dict]:
    key = api_key()
    if not key:
        raise LLMUnavailable("no API key configured")
    out, token = [], None
    while True:
        params = {"pageSize": 200}
        if token:
            params["pageToken"] = token
        r = requests.get(f"{API_ROOT}/models", params=params, headers={"x-goog-api-key": key}, timeout=60)
        r.raise_for_status()
        data = r.json()
        out.extend(data.get("models", []))
        token = data.get("nextPageToken")
        if not token:
            return out


def _parts(prompt: str, media: list[Path]) -> list[dict]:
    parts: list[dict] = []
    for p in media:
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(p.read_bytes()).decode("ascii")}})
    parts.append({"text": prompt})
    return parts


def _usage(data: dict) -> dict[str, int]:
    um = data.get("usageMetadata", {})
    return {
        "input_tokens": um.get("promptTokenCount", 0),
        "output_tokens": um.get("candidatesTokenCount", 0),
        "thinking_tokens": um.get("thoughtsTokenCount", 0),
        "cached_input_tokens": um.get("cachedContentTokenCount", 0),
        "total_tokens": um.get("totalTokenCount", 0),
    }


def _record(model: str, data: dict) -> dict | None:
    """Turn a 200 response into a cacheable record; None when the candidate is empty."""
    cand = (data.get("candidates") or [{}])[0]
    content = cand.get("content") or {}
    parts = content.get("parts") or []
    text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))
    calls = [{"name": p["functionCall"].get("name", ""), "args": p["functionCall"].get("args") or {},
              "id": p["functionCall"].get("id")} for p in parts if "functionCall" in p]
    if not text.strip() and not calls:
        return None
    return {"model": model, "model_version": data.get("modelVersion"), "text": text, "function_calls": calls,
            "content": {"role": "model", "parts": parts}, "finish_reason": cand.get("finishReason"),
            "usage": _usage(data), "called_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def _note_quota(model: str, err_text: str) -> None:
    global last_quota_note
    q = re.findall(r'"quotaId":\s*"([^"]+)"|"quotaValue":\s*"([^"]+)"', err_text)
    if q:
        last_quota_note = f"{model}: " + ", ".join(x or y for x, y in q)


def _handle_error(model: str, resp: requests.Response, body: dict, attempt: int) -> str:
    """Sleep or raise according to the HTTP error; return a redacted description when a retry is due."""
    err_text = _redact(resp.text[:1500])
    last_err = f"HTTP {resp.status_code}: {err_text[:300]}"
    if resp.status_code == 429:
        _note_quota(model, err_text)
        if re.search(r"PerDay|per day|daily", err_text, re.I):
            raise DailyQuotaExhausted(f"{model}: daily quota reached")
        m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', err_text)
        time.sleep(min(float(m.group(1)) + 1 if m else 20 * (attempt + 1), 90))
    elif resp.status_code in (500, 502, 503, 504):
        time.sleep(min(60, 8 * (attempt + 1)))
    elif resp.status_code == 404:
        raise DailyQuotaExhausted(f"{model}: model not available")
    elif resp.status_code == 400 and "thinkingConfig" in body["generationConfig"]:
        # some models reject an explicit thinking budget: fall back to the model default
        body["generationConfig"] = {k: v for k, v in body["generationConfig"].items() if k != "thinkingConfig"}
    else:
        raise RuntimeError(last_err)
    return last_err


def _post(model: str, body: dict) -> dict:
    """POST one generateContent request with pacing, backoff and a bounded number of retries."""
    key = api_key()
    if not key:
        raise LLMUnavailable("no API key configured")
    wait = config.MIN_CALL_INTERVAL_S - (time.time() - _last_call.get(model, 0.0))
    if wait > 0:
        time.sleep(wait)
    last_err = ""
    for attempt in range(config.MAX_RETRIES):
        _last_call[model] = time.time()
        try:
            resp = requests.post(f"{API_ROOT}/models/{model}:generateContent",
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                                 data=json.dumps(body), timeout=300)
        except requests.RequestException as exc:
            last_err = _redact(f"network error: {type(exc).__name__}")
            time.sleep(min(60, 5 * (attempt + 1)))
            continue
        if resp.status_code == 200:
            rec = _record(model, resp.json())
            if rec:
                return rec
            last_err = "empty response"
            time.sleep(3)
            continue
        last_err = _handle_error(model, resp, body, attempt)
    raise RuntimeError(f"{model}: retries exhausted ({last_err})")


def _gen_config(json_mode: bool, temperature: float, max_output_tokens: int, thinking_budget: int | None) -> dict[str, Any]:
    gen: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_output_tokens}
    if json_mode:
        gen["responseMimeType"] = "application/json"
    if thinking_budget is not None:
        gen["thinkingConfig"] = {"thinkingBudget": thinking_budget}
    return gen


def _run_chain(chain: list[str], bodies: dict[str, dict], keys: dict[str, str], purpose: str) -> dict:
    """Serve from cache if any model in the chain has the answer, else call the first model with quota."""
    for model in chain:
        hit = cache_get(keys[model])
        if hit:
            return {**hit, "cached": True, "cache_key": keys[model], "purpose": purpose}
    if os.environ.get("CAMPAIGN_LLM_MODE", "live") == "offline":
        raise LLMUnavailable("offline mode and no cached response")
    errors: list[str] = []
    for model in chain:
        if model in _exhausted:
            continue
        try:
            rec = _post(model, bodies[model])
        except DailyQuotaExhausted as exc:
            _exhausted.add(model)
            errors.append(str(exc))
            continue
        cache_put(keys[model], rec)
        return {**rec, "cached": False, "cache_key": keys[model], "purpose": purpose}
    raise LLMUnavailable("; ".join(errors) or "no model available")


def generate(models: list[str] | str, system: str, prompt: str, media: list[Path] | None = None,
             json_mode: bool = True, temperature: float = 0.1, max_output_tokens: int = 8192,
             thinking_budget: int | None = None, purpose: str = "") -> dict:
    """Single-turn call. Returns {"text", "usage", "model", "cached", "cache_key"}.

    Every model in the chain is checked in the cache first, so a resumed run
    never repeats a call that already succeeded.
    """
    media = media or []
    chain = [models] if isinstance(models, str) else list(models)
    gen = _gen_config(json_mode, temperature, max_output_tokens, thinking_budget)
    bodies, keys = {}, {}
    for model in chain:
        body: dict[str, Any] = {"contents": [{"role": "user", "parts": _parts(prompt, media)}], "generationConfig": dict(gen)}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        bodies[model] = body
        keys[model] = cache_key(model, system, prompt, media, gen)
    return _run_chain(chain, bodies, keys, purpose)


def chat(models: list[str] | str, system: str, contents: list[dict], tools: list[dict] | None = None,
         tool_mode: str = "AUTO", allowed_tools: list[str] | None = None, temperature: float = 0.1, max_output_tokens: int = 8192,
         thinking_budget: int | None = None, purpose: str = "") -> dict:
    """One turn of a function-calling conversation.

    ``contents`` is the full history (user turns, model turns returned verbatim
    in ``rec["content"]``, and functionResponse turns). ``tools`` is a list of
    function declarations. ``tool_mode`` is AUTO (model decides), ANY (must call
    one of ``allowed_tools``; used to force the final ``submit_plan`` call) or NONE.
    Returns the record of ``generate`` plus ``function_calls`` and ``content``.
    """
    chain = [models] if isinstance(models, str) else list(models)
    gen = _gen_config(False, temperature, max_output_tokens, thinking_budget)
    bodies, keys = {}, {}
    for model in chain:
        body: dict[str, Any] = {"contents": contents, "generationConfig": dict(gen),
                                "systemInstruction": {"parts": [{"text": system}]}}
        if tools:
            body["tools"] = [{"functionDeclarations": tools}]
            fc: dict[str, Any] = {"mode": tool_mode}
            if tool_mode == "ANY" and allowed_tools:
                fc["allowedFunctionNames"] = allowed_tools
            body["toolConfig"] = {"functionCallingConfig": fc}
        bodies[model] = body
        payload = json.dumps({"model": model, "body": body}, sort_keys=True, ensure_ascii=False)
        keys[model] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return _run_chain(chain, bodies, keys, purpose)


def parse_json(text: str) -> Any:
    """Parse a JSON object from model text, tolerating code fences and stray prose."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start >= 0 and end > start:
            return json.loads(t[start:end + 1])
        raise
