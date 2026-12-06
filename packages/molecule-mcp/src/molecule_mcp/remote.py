# SPDX-License-Identifier: Apache-2.0
"""Stdio relay for the hosted MCP JSON transport."""

from __future__ import annotations

import json
from http.client import HTTPException
from typing import IO, Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_STDIO_LINE_BYTES = 1_048_576
# The hosted endpoint takes at most ~300 KiB per request (verify_receipt payloads), so the relay
# refuses longer lines locally; it stays inside MAX_STDIO_LINE_BYTES.
_MAX_LINE = min(300 * 1024, MAX_STDIO_LINE_BYTES)
_MAX_RESPONSE = 4 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    # An Authorization header must never follow an endpoint redirect.
    def redirect_request(self, *args: Any, **kwargs: Any) -> Request | None:
        return None


def _rpc_error(id_: str | int | None, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_response(response: Any, id_: str | int) -> dict[str, Any]:
    if response.headers.get_content_type() != "application/json":
        raise ValueError("unexpected response content")
    raw = response.read(_MAX_RESPONSE + 1)
    if len(raw) > _MAX_RESPONSE:
        raise ValueError("remote response exceeded size limit")
    try:
        value = json.loads(raw, parse_constant=_reject_constant)
    except RecursionError as exc:
        raise ValueError("remote response nested too deeply") from exc
    if (
        not isinstance(value, dict)
        or value.get("jsonrpc") != "2.0"
        or type(value.get("id")) is not type(id_)
        or value.get("id") != id_
        or (("result" in value) == ("error" in value))
    ):
        raise ValueError("invalid remote JSON-RPC response")
    return value


def serve_remote(
    stdin: IO[str],
    stdout: IO[str],
    endpoint: str,
    license_key: str = "",
) -> None:
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username is not None or url.fragment:
        raise ValueError("--remote requires an HTTPS endpoint without credentials or a fragment")
    if license_key and (
        not license_key.startswith("mlin_lic_v1.")
        or not license_key.isascii()
        or any(c.isspace() for c in license_key)
    ):
        raise ValueError("invalid Molecule access key format")
    opener = build_opener(_NoRedirect())
    version: str | None = None

    def send(message: dict[str, Any]) -> None:
        stdout.write(json.dumps(message, ensure_ascii=True, allow_nan=False) + "\n")
        stdout.flush()

    while line := stdin.readline(_MAX_LINE + 1):
        try:
            size = len(line.encode("utf-8"))
        except UnicodeError:  # undecodable input (surrogateescape bytes) is not JSON text
            while line and not line.endswith("\n"):
                line = stdin.readline(_MAX_LINE + 1)
            send(_rpc_error(None, -32700, "Parse error"))
            continue
        if len(line) > _MAX_LINE or size > MAX_STDIO_LINE_BYTES:
            while line and not line.endswith("\n"):
                line = stdin.readline(_MAX_LINE + 1)
            send(_rpc_error(None, -32600, "Request too large"))
            continue
        try:
            value = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            send(_rpc_error(None, -32700, "Parse error"))
            continue
        # The hosted endpoint takes one message per POST, so batches are refused here
        # (and, like the local server, an empty or >32-item batch is always Invalid Request).
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            send(_rpc_error(None, -32600, "Invalid Request"))
            continue
        id_ = value.get("id")
        if "id" in value and type(id_) not in (int, str):
            send(_rpc_error(None, -32600, "Invalid Request"))
            continue
        request_id = (
            id_ if isinstance(id_, (int, str)) and isinstance(value.get("method"), str) else None
        )
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            # The default "Python-urllib/3.x" agent is refused at the edge (403, error code 1010).
            "User-Agent": "molecule-client/1.0",
        }
        if license_key:
            headers["Authorization"] = f"Bearer {license_key}"
        if version is not None and value.get("method") != "initialize":
            headers["MCP-Protocol-Version"] = version
        try:
            request = Request(
                endpoint,
                data=json.dumps(value, allow_nan=False).encode(),
                headers=headers,
                method="POST",
            )
            with opener.open(request, timeout=20) as response:
                if request_id is None:
                    continue
                answer = _read_response(response, request_id)
        except HTTPError as exc:
            with exc:
                if request_id is None:
                    continue
                # Preserve the remote protocol error, but never print an HTML error or a redirect.
                try:
                    answer = _read_response(exc, request_id)
                    if "error" not in answer:
                        raise ValueError()
                except (HTTPException, OSError, ValueError):
                    answer = _rpc_error(
                        request_id, -32000, f"Molecule endpoint returned HTTP {exc.code}"
                    )
        except (HTTPException, URLError, OSError, ValueError):
            if request_id is None:
                continue
            answer = _rpc_error(request_id, -32000, "Molecule endpoint temporarily unavailable")
        if value.get("method") == "initialize" and isinstance(answer.get("result"), dict):
            offered = answer["result"].get("protocolVersion")
            if isinstance(offered, str) and offered.isascii() and offered.isprintable():
                version = offered
        send(answer)
