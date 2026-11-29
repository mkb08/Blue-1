"""Async, bounded structured inference. Advisory only: no trading tools or token vault access."""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections import deque
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import SecretStr

from config import Settings


class BrainUnavailable(Exception):
    """A caller must abstain, never substitute an invented vote."""


class InvalidOutput(ValueError):
    pass


@dataclass(frozen=True)
class BrainReply:
    data: dict
    provider: str
    model: str
    attempts: int
    elapsed_ms: float


@dataclass
class Pool:
    name: str
    keys: tuple[SecretStr, ...] = field(repr=False)
    models: tuple[str, ...]
    cursor: int = 0
    disabled_keys: set[int] = field(default_factory=set)
    missing: set[tuple[int, str]] = field(default_factory=set)
    starts: deque = field(default_factory=deque)
    until: float = 0.0


def _finite(text):
    n = float(text)
    if not math.isfinite(n):
        raise InvalidOutput("Non-finite JSON number")
    return n


def _object(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise InvalidOutput("Duplicate JSON key")
        result[k] = v
    return result


def _validator(schema):
    # Schemas are application-owned, not model output. Never resolve remote references.
    def inspect(node):
        if isinstance(node, dict):
            for k in ("$ref", "$dynamicRef", "$recursiveRef"):
                if k in node and not str(node[k]).startswith("#"):
                    raise ValueError("Only local JSON Schema references are supported")
            if node.get("type") == "object" and node.get("additionalProperties") is not False:
                raise ValueError("Each object schema must specify additionalProperties: false")
            for child in node.values():
                inspect(child)
        elif isinstance(node, list):
            for child in node:
                inspect(child)

    if schema.get("type") != "object" or "$id" in schema:
        raise ValueError("Supply a closed object schema with local references")
    inspect(schema)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _retry_after(value):
    if not value:
        return None
    try:
        seconds = float(value)
        if not math.isfinite(seconds):
            return None
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds)


class CognitiveBrainRouter:
    """Prefer Gemini, then explicitly configured Groq and NVIDIA NIM pools.

    All keys in a provider share a conservative RPM window and 429 cooldown. Rotation
    handles healthy load distribution and revoked credentials, not quota circumvention.
    """

    def __init__(self, cfg: Settings, *, http: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.http = (
            http
            if http is not None
            else httpx.AsyncClient(timeout=cfg.brain_deadline_s, trust_env=False)
        )
        self.owns_http = http is None
        self.pools = [
            Pool(name, getattr(cfg, name + "_api_keys"), getattr(cfg, name + "_models"))
            for name in ("gemini", "groq", "nvidia")
        ]
        self.slots = asyncio.Semaphore(cfg.brain_concurrency)
        self.lock = asyncio.Lock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        if self.owns_http:
            await self.http.aclose()

    async def _reserve(self, exclude: set, deadline):
        while True:
            async with self.lock:
                now = time.monotonic()
                wake = math.inf
                for pool in self.pools:
                    while pool.starts and pool.starts[0] <= now - 60:
                        pool.starts.popleft()
                    ids = [(pool.cursor + i) % len(pool.keys) for i in range(len(pool.keys))]
                    candidate = next(
                        (
                            (i, model)
                            for model in pool.models
                            for i in ids
                            if i not in pool.disabled_keys
                            and (i, model) not in pool.missing
                            and (pool.name, i, model) not in exclude
                        ),
                        None,
                    )
                    if candidate is None:
                        continue
                    available = pool.until
                    if len(pool.starts) >= self.cfg.brain_rpm:
                        available = max(available, pool.starts[0] + 60)
                    if available > now:
                        wake = min(wake, available)
                        continue
                    i, model = candidate
                    pool.cursor = (i + 1) % len(pool.keys)
                    pool.starts.append(now)
                    return pool, i, model
            if wake >= deadline:
                raise BrainUnavailable(
                    "No authorised model available within the quota/deadline budget."
                )
            await asyncio.sleep(max(0, wake - time.monotonic()))

    def _request(self, pool, i, model, prompt, instruction, schema, native):
        key = pool.keys[i].get_secret_value()
        if pool.name == "gemini":
            generation = {"responseMimeType": "application/json", "maxOutputTokens": 2048}
            if native:
                generation["responseJsonSchema"] = schema
            return (
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                {"x-goog-api-key": key},
                {
                    "systemInstruction": {"parts": [{"text": instruction}]},
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": generation,
                },
            )
        base = (
            "https://api.groq.com/openai/v1"
            if pool.name == "groq"
            else "https://integrate.api.nvidia.com/v1"
        )
        body = {
            "model": model,
            "stream": False,
            "max_tokens": 2048,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": prompt},
            ],
        }
        if native:
            body["response_format"] = {"type": "json_object"}
        return base + "/chat/completions", {"Authorization": "Bearer " + key}, body

    @staticmethod
    def _decode(name, response, validator):
        try:
            body = response.json()
            if name == "gemini":
                candidate = body["candidates"][0]
                if candidate.get("finishReason") != "STOP":
                    raise InvalidOutput("Incomplete model response")
                text = "".join(
                    p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought")
                )
            else:
                choice = body["choices"][0]
                if choice.get("finish_reason") != "stop" or choice["message"].get("refusal"):
                    raise InvalidOutput("Incomplete model response")
                text = choice["message"]["content"]
            if not isinstance(text, str) or len(text) > 128_000:
                raise InvalidOutput("Missing or oversized JSON response")
            # No extraction from prose/fences, coercion, defaults, duplicate keys or NaN.
            obj = json.loads(
                text, object_pairs_hook=_object, parse_float=_finite, parse_constant=_finite
            )
            if not validator.is_valid(obj):
                raise InvalidOutput("Output violated the requested JSON Schema")
            return obj
        except (LookupError, ValueError, TypeError, RecursionError):
            raise InvalidOutput(
                "Model did not return a complete schema-valid JSON object."
            ) from None

    async def generate(
        self, prompt: str, schema: dict[str, Any], *, system: str = ""
    ) -> BrainReply:
        if not prompt.strip() or len(prompt) + len(system) > 100_000:
            raise ValueError("Empty or oversized inference request")
        validator = _validator(schema)
        instruction = (
            system
            + "\nReturn only one JSON object conforming exactly to this JSON Schema:\n"
            + json.dumps(schema, separators=(",", ":"), allow_nan=False)
        )
        started = time.monotonic()
        deadline = started + self.cfg.brain_deadline_s
        exclude, portable = set(), set()
        last = "No model configured."
        try:
            async with (
                asyncio.timeout_at(asyncio.get_running_loop().time() + self.cfg.brain_deadline_s),
                self.slots,
            ):
                for attempt in range(1, self.cfg.brain_attempts + 1):
                    try:
                        pool, i, model = await self._reserve(exclude, deadline)
                    except BrainUnavailable as err:
                        if attempt == 1:
                            raise
                        raise BrainUnavailable(f"{last} {err}") from None
                    route = (pool.name, i, model)
                    url, headers, body = self._request(
                        pool, i, model, prompt, instruction, schema, route not in portable
                    )
                    try:
                        r = await self.http.post(
                            url,
                            headers=headers,
                            json=body,
                            follow_redirects=False,
                            timeout=min(12, max(0.05, deadline - time.monotonic())),
                        )
                    except httpx.RequestError:
                        pool.until = max(
                            pool.until,
                            time.monotonic() + min(8, 2 ** (attempt - 1)) + random.random(),
                        )
                        last = "Provider connection unavailable."
                        continue
                    if r.is_success:
                        try:
                            obj = self._decode(pool.name, r, validator)
                        except InvalidOutput:
                            exclude.add(route)
                            last = "No schema-valid response."
                            continue
                        return BrainReply(
                            obj, pool.name, model, attempt, (time.monotonic() - started) * 1000
                        )
                    status = r.status_code
                    last = f"{pool.name} rejected the request (HTTP {status})."
                    # Some providers use HTTP 400 for credential/model errors as well.
                    error_code, reasons = None, set()
                    if status == 400:
                        try:
                            error = r.json()["error"]
                            error_code = error.get("code")
                            reasons = {
                                d.get("reason")
                                for d in error.get("details", [])
                                if isinstance(d, dict)
                            }
                        except (ValueError, TypeError, AttributeError, KeyError):
                            error_code = None
                    if status in {401, 403} or reasons & {"API_KEY_INVALID", "API_KEY_EXPIRED"}:
                        pool.disabled_keys.add(i)
                    elif status == 404 or error_code in ("model_not_found", "model_decommissioned"):
                        pool.missing.add((i, model))
                    elif status == 429 or status >= 500 or status == 408:
                        delay = _retry_after(r.headers.get("Retry-After"))
                        if delay is None:
                            delay = (
                                60 if status == 429 else min(8, 2 ** (attempt - 1))
                            ) + random.random()
                        pool.until = max(pool.until, time.monotonic() + delay)
                    elif status == 400 and route not in portable:
                        # Older models may not implement provider-side schema/JSON mode.
                        # Permit one portable retry; local validation is never weakened.
                        portable.add(route)
                    else:
                        exclude.add(route)
        except TimeoutError:
            raise BrainUnavailable("Inference deadline exceeded; abstain.") from None
        raise BrainUnavailable(last)
