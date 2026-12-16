"""Event emission, key redaction and the --ui / --serve guardrails.

Everything runs against an in-process fake seller (httpx.MockTransport) with
fictional data. No network.
"""

from __future__ import annotations

import base64
import http.client
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import buyer_demo  # noqa: E402
import demo_ui  # noqa: E402

SECRET = "sk-test-NOT-A-REAL-KEY-0123456789"


def money(v):
    return {"amount_micros": int(v * 1_000_000), "currency": "USD"}


def fake_seller(request: httpx.Request) -> httpx.Response:
    """Answers like the sandbox seller; echoes the key back to test redaction."""
    key = request.headers.get("X-Api-Key")
    path = request.url.path
    if request.method == "POST" and key is None:
        return httpx.Response(401, json={"detail": {"error": "authentication_required"}})
    if path == "/approvals":
        return httpx.Response(401, json={"detail": "Authentication required"})
    body = json.loads(request.content or b"{}")
    if path == "/api/v1/quotes":
        imps = body["impressions"]
        cpm = 44.20 if imps > 1_000_000 else 11.90
        return httpx.Response(
            200,
            json={
                "quote": {
                    "quote_id": f"qt-{imps}",
                    "buyer_tier": "advertiser",
                    "product": {"product_id": body["product_id"], "name": "Fictional"},
                    "pricing": {
                        "base_cpm": money(cpm / 0.85),
                        "final_cpm": money(cpm),
                        "tier_discount_pct": 15.0,
                    },
                    "terms": {"impressions": imps},
                    "debug_echo": f"key was {key}",
                }
            },
        )
    if path == "/api/v1/deals":
        if body["quote_id"] == "qt-8000000":
            return httpx.Response(
                202,
                json={
                    "status": "pending_approval",
                    "quote_id": body["quote_id"],
                    "approval_id": "appr-1",
                },
            )
        return httpx.Response(
            200,
            json={
                "deal": {
                    "deal_id": "DEMO-TEST1",
                    "status": "booked",
                    "pricing": {"final_cpm": money(11.90)},
                    "openrtb_params": {
                        "id": "DEMO-TEST1",
                        "bidfloor": money(11.90),
                        "at": 3,
                        "wseat": ["seat-sandbox-dsp-001"],
                        "wadomain": ["sandbox-outdoor.example"],
                    },
                }
            },
        )
    return httpx.Response(200, json={})


class FakeKeys(buyer_demo.Keys):
    def __init__(self, tiers=("advertiser",)):
        super().__init__()
        for tier in tiers:
            self.by_tier[tier] = SECRET
        self.source = "env"


def run_booking(listeners, keep_going=False, transport=None):
    return buyer_demo.run_scenarios(
        "http://seller.test",
        ["booking", "anon-write"],
        FakeKeys(),
        5.0,
        listeners=listeners,
        transport=transport or httpx.MockTransport(fake_seller),
        keep_going=keep_going,
    )


@pytest.fixture(autouse=True)
def tmp_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(buyer_demo, "RUNS_DIR", tmp_path / "runs")
    return tmp_path / "runs"


# ---------------------------------------------------------------------------
# Event emission
# ---------------------------------------------------------------------------


def test_every_call_is_a_start_end_pair_with_captions(tmp_runs):
    events: list[dict] = []
    run_booking([events.append])

    kinds = [e["type"] for e in events]
    assert kinds[0] == "run_start" and kinds[-1] == "run_end"
    starts = [e for e in events if e["type"] == "call_start"]
    ends = [e for e in events if e["type"] == "call_end"]
    assert [e["seq"] for e in starts] == [e["seq"] for e in ends] == list(range(1, len(starts) + 1))
    assert all(e["say"] for e in starts)
    assert all(e["reply"] and e["tone"] for e in ends)

    replies = {e["seq"]: (e["reply"], e["tone"]) for e in ends}
    assert replies[1] == (
        "$11.90 CPM, 15% advertiser discount off $14.00 list. Quote qt-200000.",
        "ok",
    )
    assert replies[2] == ("Booked: DEMO-TEST1 at $11.90 CPM. Ready to target.", "ok")
    assert replies[4] == ("Held for approval: $353,600 is over the $250k gate.", "pending")
    assert replies[5] == ("401: no key, no write.", "refused")
    assert "Book quote qt-8000000" in starts[3]["say"]
    assert "Apr 2027" in starts[0]["say"]
    assert sorted(tmp_runs.iterdir())  # md + json still written


def test_booking_emits_deal_and_approval_cards():
    events: list[dict] = []
    run_booking([events.append])

    cards = {e["kind"]: e for e in events if e["type"] == "card"}
    deal = cards["deal"]["fields"]
    assert deal == {
        "deal_id": "DEMO-TEST1",
        "status": "booked",
        "final_cpm": "$11.90",
        "bidfloor": "$11.90",
        "at": 3,
        "wseat": ["seat-sandbox-dsp-001"],
        "wadomain": ["sandbox-outdoor.example"],
    }
    approval = cards["approval"]["fields"]
    assert approval["approval_id"] == "appr-1"
    assert approval["gross"] == "$353,600"


def test_cli_printer_lines_are_unchanged(capsys):
    run_booking([buyer_demo.cli_printer])
    out = capsys.readouterr().out
    assert "Buyer demo against http://seller.test" in out
    assert "\n=== booking: Small deal under $250k, then one over (leave 202 pending) ===" in out
    assert "  [200] POST /api/v1/quotes as advertiser  (" in out
    assert "         http=202, status=pending_approval, approval_id=appr-1" in out
    assert "  [NOTE] Large booking held: HTTP 202" in out
    assert "\nWrote " in out
    assert "say" not in out and "tone" not in out


def test_missing_key_skips_the_scenario_only_with_keep_going():
    keys = FakeKeys(tiers=())
    events: list[dict] = []
    with pytest.raises(SystemExit):
        buyer_demo.run_scenarios(
            "http://seller.test",
            ["booking"],
            keys,
            5.0,
            listeners=[events.append],
            transport=httpx.MockTransport(fake_seller),
        )
    events.clear()
    buyer_demo.run_scenarios(
        "http://seller.test",
        ["booking", "anon-write"],
        keys,
        5.0,
        listeners=[events.append],
        transport=httpx.MockTransport(fake_seller),
        keep_going=True,
    )
    assert any(e["type"] == "finding" and "skipped" in e["text"] for e in events)
    assert events[-1]["type"] == "run_end"


def test_client_refuses_approval_decisions():
    rec = buyer_demo.Recorder([], listeners=[])
    client = buyer_demo.SellerClient(
        "http://seller.test", FakeKeys(), rec, 5.0, transport=httpx.MockTransport(fake_seller)
    )
    with pytest.raises(ValueError):
        client.call("POST", "/approvals/appr-1/decide", body={"decision": "approve"})
    assert client.call("GET", "/approvals").status_code == 401


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_keys_never_reach_events_or_logs(tmp_runs):
    events: list[dict] = []
    run_booking([events.append])

    text = json.dumps(events)
    assert SECRET not in text
    starts = [e for e in events if e["type"] == "call_start" and e["request_headers"]]
    assert starts and all(e["request_headers"] == {"X-Api-Key": "***REDACTED***"} for e in starts)
    assert "key was ***REDACTED***" in text
    for path in tmp_runs.iterdir():
        assert SECRET not in path.read_text(encoding="utf-8")


def test_redact_handles_header_names_and_embedded_values():
    out = buyer_demo.redact(
        {"Authorization": "Bearer x", "x-api-key": "y", "nested": [f"pre {SECRET} post"]},
        [SECRET],
    )
    assert out == {
        "Authorization": "***REDACTED***",
        "x-api-key": "***REDACTED***",
        "nested": ["pre ***REDACTED*** post"],
    }


def test_scrubber_and_browser_safe_strip_what_redact_missed():
    scrub = demo_ui.Scrubber([SECRET])
    assert SECRET not in scrub.dumps({"weird": {"k": SECRET * 2}})
    safe = demo_ui.browser_safe(
        {"type": "run_start", "key_source": "KEYS_FILE (C:/Users/someone/keys.json)"}
    )
    assert safe["key_source"] == "KEYS_FILE"
    safe = demo_ui.browser_safe(
        {"type": "run_end", "md_path": "/home/x/runs/a.md", "json_path": "/home/x/runs/a.json"}
    )
    assert safe["md_path"] == "runs/a.md"


# ---------------------------------------------------------------------------
# Web server guardrails
# ---------------------------------------------------------------------------


class Server:
    def __init__(self, settings: demo_ui.Settings, run=None, keys=None, seller=fake_seller):
        settings.port = 0
        self.app = demo_ui.DemoApp(
            settings,
            "http://seller.test",
            keys or FakeKeys(),
            5.0,
            run or buyer_demo.run_scenarios,
            buyer_demo.SCENARIO_HELP,
            buyer_demo.SCENARIO_ORDER,
            transport=httpx.MockTransport(seller),
        )
        self.httpd = demo_ui.build_server(self.app)
        settings.port = self.httpd.server_address[1]
        self.httpd.RequestHandlerClass = demo_ui.make_handler(self.app)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = settings.port

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        hdrs = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
            hdrs.setdefault("X-Demo-Client", "1")
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read().decode()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_run_stream_is_redacted_and_ends(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        status, _, body = srv.request("POST", "/api/runs", {"scenario": "booking", "pace": 0})
        assert status == 202
        url = json.loads(body)["events_url"]
        status, headers, stream = srv.request("GET", url)
        assert status == 200 and headers["Content-Type"].startswith("text/event-stream")
        assert SECRET not in stream
        assert '"type": "run_end"' in stream and "stream_end" in stream
        assert "Held for approval" in stream
        assert "Access-Control-Allow-Origin" not in headers
    finally:
        srv.close()


def test_only_fixed_scenarios_and_same_origin_json(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        assert srv.request("POST", "/api/runs", {"scenario": "rm -rf"})[0] == 400
        assert (
            srv.request(
                "POST", "/api/runs", {"scenario": "booking"}, {"Origin": "https://evil.example"}
            )[0]
            == 403
        )
        assert (
            srv.request("POST", "/api/runs", {"scenario": "booking"}, {"X-Demo-Client": "0"})[0]
            == 415
        )
    finally:
        srv.close()


def test_rate_limit_per_ip(tmp_runs, monkeypatch):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append(1)

    srv = Server(demo_ui.Settings(hosted=True, rate_limit_runs=2, trust_proxy=True), run=fake_run)
    try:
        ip_a = {"Fly-Client-IP": "203.0.113.5"}
        ip_b = {"Fly-Client-IP": "203.0.113.6"}
        assert srv.request("POST", "/api/runs", {"scenario": "pricing"}, ip_a)[0] == 202
        assert srv.request("POST", "/api/runs", {"scenario": "pricing"}, ip_a)[0] == 202
        status, headers, body = srv.request("POST", "/api/runs", {"scenario": "pricing"}, ip_a)
        assert status == 429 and int(headers["Retry-After"]) > 0
        assert json.loads(body)["error"] == "rate_limited"
        assert srv.request("POST", "/api/runs", {"scenario": "pricing"}, ip_b)[0] == 202
    finally:
        srv.close()


def test_rate_limiter_window_slides():
    limiter = demo_ui.RateLimiter(limit=1, window=600)
    assert limiter.check("a", now=1000) == 0
    assert limiter.check("a", now=1100) > 0
    assert limiter.check("a", now=1601) == 0


def test_runs_queue_one_at_a_time(tmp_runs):
    gate = threading.Event()
    active = []

    def slow_run(*args, listeners, **kwargs):
        active.append(1)
        assert len(active) == 1
        gate.wait(5)
        active.pop()

    srv = Server(demo_ui.Settings(hosted=True, max_concurrent_runs=1), run=slow_run)
    try:
        first = srv.app.submit("pricing", 0, "a")
        second = srv.app.submit("pricing", 0, "b")
        time.sleep(0.2)
        events = [json.loads(t) for _, t in second.log.read_after(0, 0.1)[0]]
        assert [e["position"] for e in events if e["type"] == "run_queued"][-1] == 1
        assert second.state == "queued" and first.state == "running"
        gate.set()
        deadline = time.time() + 5
        while second.state != "done" and time.time() < deadline:
            time.sleep(0.05)
        assert second.state == "done"
    finally:
        gate.set()
        srv.close()


def test_password_gate_and_open_health(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True, password="s3cret-demo"))
    try:
        assert srv.request("GET", "/health")[0] == 200
        status, headers, _ = srv.request("GET", "/")
        assert status == 401 and "Basic" in headers["WWW-Authenticate"]
        good = "Basic " + base64.b64encode(b"viewer:s3cret-demo").decode()
        bad = "Basic " + base64.b64encode(b"viewer:nope").decode()
        assert srv.request("GET", "/", headers={"Authorization": bad})[0] == 401
        assert srv.request("GET", "/", headers={"Authorization": good})[0] == 200
    finally:
        srv.close()


def test_local_mode_rejects_foreign_host_header(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=False))
    try:
        assert srv.request("GET", "/api/config")[0] == 200
        assert srv.request("GET", "/api/config", headers={"Host": "evil.example"})[0] == 421
    finally:
        srv.close()


def test_config_exposes_key_presence_not_values(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        status, _, body = srv.request("GET", "/api/config")
        assert status == 200 and SECRET not in body
        assert json.loads(body)["keys"] == {"advertiser": True, "agency": False, "seat": False}
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# Static assets and offline page
# ---------------------------------------------------------------------------


def test_vendored_three_is_served_as_javascript(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        status, headers, body = srv.request("GET", "/static/three.module.min.js")
        assert status == 200
        assert headers["Content-Type"].startswith("text/javascript")
        assert body.startswith("/**\n * @license") and "SPDX-License-Identifier: MIT" in body[:200]
        assert srv.request("GET", "/static/../demo_ui.py")[0] == 404
        assert srv.request("GET", "/static/keys.json")[0] == 404
    finally:
        srv.close()


def test_static_files_need_the_password_too(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True, password="s3cret-demo"))
    try:
        assert srv.request("GET", "/static/three.module.min.js")[0] == 401
    finally:
        srv.close()


def test_page_references_no_external_urls():
    import re

    root = Path(__file__).resolve().parents[1]
    for name in ("ui.html", "static/voxel_scene.js"):
        path = root / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"(?i)\b(?:https?:)?//[a-z0-9.-]+\.[a-z]{2,}", text), name
        assert not re.search(r"(?i)\b(?:src|href)\s*=\s*[\"']?(?:https?:|//)", text), name


def test_voxel_scene_is_served_and_imports_only_vendored_three(tmp_runs):
    import re

    srv = Server(demo_ui.Settings(hosted=True))
    try:
        status, headers, body = srv.request("GET", "/static/voxel_scene.js")
        assert status == 200
        assert headers["Content-Type"].startswith("text/javascript")
        imports = re.findall(r"""^\s*import\b[^;]*?from\s+["']([^"']+)["']""", body, re.M)
        assert imports == ["./three.module.min.js"]
        page = srv.request("GET", "/")[2]
        assert 'import("/static/voxel_scene.js")' in page
        assert "buyerDemoView" in page and "webglAvailable" in page
    finally:
        srv.close()


def test_server_runs_at_full_speed_by_default(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        config = json.loads(srv.request("GET", "/api/config")[2])
        assert config["pace"]["default"] == 0
        status, _, body = srv.request("POST", "/api/runs", {"scenario": "booking"})
        assert status == 202
        run = srv.app.get(json.loads(body)["run_id"])
        assert run.pace == 0
        assert demo_ui._clamp_pace("nonsense") == 0
        assert demo_ui._clamp_pace(99) == demo_ui.PACE_MAX
        assert srv.request("POST", f"/api/runs/{run.run_id}/pace", {"pace": 1.5})[0] == 200
        assert run.pace == 1.5
    finally:
        srv.close()


UPSTREAM_SHA = "06cd117" + "a" * 33
HEAD_SHA = "52965c9" + "b" * 33
BUILD_VARS = {
    "BUILD_UPSTREAM_MAIN_SHA": UPSTREAM_SHA,
    "BUILD_UPSTREAM_MAIN_DATE": "2026-12-15T09:12:00+00:00",
    "BUILD_HEAD_SHA": HEAD_SHA,
    "BUILD_BRANCH": "demo/buyer-demo",
}


@pytest.fixture
def no_build_env(monkeypatch):
    for name in demo_ui.BUILD_ENV.values():
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_version_is_open_and_reports_build_env(tmp_runs, no_build_env):
    for name, value in BUILD_VARS.items():
        no_build_env.setenv(name, value)
    srv = Server(demo_ui.Settings(hosted=True, password="s3cret-demo"))
    try:
        status, _, body = srv.request("GET", "/version")
        assert status == 200
        assert json.loads(body) == {
            "upstream_main_sha": UPSTREAM_SHA,
            "upstream_main_date": "2026-12-15T09:12:00+00:00",
            "head_sha": HEAD_SHA,
            "branch": "demo/buyer-demo",
            "upstream_main_url": "https://github.com/IABTechLab/seller-agent/commit/"
            + UPSTREAM_SHA,
            "head_url": "https://github.com/agenticape/IABTechLab-Seller-Agent/commit/" + HEAD_SHA,
        }
        assert SECRET not in body and "s3cret-demo" not in body
        assert srv.request("GET", "/api/seller-version")[0] == 401
    finally:
        srv.close()


def test_version_without_env_or_with_bad_values_is_null(tmp_runs, no_build_env):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        assert set(json.loads(srv.request("GET", "/version")[2]).values()) == {None}
    finally:
        srv.close()
    no_build_env.setenv("BUILD_UPSTREAM_MAIN_SHA", "<script>alert(1)</script>")
    no_build_env.setenv("BUILD_UPSTREAM_MAIN_DATE", "yesterday")
    no_build_env.setenv("BUILD_HEAD_SHA", "javascript:alert(1)")
    no_build_env.setenv("BUILD_BRANCH", "main; rm -rf /")
    assert set(demo_ui.build_identity_from_env().values()) == {None}
    no_build_env.setenv("BUILD_UPSTREAM_MAIN_DATE", "2026-12-15T09:12:00Z")
    assert demo_ui.build_identity_from_env()["upstream_main_date"] == "2026-12-15T09:12:00+00:00"


def seller_with_version(payload, status=200, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            if seen is not None:
                seen.append(request)
            if isinstance(payload, Exception):
                raise payload
            return httpx.Response(status, json=payload)
        return fake_seller(request)

    return handler


def test_seller_version_is_fetched_without_keys_and_cached(tmp_runs, no_build_env):
    seen = []
    reply = {key.lower().replace("build_", ""): value for key, value in BUILD_VARS.items()}
    reply["branch"] = "fly-deploy"
    srv = Server(demo_ui.Settings(hosted=True), seller=seller_with_version(reply, seen=seen))
    try:
        for _ in range(2):
            status, _, body = srv.request("GET", "/api/seller-version")
            assert status == 200
        data = json.loads(body)
        assert data["seller_url"] == "http://seller.test"
        assert data["version"]["upstream_main_sha"] == UPSTREAM_SHA
        assert data["version"]["head_sha"] == HEAD_SHA
        assert data["version"]["branch"] == "fly-deploy"
        assert data["version"]["head_url"].endswith("/commit/" + HEAD_SHA)
        assert len(seen) == 1
        assert "x-api-key" not in seen[0].headers and "authorization" not in seen[0].headers
        assert SECRET not in body
    finally:
        srv.close()


@pytest.mark.parametrize(
    "payload,status",
    [
        ({"detail": "Not Found"}, 404),
        ({}, 200),
        (["not", "an", "object"], 200),
        (httpx.ConnectError("seller down"), 200),
    ],
)
def test_seller_version_unknown_when_missing_or_failing(tmp_runs, no_build_env, payload, status):
    srv = Server(demo_ui.Settings(hosted=True), seller=seller_with_version(payload, status))
    try:
        status_code, _, body = srv.request("GET", "/api/seller-version")
        assert status_code == 200
        assert json.loads(body)["version"] is None
    finally:
        srv.close()


def test_seller_version_keeps_only_validated_build_fields(tmp_runs, no_build_env):
    hostile = {
        "upstream_main_sha": UPSTREAM_SHA,
        "upstream_main_date": "<img src=x onerror=alert(1)>",
        "head_sha": "javascript:alert(1)",
        "branch": "<b>x</b>",
        "upstream_main_url": "javascript:alert(1)",
        "head_url": "https://evil.example/",
        "api_key": SECRET,
    }
    srv = Server(demo_ui.Settings(hosted=True), seller=seller_with_version(hostile))
    try:
        body = srv.request("GET", "/api/seller-version")[2]
        version = json.loads(body)["version"]
        assert version == {
            "upstream_main_sha": UPSTREAM_SHA,
            "upstream_main_date": None,
            "head_sha": None,
            "branch": None,
            "upstream_main_url": "https://github.com/IABTechLab/seller-agent/commit/"
            + UPSTREAM_SHA,
            "head_url": None,
        }
        assert SECRET not in body and "evil" not in body and "javascript" not in body
    finally:
        srv.close()


def test_page_has_build_badge_reading_version_endpoints(tmp_runs):
    srv = Server(demo_ui.Settings(hosted=True))
    try:
        page = srv.request("GET", "/")[2]
        assert 'id="build-badge"' in page and 'id="bb-demo"' in page and 'id="bb-seller"' in page
        assert 'fetchJson("/version")' in page and 'fetchJson("/api/seller-version")' in page
        assert '"Australia/Sydney"' in page
        assert (
            ".innerHTML"
            not in page[page.index("function commitLink") : page.index("function placeBadge")]
        )
    finally:
        srv.close()


@pytest.mark.parametrize(
    "raw,theme",
    [
        (None, "christmas"),
        ("christmas", "christmas"),
        ("none", "none"),
        ("OFF", "none"),
        ("halloween", "none"),
    ],
)
def test_demo_theme_env_switch(monkeypatch, raw, theme):
    if raw is None:
        monkeypatch.delenv("DEMO_THEME", raising=False)
    else:
        monkeypatch.setenv("DEMO_THEME", raw)
    assert demo_ui.settings_from_env(True, "0.0.0.0", 8080, False).theme == theme


@pytest.mark.parametrize("theme", ["christmas", "none"])
def test_page_carries_the_theme(tmp_runs, theme):
    srv = Server(demo_ui.Settings(hosted=True, theme=theme))
    try:
        page = srv.request("GET", "/")[2]
        assert f'<html lang="en" data-theme="{theme}">' in page
        assert json.loads(srv.request("GET", "/api/config")[2])["theme"] == theme
        assert page.count('class="xmas-only santa-hat"') == 2 and 'id="snow2d"' in page
        assert 'get("theme")' in page and "theme: THEME" in page
        assert "REDUCED_MOTION) return" in page
        script = srv.request("GET", "/static/voxel_scene.js")[2]
        assert "function makeSantaHat" in script and "function makeSnow" in script
        assert "if (snow && !reducedMotion)" in script
    finally:
        srv.close()


def test_snow_overlay_never_takes_clicks():
    page = (Path(__file__).resolve().parents[1] / "ui.html").read_text(encoding="utf-8")
    rule = page[page.index("body.mode-2d #snow2d {") :]
    assert "pointer-events: none" in rule[: rule.index("}")]
