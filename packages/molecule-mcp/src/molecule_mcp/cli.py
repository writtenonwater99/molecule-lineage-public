# SPDX-License-Identifier: Apache-2.0
"""Molecule Lineage MCP stdio-to-HTTPS bridge, receipt verifier, and snapshot commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from . import COMMERCIAL_ENDPOINT, REMOTE_ENDPOINT, SERVER_VERSION

_RETIRED_STARTER_PATH = "/data/molecule-mcp-starter.tar.gz"
_SUBCOMMANDS = frozenset(
    {"serve", "sync-commercial", "fetch-starter", "hydrate-purple", "doctor", "verify-receipt"}
)


def default_snapshot() -> Path:
    return Path.home() / ".cache" / "molecule-mcp" / "current"


def _configured_snapshot_dir() -> str | None:
    return os.environ.get("MOLECULE_SNAPSHOT_DIR") or os.environ.get("MOLECULE_MCP_API_DIR")


def api_dir_default() -> Path:
    override = _configured_snapshot_dir()
    return Path(override).expanduser() if override else default_snapshot()


_MAX_KEY_FILE_BYTES = 4096


def _configured_api_key(explicit: str | None) -> str:
    return (
        explicit or os.environ.get("MOLECULE_API_KEY") or os.environ.get("MOLECULE_LICENSE_KEY", "")
    )


def _read_key_file(path: Path) -> str:
    """Read an access key from a file so it never appears in the process argument list."""
    with path.expanduser().open("rb") as file:
        raw = file.read(_MAX_KEY_FILE_BYTES + 1)
    if len(raw) > _MAX_KEY_FILE_BYTES:
        raise ValueError(f"--api-key-file {path} is larger than {_MAX_KEY_FILE_BYTES} bytes")
    key = raw.decode("utf-8").strip()
    if not key or any(char.isspace() for char in key):
        raise ValueError(f"--api-key-file {path} must hold exactly one access key")
    return key


def _args_api_key(args: argparse.Namespace) -> str | None:
    key_file: Path | None = getattr(args, "api_key_file", None)
    if key_file is not None:
        return _read_key_file(key_file)
    explicit: str | None = args.license_key
    return explicit


def _add_key_options(parser: argparse.ArgumentParser, help_text: str) -> None:
    keys = parser.add_mutually_exclusive_group()
    keys.add_argument("--api-key", "--license-key", dest="license_key", help=help_text)
    keys.add_argument(
        "--api-key-file",
        type=Path,
        metavar="PATH",
        help="Read the access key from PATH (keeps it out of the process argument list)",
    )


def _retired_starter_message() -> str:
    return (
        "The static starter tarball (/data/molecule-mcp-starter.tar.gz) has been retired "
        "(HTTP 410 Gone). For keyless starter lookups (find_drug, resolve_ndc, verify_receipt), "
        f"run 'molecule-mcp' or 'molecule-mcp serve' to bridge directly to {REMOTE_ENDPOINT} "
        "with zero local snapshot. For full air-gapped Parquet/JSON snapshots, run "
        "'molecule-mcp sync-commercial' with a Commercial Data Feed key, or pass "
        "'--url <https-archive-url>' to install a custom archive."
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="molecule-mcp", description=__doc__)
    parser.add_argument("--version", action="version", version=SERVER_VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser(
        "serve",
        help=f"Serve MCP tools over stdio (default: HTTPS bridge to {REMOTE_ENDPOINT})",
    )
    backend = serve.add_mutually_exclusive_group()
    backend.add_argument(
        "--snapshot-dir",
        "--api-dir",
        dest="snapshot_dir",
        type=Path,
        help="Air-gapped Commercial Data Feed Parquet/JSON snapshot directory",
    )
    backend.add_argument(
        "--remote",
        metavar="HTTPS_URL",
        nargs="?",
        const=REMOTE_ENDPOINT,
        help=f"Relay to the hosted endpoint (default: {REMOTE_ENDPOINT})",
    )
    _add_key_options(serve, "Hosted access key (or set MOLECULE_API_KEY / MOLECULE_LICENSE_KEY)")
    serve.add_argument("--purple-csv", type=Path, help="Enable lookup from your local FDA CSV")

    fetch = sub.add_parser(
        "fetch-starter",
        help="Retired static starter archive command (supply --url for a custom mirror archive)",
    )
    fetch.add_argument("--dest", type=Path, default=default_snapshot())
    fetch.add_argument(
        "--url",
        default=None,
        help="HTTPS URL of a custom snapshot archive (the public starter tarball is retired)",
    )

    sync = sub.add_parser("sync-commercial", help="Download and verify the licensed snapshot")
    _add_key_options(
        sync, "Commercial Data Feed key (or set MOLECULE_API_KEY / MOLECULE_LICENSE_KEY)"
    )
    sync.add_argument("--dest", type=Path, default=default_snapshot())
    sync.add_argument("--endpoint", default=COMMERCIAL_ENDPOINT)

    hydrate = sub.add_parser("hydrate-purple", help="Look up a BLA in your own Purple Book CSV")
    hydrate.add_argument("--csv", type=Path, required=True)
    hydrate.add_argument("--bla", required=True)

    verify = sub.add_parser(
        "verify-receipt",
        help="Check mlin_rcpt_v1 receipt format and optional payload canonical SHA-256 digest",
    )
    verify.add_argument("receipt", help="Full mlin_rcpt_v1.<digest>.<signature> receipt string")
    verify.add_argument(
        "--payload",
        help="JSON payload string or path to a JSON file containing the tool response",
    )

    doctor = sub.add_parser("doctor", help="Check a local snapshot, its hashes, and rights")
    doctor.add_argument(
        "--snapshot-dir",
        "--api-dir",
        dest="snapshot_dir",
        type=Path,
        default=api_dir_default(),
    )
    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    if not argv:
        return ["serve"]
    first = argv[0]
    if first in _SUBCOMMANDS or first in {"-h", "--help", "--version"}:
        return argv
    if first.startswith("-"):
        return ["serve", *argv]
    return argv


def _serve(args: argparse.Namespace) -> None:
    configured = _configured_snapshot_dir()
    local = args.snapshot_dir or (Path(configured) if configured and args.remote is None else None)
    if local is None:
        from .remote import serve_remote

        if args.purple_csv is not None:
            raise ValueError("--purple-csv requires a local --snapshot-dir")
        key = _configured_api_key(_args_api_key(args))
        serve_remote(sys.stdin, sys.stdout, args.remote or REMOTE_ENDPOINT, key)
        return
    if args.license_key is not None or args.api_key_file is not None:
        raise ValueError("--api-key / --api-key-file is only used in hosted mode")

    from .server import Server, Tools
    from .snapshot import ApiDirBackend, SnapshotError

    purple = args.purple_csv.expanduser().resolve() if args.purple_csv else None
    if purple is not None and not purple.is_file():
        raise SnapshotError(f"Could not read the Purple Book CSV at {purple}")
    snapshot = ApiDirBackend(local.expanduser())
    try:
        Server(Tools(snapshot, purple)).serve(sys.stdin, sys.stdout)
    finally:
        snapshot.close()


def _load_payload_arg(raw: str | None) -> str | None:
    if raw is None:
        return None
    if raw.startswith("@"):
        return Path(raw[1:]).expanduser().read_text(encoding="utf-8")
    candidate = Path(raw).expanduser()
    if not raw.lstrip().startswith("{") and candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return raw


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(_normalize_argv(raw_argv))
    try:
        if args.command == "serve":
            _serve(args)
        elif args.command == "doctor":
            from .doctor import doctor

            return doctor(args.snapshot_dir.expanduser())
        elif args.command == "hydrate-purple":
            from .purple import hydrate_purple_book

            print(json.dumps(hydrate_purple_book(args.csv.expanduser(), args.bla), sort_keys=True))
        elif args.command == "verify-receipt":
            from .integrity import verify_receipt

            payload_text = _load_payload_arg(args.payload)
            outcome = verify_receipt(args.receipt, payload_text)
            print(json.dumps(outcome, sort_keys=True))
            return 0 if outcome["status"] in {"format_valid", "digest_verified", "verified"} else 1
        elif args.command == "fetch-starter":
            if not args.url or urlsplit(args.url).path.rstrip("/") == _RETIRED_STARTER_PATH:
                raise ValueError(_retired_starter_message())
            from .transfer import fetch_starter

            dest = args.dest.expanduser()
            release = fetch_starter(dest, args.url)
            print(f"Installed starter snapshot {release} at {dest}")
        elif args.command == "sync-commercial":
            from .transfer import sync_commercial

            dest = args.dest.expanduser()
            key = _configured_api_key(_args_api_key(args))
            release = sync_commercial(dest, args.endpoint, key)
            print(f"Installed commercial snapshot {release} at {dest}")
    except (OSError, ValueError) as exc:
        print(f"molecule-mcp: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
