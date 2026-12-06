"""Download, validate, and atomically install a snapshot."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import shutil
import sys
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPException, HTTPMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import SERVER_NAME, SERVER_VERSION
from .integrity import CHECKSUMS, IntegrityError, inventory, safe_path, sha256, verify_snapshot
from .snapshot import read_object


class TransferError(ValueError):
    """A download or cache installation could not complete."""


def origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise TransferError("Expected an HTTPS snapshot URL without credentials or a fragment.")
    if parsed.scheme == "https":
        return (parsed.scheme, host, parsed.port or 443)
    if parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
        return (parsed.scheme, host, parsed.port or 80)
    raise TransferError("Snapshot URLs must use HTTPS. HTTP is allowed on loopback for testing.")


class _SnapshotRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: HTTPMessage, newurl: str
    ) -> Request | None:
        target_origin = origin(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        auth = req.get_header("Authorization")
        if redirected is not None and auth and origin(req.full_url) == target_origin:
            redirected.add_unredirected_header("Authorization", auth)
        return redirected


class Downloader:
    def __init__(self, endpoint: str, license_key: str | None = None) -> None:
        self.origin = origin(endpoint)
        self.license_key = license_key
        self.opener = build_opener(_SnapshotRedirect())

    def get(self, url: str, path: Path, label: str) -> None:
        same_origin = origin(url) == self.origin
        request = Request(url, headers={"User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"})  # noqa: S310
        if same_origin and self.license_key:
            # unredirected headers cannot be copied to another host by urllib
            request.add_unredirected_header("Authorization", f"Bearer {self.license_key}")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.opener.open(request, timeout=60) as source, path.open("wb") as output:
                shutil.copyfileobj(source, output, length=1 << 20)
        except HTTPError as exc:
            exc.close()
            if exc.code == 410:
                raise TransferError(
                    f"HTTP 410 Gone retrieving {label}. The static starter tarball has been "
                    "retired; run 'molecule-mcp' for keyless HTTPS lookups at "
                    "https://moleculelineage.com/api/mcp or 'molecule-mcp sync-commercial' "
                    "with a Commercial Data Feed key."
                ) from exc
            if self.license_key and exc.code in {401, 403}:
                raise TransferError(
                    f"Commercial feed denied access (HTTP {exc.code}). Check that "
                    "MOLECULE_API_KEY, MOLECULE_LICENSE_KEY, or --api-key has an active "
                    "Data Feed key, or renew at https://moleculelineage.com/data/."
                ) from exc
            raise TransferError(
                f"HTTP {exc.code} retrieving {label}. Check the snapshot URL."
            ) from exc
        except (URLError, TimeoutError, HTTPException) as exc:
            raise TransferError(
                f"Could not download {label}. Check the URL and connection."
            ) from exc


def _exchange(left: Path, right: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        args = (-100, os.fsencode(left), -100, os.fsencode(right), 2)  # AT_FDCWD, RENAME_EXCHANGE
    elif sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        args = (os.fsencode(left), os.fsencode(right), 2)  # RENAME_SWAP
    else:
        raise TransferError("This system cannot exchange snapshot directories. Use a new --dest.")
    rename.restype = ctypes.c_int
    if rename(*args) != 0:
        code = ctypes.get_errno()
        if code in {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL}:
            raise TransferError("This filesystem cannot exchange snapshots. Use a new --dest.")
        raise OSError(code, os.strerror(code), str(right))


def install_snapshot(stage: Path, dest: Path) -> None:
    # Initial installs (and empty directories) need only a portable rename.
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        raise TransferError(f"Snapshot destination must be a directory: {dest}")
    try:
        os.replace(stage, dest)
    except OSError as exc:
        if not dest.is_dir() or exc.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.EACCES}:
            raise
        if dest.is_symlink() or not (dest / "manifest.json").is_file():
            raise TransferError(f"Destination is not an existing snapshot: {dest}") from exc
        # stage now holds the old generation. The caller's temp directory removes it.
        _exchange(stage, dest)


@contextmanager
def staging(dest: Path) -> Iterator[Path]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".molecule-mcp-", dir=dest.parent) as tmp:
        yield Path(tmp)


def extract_archive(archive: Path, root: Path) -> Path:
    root.mkdir()
    seen: set[str] = set()
    with tarfile.open(archive, mode="r|gz") as tar:
        for entry in tar:
            name = entry.name.removeprefix("./")
            if name in {"", "."} and entry.isdir():
                continue
            name = safe_path(name)
            if name.casefold() in seen:
                raise IntegrityError(f"duplicate archive path {name!r}")
            seen.add(name.casefold())
            path = root / name
            if entry.isdir():
                path.mkdir(parents=True, exist_ok=True)
            elif entry.isfile() and not entry.issparse():
                path.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(entry)
                if source is None:
                    raise IntegrityError(f"could not read archive file {name!r}")
                with source, path.open("xb") as output:
                    shutil.copyfileobj(source, output, length=1 << 20)
            else:
                raise IntegrityError(f"unsupported archive entry {name!r}")
    # Accept either a flat archive or one enclosing snapshot directory.
    children = list(root.iterdir())
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return root


def _check_release(root: Path, release: object = None) -> str:
    actual = read_object(root / "manifest.json").get("release_id")
    if not isinstance(actual, str) or not actual:
        raise IntegrityError("manifest.json has no release ID")
    if release is not None and actual != release:
        raise IntegrityError("downloaded release does not match the gated manifest")
    return actual


def fetch_starter(dest: Path, url: str) -> str:
    with staging(dest) as work:
        archive = work / "starter.tar.gz"
        Downloader(url).get(url, archive, "starter snapshot")
        try:
            root = extract_archive(archive, work / "snapshot")
        except (tarfile.TarError, EOFError) as exc:
            raise TransferError("The starter download is not a readable gzip tar archive.") from exc
        verify_snapshot(root)
        release = _check_release(root)
        install_snapshot(root, dest)
        return release


def _artifact_urls(raw: object, endpoint: str, base: str) -> dict[str, str]:
    """Read explicit URLs if supplied, or let SHA256SUMS enumerate relative paths."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        entries = [{"path": name, "url": url} for name, url in raw.items()]
    elif isinstance(raw, list):
        entries = raw
    else:
        raise TransferError("Gated manifest artifacts must be an object or a list.")
    urls: dict[str, str] = {}
    for artifact in entries:
        if isinstance(artifact, str):
            artifact = {"path": artifact}
        if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
            raise TransferError("Every gated artifact needs a snapshot path.")
        name = safe_path(artifact["path"])
        locator = artifact.get("url", urljoin(base, quote(name)))
        if not isinstance(locator, str) or not locator or name in urls:
            raise TransferError(f"Invalid or duplicate artifact {name!r} in gated manifest.")
        urls[name] = urljoin(endpoint, locator)
    return urls


def sync_commercial(dest: Path, endpoint: str, license_key: str) -> str:
    if not re.fullmatch(r"mlin_lic_v1[A-Za-z0-9._~-]+", license_key):
        raise TransferError(
            "Set MOLECULE_API_KEY / MOLECULE_LICENSE_KEY or pass --api-key with a mlin_lic_v1 key."
        )
    client = Downloader(endpoint, license_key)
    with staging(dest) as work:
        gated_file = work / "gated.json"
        client.get(endpoint, gated_file, "gated manifest")
        gated = read_object(gated_file)
        root = work / "snapshot"
        base = (
            urljoin(endpoint, "snapshot/")
            if urlsplit(endpoint).path.endswith("/api/gated/api-manifest.json")
            else endpoint
        )
        urls = _artifact_urls(gated.get("artifacts"), endpoint, base)
        checksums = gated.get("sha256sums_url", CHECKSUMS)
        if not isinstance(checksums, str) or not checksums:
            raise TransferError("The gated manifest has an invalid SHA256SUMS URL.")
        checksum_url = urls.pop(CHECKSUMS, urljoin(base, checksums))
        client.get(checksum_url, root / CHECKSUMS, CHECKSUMS)
        expected = inventory(root)
        if unknown := urls.keys() - expected.keys():
            raise IntegrityError(f"gated artifacts absent from SHA256SUMS: {sorted(unknown)[:3]}")
        for name, digest in expected.items():
            path = root / name
            if name == "manifest.json" and sha256(gated_file) == digest:
                shutil.copyfile(gated_file, path)
            else:
                client.get(urls.get(name, urljoin(base, quote(name))), path, name)
        verify_snapshot(root)
        release = _check_release(root, gated.get("release_id"))
        install_snapshot(root, dest)
        return release
