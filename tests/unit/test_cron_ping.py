import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/cron_ping.py"


def run(code: str, **env: str) -> int:
    base = {k: v for k, v in os.environ.items() if not k.startswith("HC_")}
    command = [sys.executable, str(SCRIPT), "my-job", sys.executable, "-c", code]
    return subprocess.run(command, env=base | env, check=False).returncode


@pytest.mark.parametrize("status", [0, 3])
def test_reports_exit_status(status: int) -> None:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            paths.append(self.path)
            self.send_response(200)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert run(f"raise SystemExit({status})", HC_PING_KEY="key", HC_PING_URL=url) == status
    finally:
        server.shutdown()
    assert paths == [f"/key/my-job/{status}"]


def test_job_runs_without_a_key() -> None:
    assert run("raise SystemExit(4)") == 4
