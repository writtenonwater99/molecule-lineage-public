from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from molecule_mcp.cli import main
from molecule_mcp.integrity import verify_snapshot, write_checksums
from molecule_mcp.snapshot import ApiDirBackend

_TEST_KEY = "mlin_lic_v1.fixture.credentials"
_GATE = "/api/gated/api-manifest.json"
_PREFIX = "/api/gated/snapshot/"
Routes = dict[str, tuple[int, bytes, dict[str, str]]]


@contextmanager
def server(
    routes: Routes,
    needs_auth: bool = False,
) -> Iterator[tuple[str, list[tuple[str, str | None]]]]:
    visits: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization")
            visits.append((self.path, auth))
            if needs_auth and auth != f"Bearer {_TEST_KEY}":
                self.send_response(401)
                self.end_headers()
                return
            status, body, headers = routes.get(self.path, (404, b"", {}))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", visits
        finally:
            http.shutdown()
            thread.join(timeout=5)


def _archive(root: Path, extra: tarfile.TarInfo | None = None) -> bytes:
    encoded = io.BytesIO()
    with tarfile.open(fileobj=encoded, mode="w:gz") as writer:
        for path in root.rglob("*"):
            if path.is_file():
                writer.add(path, arcname=str(path.relative_to(root)))
        if extra is not None:
            writer.addfile(extra, io.BytesIO(b"malicious"))
    return encoded.getvalue()


def _commercial(root: Path) -> Routes:
    routes: Routes = {_GATE: (200, (root / "manifest.json").read_bytes(), {})}
    routes.update(
        {
            _PREFIX + path.relative_to(root).as_posix(): (200, path.read_bytes(), {})
            for path in root.rglob("*")
            if path.is_file()
        }
    )
    return routes


def test_fetch_and_sync_atomically_replaces_snapshot(
    starter: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "cache" / "current"
    with server({"/starter.tar.gz": (200, _archive(starter), {})}) as (url, _):
        assert main(["fetch-starter", "--dest", str(dest), "--url", f"{url}/starter.tar.gz"]) == 0
    verify_snapshot(dest)
    live = ApiDirBackend(dest)
    assert live.release_id == "test-starter-1"

    manifest = starter / "manifest.json"
    data = json.loads(manifest.read_text())
    data["release_id"] = "test-commercial-2"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    write_checksums(starter)
    monkeypatch.setenv("MOLECULE_LICENSE_KEY", _TEST_KEY)
    with server(_commercial(starter), needs_auth=True) as (url, visits):
        assert main(["sync-commercial", "--dest", str(dest), "--endpoint", url + _GATE]) == 0
    expected = set(_commercial(starter)) - {_PREFIX + "manifest.json"}
    assert {path for path, _ in visits} == expected
    assert all(auth == f"Bearer {_TEST_KEY}" for _, auth in visits)
    verify_snapshot(dest)
    live.refresh()
    assert live.release_id == "test-commercial-2"
    live.close()
    assert sorted(p.name for p in dest.parent.iterdir()) == ["current"]


@pytest.mark.parametrize("status", [401, 403])
def test_sync_invalid_or_expired_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    dest = tmp_path / "fresh"
    with server({_GATE: (status, b"", {})}) as (url, visits):
        assert (
            main(
                [
                    "sync-commercial",
                    "--dest",
                    str(dest),
                    "--endpoint",
                    url + _GATE,
                    "--license-key",
                    _TEST_KEY,
                ]
            )
            == 1
        )
    message = capsys.readouterr().err
    assert f"HTTP {status}" in message
    assert "MOLECULE_LICENSE_KEY" in message
    assert _TEST_KEY not in message
    assert visits == [(_GATE, f"Bearer {_TEST_KEY}")]
    assert not dest.exists()


@pytest.mark.parametrize("mode", ["fetch-starter", "sync-commercial"])
def test_checksum_failure_keeps_existing_snapshot(
    starter: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    dest = tmp_path / "cache"
    dest.mkdir()
    old = dest / "manifest.json"
    old.write_text('{"release_id":"old"}', encoding="utf-8")
    tampered = starter / "index" / "drugs.json"
    tampered.write_text("[]", encoding="utf-8")
    routes: Routes
    if mode == "fetch-starter":
        routes = {"/starter.tar.gz": (200, _archive(starter), {})}
        options = ["--url", "/starter.tar.gz"]
    else:
        routes = _commercial(starter)
        options = ["--license-key", _TEST_KEY, "--endpoint", _GATE]
    with server(routes) as (url, _):
        options[-1] = url + options[-1]
        assert main([mode, "--dest", str(dest), *options]) == 1
    assert "SHA256SUMS mismatch for index/drugs.json" in capsys.readouterr().err
    assert json.loads(old.read_text()) == {"release_id": "old"}
    assert sorted(p.name for p in dest.iterdir()) == ["manifest.json"]


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "../../escape",
        "/absolute",
        "ndc/../escape",
        "ndc\\..\\escape",
        "C:/escape",
        "link",
    ],
)
def test_tar_rejects_traversal_and_links(
    starter: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(b"malicious")
    if name == "link":
        info.type = tarfile.SYMTYPE
        info.linkname = "../../../escape"
        info.size = 0
    with server({"/starter.tar.gz": (200, _archive(starter, info), {})}) as (url, _):
        dest = tmp_path / "current"
        assert main(["fetch-starter", "--dest", str(dest), "--url", f"{url}/starter.tar.gz"]) == 1
    assert not dest.exists()
    assert not (tmp_path / "escape").exists()
    diagnostic = "archive entry" if name == "link" else "unsafe snapshot path"
    assert diagnostic in capsys.readouterr().err


def test_commercial_does_not_forward_bearer_to_different_origin(
    starter: Path,
    tmp_path: Path,
) -> None:
    routes = _commercial(starter)
    body = (starter / "index" / "drugs.json").read_bytes()
    with server({"/external": (200, body, {})}) as (other, visits):
        routes[_PREFIX + "index/drugs.json"] = (302, b"", {"Location": other + "/external"})
        with server(routes, needs_auth=True) as (url, _):
            assert (
                main(
                    [
                        "sync-commercial",
                        "--dest",
                        str(tmp_path / "feed"),
                        "--endpoint",
                        url + _GATE,
                        "--license-key",
                        _TEST_KEY,
                    ]
                )
                == 0
            )
    assert visits == [("/external", None)]


def test_fetch_starter_gracefully_retires_default_and_410_url(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = tmp_path / "retired"
    assert main(["fetch-starter", "--dest", str(dest)]) == 1
    err = capsys.readouterr().err
    assert "410 Gone" in err
    assert "https://moleculelineage.com/api/mcp" in err
    assert "sync-commercial" in err

    assert (
        main(
            [
                "fetch-starter",
                "--dest",
                str(dest),
                "--url",
                "https://moleculelineage.com/data/molecule-mcp-starter.tar.gz",
            ]
        )
        == 1
    )
    assert "410 Gone" in capsys.readouterr().err

    with server({"/gone.tar.gz": (410, b"Gone", {})}) as (url, _):
        assert main(["fetch-starter", "--dest", str(dest), "--url", f"{url}/gone.tar.gz"]) == 1
    assert "HTTP 410 Gone" in capsys.readouterr().err
    assert not dest.exists()


def _gate_with(starter: Path, **extra: object) -> bytes:
    gated = json.loads((starter / "manifest.json").read_text())
    gated.update(extra)
    return json.dumps(gated).encode()


def test_sync_refuses_artifact_urls_outside_the_manifest_origin(
    starter: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = tmp_path / "feed"
    body = (starter / "index" / "drugs.json").read_bytes()
    with server({"/x": (200, body, {})}) as (other, other_visits):
        for extra in (
            {"artifacts": [{"path": "index/drugs.json", "url": other + "/x"}]},
            {"sha256sums_url": other + "/x"},
            {"artifacts": {"index/drugs.json": "https://elsewhere.example/x"}},
        ):
            routes = _commercial(starter)
            routes[_GATE] = (200, _gate_with(starter, **extra), {})
            with server(routes, needs_auth=True) as (url, visits):
                code = main(
                    [
                        "sync-commercial",
                        "--dest",
                        str(dest),
                        "--endpoint",
                        url + _GATE,
                        "--license-key",
                        _TEST_KEY,
                    ]
                )
            assert code == 1
            assert "outside the manifest origin" in capsys.readouterr().err
            assert [path for path, _ in visits] == [_GATE]
    assert other_visits == []
    assert not dest.exists()


def test_downloads_stop_at_the_file_and_total_byte_caps(starter: Path, tmp_path: Path) -> None:
    from molecule_mcp.transfer import (
        MAX_SINGLE_FILE_BYTES,
        MAX_TOTAL_SYNC_BYTES,
        Downloader,
        TransferError,
    )

    assert MAX_SINGLE_FILE_BYTES == 512 * 1024 * 1024
    assert MAX_TOTAL_SYNC_BYTES == 8 * 1024 * 1024 * 1024
    with server({"/big": (200, b"x" * 4096, {})}) as (url, _):
        with pytest.raises(TransferError, match="larger than"):
            Downloader(url, max_file_bytes=1024).get(url + "/big", tmp_path / "a", "big")
        client = Downloader(url, max_total_bytes=6000)
        client.get(url + "/big", tmp_path / "b", "big")
        with pytest.raises(TransferError, match="in total"):
            client.get(url + "/big", tmp_path / "c", "big")


def test_sync_reads_the_key_from_api_key_file(starter: Path, tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(_TEST_KEY + "\n", encoding="utf-8")
    with server(_commercial(starter), needs_auth=True) as (url, visits):
        assert (
            main(
                [
                    "sync-commercial",
                    "--dest",
                    str(tmp_path / "feed"),
                    "--endpoint",
                    url + _GATE,
                    "--api-key-file",
                    str(key_file),
                ]
            )
            == 0
        )
    assert all(auth == f"Bearer {_TEST_KEY}" for _, auth in visits)
    key_file.write_text("two keys\n", encoding="utf-8")
    assert (
        main(["sync-commercial", "--dest", str(tmp_path / "x"), "--api-key-file", str(key_file)])
        == 1
    )
    with pytest.raises(SystemExit):
        main(["sync-commercial", "--api-key", _TEST_KEY, "--api-key-file", str(key_file)])
