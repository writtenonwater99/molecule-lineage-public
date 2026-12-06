from __future__ import annotations

import json
from email.message import Message
from io import BytesIO, StringIO
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request

import pytest
from molecule_mcp import REMOTE_ENDPOINT, remote
from molecule_mcp.cli import main


def rpc(id_: int, method: str, **params: object) -> dict[str, object]:
    return {"id": id_, "jsonrpc": "2.0", "method": method, "params": params}


class Response(BytesIO):
    def __init__(self, value: object) -> None:
        super().__init__(json.dumps(value).encode())
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=utf-8"


class MockMcp:
    def __init__(self) -> None:
        self.requests: list[Request] = []

    def open(self, request: Request, **_: Any) -> Response:
        self.requests.append(request)
        assert isinstance(request.data, bytes)
        message = json.loads(request.data)
        method = message["method"]
        if method == "notifications/initialized":
            return Response(None)
        result = {
            "initialize": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}},
            "tools/list": {"tools": [{"name": "resolve_ndc"}]},
            "tools/call": {
                "structuredContent": {"citations": ["packages.txt:42"], "receipt": "opaque"},
            },
        }[method]
        return Response({"id": message["id"], "jsonrpc": "2.0", "result": result})


def stdin_for(*values: dict[str, object]) -> StringIO:
    return StringIO("".join(json.dumps(value) + "\n" for value in values))


def test_hosted_default_relays_stdio_and_negotiated_headers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mock = MockMcp()
    key = "mlin_lic_v1.synthetic.key"
    monkeypatch.delenv("MOLECULE_MCP_API_DIR", raising=False)
    monkeypatch.setenv("MOLECULE_LICENSE_KEY", key)
    monkeypatch.setattr(remote, "build_opener", lambda _: mock)
    monkeypatch.setattr(
        "sys.stdin",
        stdin_for(
            rpc(1, "initialize", protocolVersion="2025-11-25"),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc(2, "tools/list"),
            rpc(3, "tools/call", name="resolve_ndc", arguments={"ndc": "00003089421"}),
        ),
    )
    assert main(["serve"]) == 0
    out = capsys.readouterr()
    answers = [json.loads(line) for line in out.out.splitlines()]
    assert [answer["id"] for answer in answers] == [1, 2, 3]
    assert answers[2]["result"]["structuredContent"] == {
        "citations": ["packages.txt:42"],
        "receipt": "opaque",
    }
    assert out.err == "" and key not in out.out
    for index, request in enumerate(mock.requests):
        assert request.get_method() == "POST"
        assert request.full_url == REMOTE_ENDPOINT
        assert request.get_header("Accept") == "application/json, text/event-stream"
        assert request.get_header("User-agent") == "molecule-client/1.0"
        assert request.get_header("Authorization") == f"Bearer {key}"
        assert request.get_header("Mcp-protocol-version") == ("2025-11-25" if index else None)


def test_bare_invocation_and_molecule_api_key_bridge_to_hosted_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mock = MockMcp()
    key = "mlin_lic_v1.apikey.synthetic"
    monkeypatch.delenv("MOLECULE_MCP_API_DIR", raising=False)
    monkeypatch.delenv("MOLECULE_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("MOLECULE_LICENSE_KEY", raising=False)
    monkeypatch.setenv("MOLECULE_API_KEY", key)
    monkeypatch.setattr(remote, "build_opener", lambda _: mock)
    monkeypatch.setattr("sys.stdin", stdin_for(rpc(1, "tools/list")))
    assert main([]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["id"] == 1
    assert mock.requests[0].full_url == REMOTE_ENDPOINT
    assert mock.requests[0].get_header("Authorization") == f"Bearer {key}"
    assert mock.requests[0].get_header("User-agent") == "molecule-client/1.0"


def test_remote_relays_large_verify_receipt_payloads(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mock = MockMcp()
    monkeypatch.delenv("MOLECULE_MCP_API_DIR", raising=False)
    monkeypatch.delenv("MOLECULE_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("MOLECULE_API_KEY", raising=False)
    monkeypatch.delenv("MOLECULE_LICENSE_KEY", raising=False)
    monkeypatch.setattr(remote, "build_opener", lambda _: mock)
    big_payload = {"padding": "x" * 100_000}
    monkeypatch.setattr(
        "sys.stdin",
        stdin_for(
            rpc(
                9,
                "tools/call",
                name="verify_receipt",
                arguments={"receipt": "mlin_rcpt_v1.a.b", "payload": big_payload},
            )
        ),
    )
    assert main(["serve"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == 9


@pytest.mark.parametrize("endpoint", [[], ["https://alternate.example/api/mcp"]])
def test_explicit_remote_overrides_snapshot_env_and_supports_public_trial(
    endpoint: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = MockMcp()
    monkeypatch.setenv("MOLECULE_MCP_API_DIR", "/bad-local-snapshot")
    monkeypatch.delenv("MOLECULE_LICENSE_KEY", raising=False)
    monkeypatch.setattr(remote, "build_opener", lambda _: mock)
    monkeypatch.setattr("sys.stdin", stdin_for(rpc(1, "tools/list")))
    assert main(["serve", "--remote", *endpoint]) == 0
    assert mock.requests[0].full_url == (endpoint[0] if endpoint else REMOTE_ENDPOINT)
    assert mock.requests[0].get_header("Authorization") is None


def test_explicit_key_overrides_env_and_remote_errors_preserve_request_ids(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = "mlin_lic_v1.explicit.key"

    class Rejected:
        def open(self, request: Request, **_: object) -> Response:
            assert request.get_header("Authorization") == f"Bearer {key}"
            json_body = Response(
                {
                    "id": 12,
                    "jsonrpc": "2.0",
                    "error": {"code": -32029, "message": "Rate limit"},
                }
            )
            raise HTTPError(request.full_url, 429, "Rate limit", json_body.headers, json_body)

    monkeypatch.setattr(remote, "build_opener", lambda _: Rejected())
    monkeypatch.setenv("MOLECULE_LICENSE_KEY", "mlin_lic_v1.environment.key")
    monkeypatch.setattr("sys.stdin", stdin_for(rpc(12, "tools/list")))
    assert main(["serve", "--remote", "--license-key", key]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": 12,
        "jsonrpc": "2.0",
        "error": {"code": -32029, "message": "Rate limit"},
    }


def test_remote_rejects_cleartext_and_does_not_follow_redirects(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["serve", "--remote", "http://example.com/api/mcp"]) == 1
    assert "requires an HTTPS endpoint" in capsys.readouterr().err

    class Redirect:
        def open(self, request: Request, **_: object) -> Response:
            headers = Message()
            headers["Location"] = "https://other.example/api/mcp"
            headers["Content-Type"] = "text/html"
            raise HTTPError(request.full_url, 302, "Found", headers, BytesIO(b"private proxy page"))

    def opener(handler: Any) -> Redirect:
        assert handler.redirect_request(None, None, 302, None, None, None) is None
        return Redirect()

    monkeypatch.setattr(remote, "build_opener", opener)
    monkeypatch.setattr("sys.stdin", stdin_for(rpc(7, "tools/list")))
    assert main(["serve", "--remote"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["id"] == 7 and answer["error"]["message"] == "Molecule endpoint returned HTTP 302"


def test_remote_refuses_deep_nesting_without_crashing() -> None:
    out = StringIO()
    deep = "[" * 100_000 + "]" * 100_000 + "\n"
    remote.serve_remote(StringIO(deep), out, REMOTE_ENDPOINT)
    (got,) = [json.loads(line) for line in out.getvalue().splitlines()]
    assert got["error"]["code"] == -32700
    assert remote.MAX_STDIO_LINE_BYTES == 1_048_576
