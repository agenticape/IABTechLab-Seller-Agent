"""Hosted (Fly.io) entry point for the mock-only seller sandbox.

Runs inside the container built from infra/fly/Dockerfile (via
infra/fly/entrypoint.sh, which drops root). Usage:

    python sandbox/fly_server.py            # serve (default)
    python sandbox/fly_server.py rekey      # revoke + re-mint the sandbox keys
    python sandbox/fly_server.py check      # print the effective mock-only config

It also answers ``GET /version`` (public, read-only) with the build identity
from the BUILD_* build args; see docs/deploy-fly.md.

On every boot it loads sandbox/.env.fly with the same pinning rules as the
local sandbox, refuses to start unless the config is mock-only, and mints the
operator + fictional buyer keys into $DATA_DIR/keys.json if they are missing
or no longer valid. Only key ids are ever logged, never the secrets.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import sandbox_env

FLY_ENV = sandbox_env.SANDBOX_DIR / ".env.fly"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
KEYS_FILE = DATA_DIR / "keys.json"

# SELLER_AGENT_URL is the one pinned key the deployment may set itself
# (fly.toml [env]); mock_only_violations(public_seller_url=True) still
# requires it to be https.
PINNED_KEYS = sandbox_env.PINNED_KEYS - {"SELLER_AGENT_URL"}


# Same variable names and JSON shape as the buyer demo's GET /version
# (examples/buyer-demo/demo_ui.py on the demo branch).
BUILD_ENV = {
    "upstream_main_sha": "BUILD_UPSTREAM_MAIN_SHA",
    "upstream_main_date": "BUILD_UPSTREAM_MAIN_DATE",
    "head_sha": "BUILD_HEAD_SHA",
    "branch": "BUILD_BRANCH",
}
UPSTREAM_COMMIT_URL = "https://github.com/IABTechLab/seller-agent/commit/"
FORK_COMMIT_URL = "https://github.com/agenticape/IABTechLab-Seller-Agent/commit/"
_SHA_RE = re.compile(r"[0-9a-f]{7,40}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,100}")


def log(msg: str) -> None:
    print(f"[fly-sandbox] {msg}", flush=True)


def load_fly_env() -> None:
    """Pinned keys always come from .env.fly; other keys there are defaults."""
    os.chdir(sandbox_env.REPO_ROOT)
    values = sandbox_env._parse_env_file(FLY_ENV)
    for key, value in values.items():
        if key in PINNED_KEYS or not os.environ.get(key):
            os.environ[key] = value
    for key in PINNED_KEYS - values.keys():
        os.environ[key] = ""


def assert_mock_only() -> None:
    problems = sandbox_env.mock_only_violations(public_seller_url=True)
    if problems:
        log("REFUSING TO START: the hosted sandbox config is not mock-only:")
        for p in problems:
            log(f"  - {p}")
        log(f"Fix {FLY_ENV.relative_to(sandbox_env.REPO_ROOT)} or fly.toml [env].")
        raise SystemExit(2)


def ensure_keys(force: bool) -> None:
    import mint_keys

    public_url = os.environ["SELLER_AGENT_URL"].rstrip("/")
    data, minted = asyncio.run(mint_keys._mint(force, keys_file=KEYS_FILE, base_url=public_url))
    if minted:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = KEYS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(KEYS_FILE)
    log(f"{'Minted new' if minted else 'Reusing existing'} sandbox API keys in {KEYS_FILE}")
    log(f"  operator          key_id={data['operator']['key_id']}")
    for tier, b in data["buyers"].items():
        log(f"  buyer ({tier:<10}) key_id={b['key_id']}")
    log(f"  secrets are only in that file. Operator: fly ssh console -C 'cat {KEYS_FILE}'")


def _clean_sha(value: Any) -> Optional[str]:
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if _SHA_RE.fullmatch(text) else None


def _clean_date(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def _clean_branch(value: Any) -> Optional[str]:
    text = value.strip() if isinstance(value, str) else ""
    return text if _BRANCH_RE.fullmatch(text) else None


def build_identity(env: Mapping[str, str] = os.environ) -> dict[str, Optional[str]]:
    """Validated build fields plus commit links; ``None`` for anything unset or malformed."""
    upstream = _clean_sha(env.get(BUILD_ENV["upstream_main_sha"]))
    head = _clean_sha(env.get(BUILD_ENV["head_sha"]))
    return {
        "upstream_main_sha": upstream,
        "upstream_main_date": _clean_date(env.get(BUILD_ENV["upstream_main_date"])),
        "head_sha": head,
        "branch": _clean_branch(env.get(BUILD_ENV["branch"])),
        "upstream_main_url": UPSTREAM_COMMIT_URL + upstream if upstream else None,
        "head_url": FORK_COMMIT_URL + head if head else None,
    }


def with_version_endpoint(app: Any, identity: Mapping[str, Optional[str]]) -> Any:
    """ASGI wrapper that answers ``GET /version`` and passes everything else to ``app``.

    Lives here rather than in src/ so the hosted sandbox gets it without
    changing the reference seller's routes.
    """
    body = json.dumps(dict(identity)).encode()

    async def wrapped(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] != "/version":
            await app(scope, receive, send)
            return
        if scope["method"] not in ("GET", "HEAD"):
            status, payload = 405, b'{"error": "method_not_allowed"}'
            extra = [(b"allow", b"GET, HEAD")]
        else:
            status, payload, extra = 200, body, []
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
            *extra,
        ]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send(
            {"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else payload}
        )

    return wrapped


def serve() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", "8080"))
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
    from ad_seller.interfaces.api.main import app

    identity = build_identity()
    log(
        f"Serving mock-only seller on 0.0.0.0:{port}; agent card advertises "
        f"{os.environ['SELLER_AGENT_URL']}; catalog {os.environ['CSV_DATA_DIR']}"
    )
    log(
        f"Build: upstream main {identity['upstream_main_sha'] or 'unknown'}, "
        f"head {identity['head_sha'] or 'unknown'} ({identity['branch'] or 'unknown'})"
    )
    uvicorn.run(
        with_version_endpoint(app, identity),
        host="0.0.0.0",
        port=port,
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level="info",
    )
    # Same reason as sandbox/run_server.py: straggling CrewAI/chromadb atexit
    # handlers otherwise outlive Fly's kill_timeout on every stop/deploy.
    log("Server stopped.")
    sys.stderr.flush()
    os._exit(0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "rekey", "check"])
    args = parser.parse_args()

    load_fly_env()
    assert_mock_only()

    if args.command == "check":
        from ad_seller.config.settings import Settings

        s = Settings()
        log("mock-only guard passed")
        for field in (
            "seller_agent_url",
            "ad_server_type",
            "csv_data_dir",
            "storage_type",
            "database_url",
            "ssp_connectors",
            "deal_sync_connectors",
            "opendirect_base_url",
            "agent_registry_enabled",
        ):
            log(f"  {field.upper()}={getattr(s, field)!r}")
        log(f"  ANTHROPIC_API_KEY {'set' if s.anthropic_api_key else 'not set'}")
        return

    ensure_keys(force=args.command == "rekey")
    if args.command == "serve":
        serve()


if __name__ == "__main__":
    main()
