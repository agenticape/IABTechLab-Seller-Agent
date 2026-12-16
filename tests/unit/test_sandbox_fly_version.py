"""GET /version on the hosted sandbox (sandbox/fly_server.py).

Fictional SHAs only; no network.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sandbox"))

import fly_server  # noqa: E402

UPSTREAM = "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567"
HEAD = "89abcdef0123456789abcdef0123456789abcdef"
BUILD = {
    "BUILD_UPSTREAM_MAIN_SHA": UPSTREAM,
    "BUILD_UPSTREAM_MAIN_DATE": "2026-12-15T09:12:00Z",
    "BUILD_HEAD_SHA": HEAD,
    "BUILD_BRANCH": "sandbox/fly-deploy",
    "SELLER_API_KEY": "sk-not-a-real-key",
}


def _client(identity, app=None):
    inner = app or FastAPI()
    wrapped = fly_server.with_version_endpoint(inner, identity)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped), base_url="http://t")


def test_build_identity_from_env():
    assert fly_server.build_identity(BUILD) == {
        "upstream_main_sha": UPSTREAM,
        "upstream_main_date": "2026-12-15T09:12:00+00:00",
        "head_sha": HEAD,
        "branch": "sandbox/fly-deploy",
        "upstream_main_url": "https://github.com/IABTechLab/seller-agent/commit/" + UPSTREAM,
        "head_url": "https://github.com/agenticape/IABTechLab-Seller-Agent/commit/" + HEAD,
    }


def test_build_identity_nulls_unset_and_malformed_values():
    assert set(fly_server.build_identity({}).values()) == {None}
    hostile = {
        "BUILD_UPSTREAM_MAIN_SHA": "<script>",
        "BUILD_UPSTREAM_MAIN_DATE": "yesterday",
        "BUILD_HEAD_SHA": "javascript:alert(1)",
        "BUILD_BRANCH": "main; rm -rf /",
    }
    assert set(fly_server.build_identity(hostile).values()) == {None}


async def test_version_is_public_read_only_and_build_fields_only():
    identity = fly_server.build_identity(BUILD)
    async with _client(identity) as client:
        resp = await client.get("/version")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.json() == identity
        assert "sk-not-a-real-key" not in resp.text
        head = await client.head("/version")
        assert head.status_code == 200 and head.content == b""
        post = await client.post("/version", json={"head_sha": "0" * 40})
        assert post.status_code == 405 and post.headers["allow"] == "GET, HEAD"
        assert (await client.get("/version")).json() == identity


async def test_other_scopes_pass_through_untouched():
    seen = []

    async def inner(scope, receive, send):
        seen.append((scope["type"], scope.get("path")))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    wrapped = fly_server.with_version_endpoint(inner, fly_server.build_identity({}))
    await wrapped({"type": "lifespan"}, None, None)
    async with _client(fly_server.build_identity({}), inner) as client:
        assert (await client.get("/health")).status_code == 204
        assert (await client.get("/version/extra")).status_code == 204
        assert (await client.get("/version")).json()["head_sha"] is None
    assert seen == [("lifespan", None), ("http", "/health"), ("http", "/version/extra")]
