"""Snapshot checksum inventories and deterministic mlin_rcpt_v1 receipt verification."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

CHECKSUMS = "SHA256SUMS"
RECEIPT_PREFIX = "mlin_rcpt_v1"
_UNSIGNED_FIELDS = ("receipt", "issued_at")
_RECEIPT_RE = re.compile(r"^mlin_rcpt_v1\.([A-Za-z0-9_-]{43})\.([A-Za-z0-9_-]{43})$")
_SUM_LINE = re.compile(r"([0-9a-fA-F]{64}) [ *](.+)")
_WINDOWS_DEVICE = re.compile(r"(?i)(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])")


class IntegrityError(ValueError):
    """A snapshot path or its checksum inventory failed validation."""


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode_32(part: str) -> bytes | None:
    try:
        raw = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (ValueError, binascii.Error):
        return None
    if len(raw) != 32 or _b64url_encode(raw) != part:
        return None
    return raw


def canonical_json(value: object) -> bytes:
    """Serialize JSON with sorted keys and compact separators matching /api/mcp stableJson."""
    return json.dumps(
        value,
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def answer_digest(answer: Mapping[str, Any]) -> str:
    """Compute the base64url SHA-256 digest of a signed answer mapping."""
    return _b64url_encode(hashlib.sha256(canonical_json(dict(answer))).digest())


def commitment_hmac(secret: bytes | str, private_commitment: bytes) -> str:
    """Blinded commitment to a private lineage payload (base64url HMAC-SHA256)."""
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    if len(key) < 32:
        raise ValueError("the receipt key must be at least 32 bytes")
    return _b64url_encode(hmac.digest(key, b"private-ledger\0" + private_commitment, "sha256"))


def parse_receipt(token: str) -> tuple[str, str, bytes, bytes] | None:
    """Parse and canonically validate mlin_rcpt_v1.<digest>.<signature>."""
    if not isinstance(token, str):
        return None
    match = _RECEIPT_RE.fullmatch(token.strip())
    if not match:
        return None
    digest, signature = match.group(1), match.group(2)
    digest_bytes = _b64url_decode_32(digest)
    sig_bytes = _b64url_decode_32(signature)
    if digest_bytes is None or sig_bytes is None:
        return None
    return digest, signature, digest_bytes, sig_bytes


_JSONRPC_ENVELOPE_KEYS = frozenset({"jsonrpc", "id", "result"})
_TOOL_RESULT_KEYS = frozenset({"structuredContent", "content", "isError"})


def _same_canonical(left: object, right: object) -> bool:
    try:
        return canonical_json(left) == canonical_json(right)
    except (TypeError, ValueError):
        return False


def _unwrap_payload(doc: Any) -> dict[str, Any] | None:
    """Unwrap a JSON-RPC response and/or MCP tool result down to the signed body.

    Wrappers are strict (CWE-347), matching /api/mcp: a JSON-RPC envelope may carry only
    jsonrpc/id/result, a tool result only structuredContent/content/isError, and a `content`
    mirror must be exactly one text item whose JSON is canonically identical to
    structuredContent. Anything else is refused (None).
    """
    d = doc
    if isinstance(d, dict) and isinstance(d.get("result"), dict):
        if not d.keys() <= _JSONRPC_ENVELOPE_KEYS:
            return None
        d = d["result"]
    if isinstance(d, dict) and isinstance(d.get("structuredContent"), dict):
        if not d.keys() <= _TOOL_RESULT_KEYS:
            return None
        if "isError" in d and d["isError"] is not False:
            return None
        if "content" in d:
            content = d["content"]
            if (
                not isinstance(content, list)
                or len(content) != 1
                or not isinstance(content[0], dict)
                or content[0].get("type") != "text"
                or not isinstance(content[0].get("text"), str)
            ):
                return None
            try:
                mirrored = json.loads(content[0]["text"])
            except (ValueError, RecursionError):
                return None
            if not _same_canonical(mirrored, d["structuredContent"]):
                return None
        d = d["structuredContent"]
    return d if isinstance(d, dict) else None


def _signed_answer_candidates(doc: Any) -> list[dict[str, Any]]:
    """Return signed body candidates matching /api/mcp: strip receipt and top-level issued_at
    first (keeping commitment_hmac inside JSON), then fall back to retaining issued_at if the
    caller passed an older stamped payload."""
    d = _unwrap_payload(doc)
    if d is None:
        return []
    stripped = {k: v for k, v in d.items() if k not in _UNSIGNED_FIELDS}
    if "issued_at" not in d:
        return [stripped]
    as_given = {k: v for k, v in d.items() if k != "receipt"}
    return [stripped, as_given]


def verify_receipt(
    receipt: str,
    payload: Mapping[str, Any] | str | None = None,
    *,
    secret: bytes | str | None = None,
) -> dict[str, Any]:
    """Locally verify a Molecule mlin_rcpt_v1 receipt and optional JSON payload.

    Without `secret`, checks canonical receipt format and (when `payload` is provided) recomputes
    the key-sorted SHA-256 digest after stripping top-level `receipt` and `issued_at` (preserving
    `receipt_meta` and any `commitment_hmac` inside the JSON). When `secret` is supplied, also
    verifies the HMAC-SHA256 signature over `mlin_rcpt_v1.<digest>`.
    """
    payload_provided = payload is not None
    parsed = parse_receipt(receipt)
    if parsed is None:
        return {
            "status": "malformed",
            "valid": False,
            "format_valid": False,
            "signature_verified": False,
            "digest_verified": False,
            "payload_provided": payload_provided,
            "payload_verified": False,
            "receipt_digest": None,
        }
    digest, _signature, _digest_bytes, sig_bytes = parsed

    signature_checked = secret is not None
    signature_verified = False
    if secret is not None:
        key = secret.encode("utf-8") if isinstance(secret, str) else secret
        if len(key) < 32:
            raise ValueError("the receipt key must be at least 32 bytes")
        expected_sig = hmac.digest(key, f"{RECEIPT_PREFIX}.{digest}".encode("ascii"), "sha256")
        signature_verified = hmac.compare_digest(sig_bytes, expected_sig)

    if not payload_provided:
        if signature_checked:
            status = "verified" if signature_verified else "invalid_signature"
            valid = signature_verified
        else:
            status = "format_valid"
            valid = False
        return {
            "status": status,
            "valid": valid,
            "format_valid": True,
            "signature_verified": signature_verified,
            "digest_verified": False,
            "payload_provided": False,
            "payload_verified": False,
            "receipt_digest": digest,
        }

    doc: Any = payload
    if isinstance(payload, str):
        try:
            doc = json.loads(payload)
        except (ValueError, RecursionError):
            return {
                "status": "malformed",
                "valid": False,
                "format_valid": True,
                "signature_verified": signature_verified,
                "digest_verified": False,
                "payload_provided": True,
                "payload_verified": False,
                "receipt_digest": digest,
            }
    elif isinstance(payload, Mapping):
        doc = dict(payload)

    candidates = _signed_answer_candidates(doc)
    if not candidates:
        return {
            "status": "malformed",
            "valid": False,
            "format_valid": True,
            "signature_verified": signature_verified,
            "digest_verified": False,
            "payload_provided": True,
            "payload_verified": False,
            "receipt_digest": digest,
        }

    computed_digest: str | None = None
    for candidate in candidates:
        try:
            computed_digest = answer_digest(candidate)
        except (TypeError, ValueError):
            return {
                "status": "malformed",
                "valid": False,
                "format_valid": True,
                "signature_verified": signature_verified,
                "digest_verified": False,
                "payload_provided": True,
                "payload_verified": False,
                "receipt_digest": digest,
            }
        if computed_digest == digest:
            break
    digest_verified = computed_digest == digest

    if signature_checked:
        if not signature_verified:
            status = "invalid_signature"
        elif digest_verified:
            status = "verified"
        else:
            status = "payload_mismatch"
        valid = status == "verified"
    else:
        status = "digest_verified" if digest_verified else "payload_mismatch"
        valid = False

    outcome: dict[str, Any] = {
        "status": status,
        "valid": valid,
        "format_valid": True,
        "signature_verified": signature_verified,
        "digest_verified": digest_verified,
        "payload_provided": True,
        # True only when the signature was checked and the payload digest matched.
        "payload_verified": valid,
        "receipt_digest": digest,
        "computed_digest": computed_digest,
    }
    given = _unwrap_payload(doc)
    if given is not None and "issued_at" in given:
        outcome["unsigned_fields"] = list(_UNSIGNED_FIELDS)
    return outcome


def safe_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != value
        or ".." in path.parts
        or any(
            part.endswith((".", " ")) or _WINDOWS_DEVICE.fullmatch(part.partition(".")[0].rstrip())
            for part in path.parts
        )
        or any(ord(char) < 32 or ord(char) == 127 or char in '\\:<>"|?*' for char in value)
    ):
        raise IntegrityError(f"unsafe snapshot path {value!r}")
    return value


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def inventory(root: Path) -> dict[str, str]:
    checksums = root / CHECKSUMS
    if checksums.is_symlink() or not checksums.is_file():
        raise IntegrityError("SHA256SUMS is missing or is not a regular file")
    lines = checksums.read_text(encoding="utf-8").splitlines()
    files: dict[str, str] = {}
    seen = {CHECKSUMS.casefold()}
    for line in lines:
        match = _SUM_LINE.fullmatch(line)
        if not match:
            raise IntegrityError("invalid SHA256SUMS line")
        name = safe_path(match[2])
        if name.casefold() in seen:
            raise IntegrityError(f"duplicate or reserved SHA256SUMS entry {name!r}")
        seen.add(name.casefold())
        files[name] = match[1].lower()
    if "manifest.json" not in files:
        raise IntegrityError("SHA256SUMS does not cover manifest.json")
    return files


def snapshot_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise IntegrityError(f"unsupported snapshot entry {name!r}")
        if path.is_file() and name != CHECKSUMS:
            files[safe_path(name)] = path
    return files


def verify_snapshot(root: Path) -> None:
    expected = inventory(root)
    files = snapshot_files(root)
    if files.keys() != expected.keys():
        missing = sorted(expected.keys() - files.keys())
        extra = sorted(files.keys() - expected.keys())
        details = f"missing {missing[:3]}" if missing else f"unlisted {extra[:3]}"
        raise IntegrityError(f"SHA256SUMS does not exactly cover the snapshot: {details}")
    for name, path in files.items():
        if sha256(path) != expected[name]:
            raise IntegrityError(f"SHA256SUMS mismatch for {name}")


def write_checksums(root: Path) -> None:
    files = snapshot_files(root)
    (root / CHECKSUMS).write_text(
        "".join(f"{sha256(path)}  {name}\n" for name, path in sorted(files.items())),
        encoding="utf-8",
    )
