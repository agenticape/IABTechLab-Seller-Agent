"""Serve the demo UI against the in-process fake seller, for browser checks.

No network and no real keys: the seller is the same httpx.MockTransport the
unit tests use, and run logs go to a temporary directory.

    uv run python tests/browser/fake_ui_server.py --port 8799
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[1]))

import buyer_demo  # noqa: E402
import demo_ui  # noqa: E402
from test_buyer_demo_ui import FakeKeys, fake_seller  # noqa: E402

# Fictional build identities so the build badge has something to show.
DEMO_BUILD = {
    "BUILD_UPSTREAM_MAIN_SHA": "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567",
    "BUILD_UPSTREAM_MAIN_DATE": "2026-12-15T09:12:00+00:00",
    "BUILD_HEAD_SHA": "89abcdef0123456789abcdef0123456789abcdef",
    "BUILD_BRANCH": "demo/buyer-demo",
}
SELLER_BUILD = {
    "upstream_main_sha": "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567",
    "upstream_main_date": "2026-12-15T09:12:00+00:00",
    "head_sha": "fedcba9876543210fedcba9876543210fedcba98",
    "branch": "sandbox/fly-deploy",
}


def seller(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/version":
        return httpx.Response(200, json=SELLER_BUILD)
    return fake_seller(request)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args()
    for name, value in DEMO_BUILD.items():
        os.environ.setdefault(name, value)

    buyer_demo.RUNS_DIR = Path(tempfile.mkdtemp(prefix="buyer-demo-browser-")) / "runs"
    settings = demo_ui.Settings(host="127.0.0.1", port=args.port, open_browser=False)
    app = demo_ui.DemoApp(
        settings,
        "http://seller.test",
        FakeKeys(("advertiser", "agency", "seat")),
        5.0,
        buyer_demo.run_scenarios,
        buyer_demo.SCENARIO_HELP,
        buyer_demo.SCENARIO_ORDER,
        transport=httpx.MockTransport(seller),
    )
    server = demo_ui.build_server(app)
    print(f"fake UI server on http://127.0.0.1:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
