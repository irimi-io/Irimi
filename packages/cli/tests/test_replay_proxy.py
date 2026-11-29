import json
import os
import shutil
import ssl
import subprocess
import sys
import textwrap
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

APP = """
import os
import ssl
import urllib.error
import urllib.request

import httpx2
import irimi

irimi.init()
UPSTREAM = os.environ["UPSTREAM_URL"]
SECURE_UPSTREAM = os.environ.get("SECURE_UPSTREAM_URL", "")

@irimi.workflow
def handle_ticket(ticket):
{body}
"""
SEND_A_REFUND = """
request = urllib.request.Request(
    UPSTREAM + "/v1/refunds",
    data=b'{"charge": "ch_123"}',
    headers={"content-type": "application/json"},
    method="POST",
)
return urllib.request.urlopen(request).read().decode()
"""
READ_A_CHARGE = 'return urllib.request.urlopen(UPSTREAM + "/v1/charges/ch_123").read().decode()'
READ_A_CHARGE_OVER_HTTPS = """
unverified = ssl._create_unverified_context()
try:
    return urllib.request.urlopen(SECURE_UPSTREAM + "/v1/charges/ch_123", context=unverified).read()
except urllib.error.URLError:
    return "refused"
"""
READ_A_CHARGE_OVER_HTTPS_FROM_THE_PLAIN_UPSTREAM = """
try:
    return urllib.request.urlopen(UPSTREAM.replace("http://", "https://") + "/v1/charges").read()
except urllib.error.URLError:
    return "refused"
"""
READ_A_CHARGE_WITH_HTTPX2 = 'return httpx2.get(UPSTREAM + "/v1/charges/ch_123").json()["id"]'
READ_A_CHARGE_WITH_HTTPX2_OVER_HTTPS = (
    'return httpx2.get(SECURE_UPSTREAM + "/v1/charges/ch_123", verify=False).json()["id"]'
)
READ_A_CHARGE_THEN_SEND_A_REFUND = f"""
httpx2.get(UPSTREAM + "/v1/charges/ch_123").json()
{SEND_A_REFUND}
"""
DO_NOTHING = 'return "nothing"'
HANDLE_A_TICKET = "import ticket_app; ticket_app.handle_ticket({'id': 'T-1042'})"


def write_app(directory: Path, body: str) -> None:
    indented_body = textwrap.indent(body.strip(), "    ")
    (directory / "ticket_app.py").write_text(APP.format(body=indented_body))


def record(server_url: str, directory: Path) -> None:
    subprocess.run(
        [sys.executable, "-B", "-c", HANDLE_A_TICKET],
        cwd=directory,
        env={**os.environ, "IRIMI_SERVER_URL": server_url},
        timeout=60,
        check=True,
    )


def newest_run_id(server_url: str, run_irimi: Any) -> str:
    run_id: str = json.loads(run_irimi(server_url, "runs", "--json").stdout)["runs"][0]["id"]
    return run_id


def read_call(server_url: str, run_id: str, span_id: str) -> dict[str, Any]:
    with urllib.request.urlopen(f"{server_url}/api/v1/runs/{run_id}/calls/{span_id}") as answer:
        call: dict[str, Any] = json.loads(answer.read())["call"]
    return call


def read_root_and_calls(
    server_url: str, run_irimi: Any, run_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    root = json.loads(run_irimi(server_url, "runs", run_id, "--json").stdout)["run"]["root"]
    calls = [read_call(server_url, run_id, child["span_id"]) for child in root["children"]]
    return read_call(server_url, run_id, root["span_id"]), calls


def replay_changed_app(
    server_url: str, run_irimi: Any, directory: Path, recorded_body: str, replayed_body: str
) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    write_app(directory, recorded_body)
    record(server_url, directory)
    run_id = newest_run_id(server_url, run_irimi)
    write_app(directory, replayed_body)
    replayed = run_irimi(server_url, "replay", run_id, cwd=directory)
    replay_id = newest_run_id(server_url, run_irimi)
    assert replay_id != run_id
    root, calls = read_root_and_calls(server_url, run_irimi, replay_id)
    return replayed, root, calls


def test_an_unpatched_plain_http_write_is_faked_and_flagged(
    local_server_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    replayed, root, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, SEND_A_REFUND, SEND_A_REFUND
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert upstream.requests == [("POST", "/v1/refunds")]
    assert root["output"] == "{}"
    assert [(call["name"], call["answered"]) for call in calls] == [
        ("POST 127.0.0.1/v1/refunds", "faked")
    ]
    assert "caught_by_proxy" in calls[0]["flags"]


def test_an_unpatched_plain_http_read_goes_live_and_is_flagged(
    local_server_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    replayed, root, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, DO_NOTHING, READ_A_CHARGE
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert upstream.requests == [("GET", "/v1/charges/ch_123")]
    assert json.loads(root["output"]) == {"id": "ch_123", "amount": 4200}
    assert [(call["name"], call["answered"]) for call in calls] == [
        ("GET 127.0.0.1/v1/charges/ch_123", "live")
    ]
    assert "caught_by_proxy" in calls[0]["flags"]


@pytest.mark.parametrize("variable", ["NO_PROXY", "no_proxy"])
@pytest.mark.parametrize("bypassed", ["*", "localhost,127.0.0.1"])
def test_an_unpatched_write_is_faked_whatever_no_proxy_lets_bypass(
    local_server_url: str,
    run_irimi: Any,
    upstream: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    bypassed: str,
) -> None:
    monkeypatch.setenv(variable, bypassed)

    replayed, root, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, SEND_A_REFUND, SEND_A_REFUND
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert upstream.requests == [("POST", "/v1/refunds")]
    assert root["mode"] == "shadow"
    assert [(call["name"], call["answered"]) for call in calls] == [
        ("POST 127.0.0.1/v1/refunds", "faked")
    ]
    assert "caught_by_proxy" in calls[0]["flags"]


def test_an_unpatched_write_after_a_live_call_to_the_same_host_has_ended_is_faked(
    local_server_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    replayed, _, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, DO_NOTHING, READ_A_CHARGE_THEN_SEND_A_REFUND
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert upstream.requests == [("GET", "/v1/charges/ch_123")]
    assert [(call["name"], call["answered"], call["flags"]) for call in calls] == [
        ("GET 127.0.0.1/v1/charges/ch_123", "live", ["unmatched_read"]),
        ("POST 127.0.0.1/v1/refunds", "faked", ["caught_by_proxy", "new_write"]),
    ]


def test_an_unpatched_https_connection_is_refused_without_needing_a_certificate(
    local_server_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    replayed, root, calls = replay_changed_app(
        local_server_url,
        run_irimi,
        tmp_path,
        DO_NOTHING,
        READ_A_CHARGE_OVER_HTTPS_FROM_THE_PLAIN_UPSTREAM,
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert upstream.requests == []
    assert root["output"] == "refused"
    assert [(call["name"], call["answered"]) for call in calls] == [("CONNECT 127.0.0.1", "faked")]
    assert "caught_by_proxy" in calls[0]["flags"]


def test_an_unpatched_https_connection_is_refused_and_flagged(
    local_server_url: str,
    run_irimi: Any,
    upstream: Any,
    secure_upstream: list[str],
    tmp_path: Path,
) -> None:
    replayed, root, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, DO_NOTHING, READ_A_CHARGE_OVER_HTTPS
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert secure_upstream == []
    assert root["output"] == "refused"
    assert [(call["name"], call["answered"]) for call in calls] == [("CONNECT 127.0.0.1", "faked")]
    assert "caught_by_proxy" in calls[0]["flags"]


def test_a_live_call_the_sdk_made_passes_through_the_proxy(
    local_server_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    replayed, root, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, DO_NOTHING, READ_A_CHARGE_WITH_HTTPX2
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert upstream.requests == [("GET", "/v1/charges/ch_123")]
    assert root["output"] == "ch_123"
    assert [(call["name"], call["answered"]) for call in calls] == [
        ("GET 127.0.0.1/v1/charges/ch_123", "live")
    ]
    assert "caught_by_proxy" not in calls[0]["flags"]


def test_a_live_https_call_the_sdk_made_is_tunnelled(
    local_server_url: str,
    run_irimi: Any,
    upstream: Any,
    secure_upstream: list[str],
    tmp_path: Path,
) -> None:
    replayed, root, calls = replay_changed_app(
        local_server_url, run_irimi, tmp_path, DO_NOTHING, READ_A_CHARGE_WITH_HTTPX2_OVER_HTTPS
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert secure_upstream == ["/v1/charges/ch_123"]
    assert root["output"] == "ch_123"
    assert [(call["name"], call["answered"]) for call in calls] == [
        ("GET 127.0.0.1/v1/charges/ch_123", "live")
    ]
    assert "caught_by_proxy" not in calls[0]["flags"]


def test_the_replays_own_recording_still_reaches_the_server(
    local_server_url: str, run_irimi: Any, upstream: Any, tmp_path: Path
) -> None:
    replayed, root, _ = replay_changed_app(
        local_server_url, run_irimi, tmp_path, DO_NOTHING, DO_NOTHING
    )

    assert (replayed.returncode, replayed.stderr) == (0, "")
    assert root["mode"] == "shadow"
    assert root["status"] == "ok"


@pytest.fixture
def secure_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("making a self-signed certificate needs the openssl command")
    certificate, key = tmp_path / "certificate.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            openssl,
            *("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"),
            *("-subj", "/CN=127.0.0.1", "-keyout", key, "-out", certificate),
        ],
        capture_output=True,
        timeout=60,
        check=True,
    )
    paths: list[str] = []

    class ChargeHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            paths.append(self.path)
            body = json.dumps({"id": "ch_123"}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *arguments: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), ChargeHandler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SECURE_UPSTREAM_URL", f"https://127.0.0.1:{server.server_address[1]}")
    try:
        yield paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
