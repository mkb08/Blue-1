import asyncio
import json
import time
from collections import Counter
from email.utils import formatdate

import httpx
import pytest

from brain_router import BrainUnavailable, CognitiveBrainRouter, _retry_after
from config import Settings

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"p": {"type": "number", "minimum": 0, "maximum": 1}},
    "required": ["p"],
}


def gem(text='{"p":0.7}', reason="STOP"):
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [{"thought": True, "text": "not the answer"}, {"text": text}]
                    },
                    "finishReason": reason,
                }
            ]
        },
    )


def chat(text='{"p":0.8}'):
    return httpx.Response(
        200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
    )


async def test_primary_and_healthy_key_rotation():
    keys = []

    def handle(r):
        assert r.url.host == "generativelanguage.googleapis.com" and "?" not in str(r.url)
        b = json.loads(r.content)
        assert b["generationConfig"]["responseJsonSchema"] == SCHEMA
        keys.append(r.headers["x-goog-api-key"])
        return gem()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
        router = CognitiveBrainRouter(Settings(gemini_api_keys="test-a,test-b"), http=h)
        rs = await asyncio.gather(*(router.generate("features", SCHEMA) for _ in range(4)))
        assert all(r.provider == "gemini" and r.attempts == 1 and r.data == {"p": 0.7} for r in rs)
    assert keys == ["test-a", "test-b", "test-a", "test-b"]


async def test_project_cooldown_uses_other_provider_not_another_gemini_key():
    hits = []

    def handle(r):
        hits.append(r.url.host)
        if r.url.host.startswith("generative"):
            return httpx.Response(429, headers={"retry-after": "120"})
        assert r.url.host == "api.groq.com" and r.headers["authorization"] == "Bearer test-groq"
        return chat()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
        router = CognitiveBrainRouter(
            Settings(gemini_api_keys="test-a,test-b", groq_api_keys="test-groq"), http=h
        )
        assert (await router.generate("x", SCHEMA)).attempts == 2
        assert (await router.generate("x", SCHEMA)).provider == "groq"
    assert Counter(hits) == {"generativelanguage.googleapis.com": 1, "api.groq.com": 2}
    assert 25 < _retry_after(formatdate(time.time() + 30, usegmt=True)) <= 30


async def test_revoked_key_missing_model_and_nim_failover():
    def handle(r):
        if r.url.host.startswith("generative"):
            if r.headers["x-goog-api-key"] == "rejected-test":
                return httpx.Response(401)
            assert "missing-model" in r.url.path
            return httpx.Response(404)
        assert (
            r.url.host == "integrate.api.nvidia.com"
            and r.headers["authorization"] == "Bearer n-test"
        )
        assert json.loads(r.content)["response_format"] == {"type": "json_object"}
        return chat()

    cfg = Settings(
        gemini_models="missing-model",
        gemini_api_keys="rejected-test,ok-test",
        nvidia_api_keys="n-test",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
        router = CognitiveBrainRouter(cfg, http=h)
        r = await router.generate("x", SCHEMA)
        assert (r.attempts, r.provider) == (3, "nvidia")
        assert (await router.generate("y", SCHEMA)).attempts == 1


async def test_model_fallback_and_portable_schema_validation():
    calls = []

    def handle(r):
        calls.append(r.url.path)
        if "retired" in r.url.path:
            return httpx.Response(404)
        if "responseJsonSchema" in json.loads(r.content)["generationConfig"]:
            return httpx.Response(400)
        return gem()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
        router = CognitiveBrainRouter(
            Settings(gemini_api_keys="test-a", gemini_models="retired,thinking-model"), http=h
        )
        reply = await router.generate("x", SCHEMA)
        assert reply.attempts == 3 and reply.model == "thinking-model"


@pytest.mark.parametrize(
    "text",
    [
        '{"p":"0.2"}',
        '{"p":1.1}',
        '{"p":0,"extra":true}',
        "{}",
        '{"p":0,"p":1}',
        '```json\n{"p":0}\n```',
        '{"p":NaN}',
        '{"p":1e1000}',
        "[]",
    ],
)
async def test_no_invalid_json_returned(text):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: gem(text))) as h:
        router = CognitiveBrainRouter(Settings(gemini_api_keys="test-a"), http=h)
        with pytest.raises(BrainUnavailable):
            await router.generate("x", SCHEMA)


async def test_bad_schema_no_keys_and_incomplete_candidates():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: gem(reason="MAX_TOKENS"))
    ) as h:
        router = CognitiveBrainRouter(Settings(gemini_api_keys="test-a"), http=h)
        with pytest.raises(BrainUnavailable):
            await router.generate("x", SCHEMA)
        for schema in [
            {"type": "object"},
            SCHEMA | {"properties": {"p": {"$ref": "https://elsewhere.invalid/s"}}},
        ]:
            with pytest.raises(ValueError):
                await router.generate("x", schema)
        with pytest.raises(BrainUnavailable):
            await CognitiveBrainRouter(Settings(), http=h).generate("x", SCHEMA)


async def test_concurrent_calls_obey_global_rpm_and_deadline():
    calls = 0

    async def handle(r):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.015)
        return gem()

    cfg = Settings(
        gemini_api_keys="a-test,b-test", brain_concurrency=2, brain_rpm=2, brain_deadline_s=0.4
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as h:
        router = CognitiveBrainRouter(cfg, http=h)
        results = await asyncio.gather(
            *(router.generate("x", SCHEMA) for _ in range(6)), return_exceptions=True
        )
        assert calls == 2 and sum(isinstance(r, BrainUnavailable) for r in results) == 4

    async def slow(r):
        await asyncio.sleep(1)
        return gem()

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as h:
        router = CognitiveBrainRouter(
            Settings(gemini_api_keys="a-test", brain_deadline_s=0.05), http=h
        )
        with pytest.raises(BrainUnavailable, match="deadline"):
            await router.generate("x", SCHEMA)
