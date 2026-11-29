import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

IRIMI = Path(sys.executable).parent / "irimi"
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


@pytest.fixture(autouse=True)
def clear_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def local_server_url(tmp_path: Path) -> Iterator[str]:
    server = subprocess.Popen(
        [IRIMI, "server", "--port", "0", "--database", tmp_path / "store.db"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert server.stdout is not None
    try:
        server_url = server.stdout.readline().strip()
        yield server_url
    finally:
        server.terminate()
        server.wait(timeout=10)
        server.stdout.close()


@pytest.fixture
def run_irimi() -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(
        server_url: str, *arguments: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [IRIMI, *arguments],
            env={**os.environ, "IRIMI_SERVER_URL": server_url},
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


@dataclass(frozen=True)
class Upstream:
    url: str
    requests: list[tuple[str, str]]


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    requests: list[tuple[str, str]] = []

    class CountingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._answer({"id": "ch_123", "amount": 4200})

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", "0")))
            self._answer({"id": "re_1", "status": "succeeded"})

        def _answer(self, document: dict[str, object]) -> None:
            requests.append((self.command, self.path))
            body = json.dumps(document).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *arguments: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CountingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("UPSTREAM_URL", url)
    try:
        yield Upstream(url, requests)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
