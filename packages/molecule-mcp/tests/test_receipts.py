from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from molecule_mcp import (
    REGISTRY_SERVER_NAME,
    REMOTE_ENDPOINT,
    SERVER_VERSION,
    commitment_hmac,
    verify_receipt,
)
from molecule_mcp.cli import main

# Fixed cross-language vectors matching ops/cloudflare/mcp-edge.test.mjs
_RECEIPT_SECRET = "local synthetic receipt key for tests only"
_COMMITMENT_VECTOR: dict[str, Any] = {
    "outcomes": [
        {
            "ndc11": "00003089421",
            "held": "HELD",
            "comparison": "MATCHES",
            "federal_edition": "cms_nadac@2026-11-18",
            "price_benchmark": {
                "per_unit": "5.52099",
                "pricing_unit": "EA",
                "effective_date": "2026-11-18",
            },
            "citations": ["nadac.csv:28"],
            "va_fss_only": False,
            "active_shortage_excused": False,
            "ambiguous_ndc10": False,
            "competing_pack_assertions": False,
        }
    ],
    "question_fit": {"total_inputs": 1, "unique_ndc11_count": 1},
    "commitment_hmac": "bhQ5uKosQQpIi0tZMvLjFm8jKFTG4S04CTkCSOmCpas",
    "receipt": (
        "mlin_rcpt_v1.bQZZDe1ntHaDx_xLKz-r0-M0iSJM0Sh8iBGxjIIyiRQ."
        "UewQClW_Jrl0jiD4nG3Kdbo2LePthbnpEQiWDSDydLo"
    ),
}
_PRIVATE_LEDGER_RECEIPT = (
    "mlin_rcpt_v1.Uzc1ZvfZS219OcItOhYVy_-u01eXOse7gozZSdIX3OE."
    "JjvdBgFxXyXOSedB8sku0ewMA4Kk_HSk_Y4_rUyDgKU"
)


def test_commitment_hmac_and_signed_payload_match_edge_vectors() -> None:
    assert (
        commitment_hmac(_RECEIPT_SECRET, b"private lineage 0")
        == _COMMITMENT_VECTOR["commitment_hmac"]
    )
    receipt = _COMMITMENT_VECTOR["receipt"]

    full = verify_receipt(receipt, _COMMITMENT_VECTOR, secret=_RECEIPT_SECRET)
    assert full["status"] == "verified"
    assert full["valid"] is True
    assert full["signature_verified"] is True
    assert full["digest_verified"] is True

    # Offline verification without secret verifies canonical SHA-256 digest honestly
    offline = verify_receipt(receipt, _COMMITMENT_VECTOR)
    assert offline["status"] == "digest_verified"
    assert offline["valid"] is False
    assert offline["signature_verified"] is False
    assert offline["digest_verified"] is True

    # Adding top-level issued_at or JSON-RPC wrapper still verifies deterministically
    stamped = {**_COMMITMENT_VECTOR, "issued_at": "2026-12-06T00:00:00.000Z"}
    wrapped = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": stamped}}
    for candidate in (stamped, wrapped, json.dumps(wrapped)):
        res = verify_receipt(receipt, candidate, secret=_RECEIPT_SECRET)
        assert res["status"] == "verified"
        assert res["digest_verified"] is True

    # Removing or tampering commitment_hmac breaks the digest
    without_commitment = {k: v for k, v in _COMMITMENT_VECTOR.items() if k != "commitment_hmac"}
    mismatch = verify_receipt(receipt, without_commitment, secret=_RECEIPT_SECRET)
    assert mismatch["status"] == "payload_mismatch"
    assert mismatch["valid"] is False
    assert mismatch["signature_verified"] is True
    assert mismatch["digest_verified"] is False


def test_receipt_refuses_signature_wrapping() -> None:
    receipt = _COMMITMENT_VECTOR["receipt"]
    stamped = {**_COMMITMENT_VECTOR, "issued_at": "2026-12-06T00:00:00.000Z"}
    tool_result: dict[str, Any] = {
        "structuredContent": stamped,
        "content": [{"type": "text", "text": json.dumps(stamped)}],
        "isError": False,
    }
    envelope = {"jsonrpc": "2.0", "id": 7, "result": tool_result}
    for good in (tool_result, envelope, json.dumps(envelope)):
        res = verify_receipt(receipt, good, secret=_RECEIPT_SECRET)
        assert res["status"] == "verified"
        assert res["payload_verified"] is True
        assert res["unsigned_fields"] == ["receipt", "issued_at"]

    forged_text = json.dumps({**stamped, "question_fit": {"total_inputs": 9}})
    refused: list[dict[str, Any]] = [
        {**envelope, "result": {**tool_result, "content": [{"type": "text", "text": forged_text}]}},
        {**tool_result, "content": [{"type": "text", "text": forged_text}]},
        {**tool_result, "content": [*tool_result["content"], {"type": "text", "text": "note"}]},
        {**tool_result, "content": [{"type": "image", "text": json.dumps(stamped)}]},
        {**tool_result, "content": [{"type": "text", "text": "{not json"}]},
        {**tool_result, "content": {"type": "text", "text": json.dumps(stamped)}},
        {**tool_result, "forged_note": "FDA approved for all uses"},
        {**tool_result, "isError": True},
        {**envelope, "forged_note": "FDA approved for all uses"},
        {**envelope, "error": {"code": 1}},
    ]
    for payload in refused:
        for form in (payload, json.dumps(payload)):
            res = verify_receipt(receipt, form, secret=_RECEIPT_SECRET)
            assert res["valid"] is False, payload
            assert res["digest_verified"] is False
            assert res["payload_verified"] is False
            assert res["signature_verified"] is True
            offline = verify_receipt(receipt, form)
            assert offline["digest_verified"] is False

    receipt_only = verify_receipt(receipt, secret=_RECEIPT_SECRET)
    assert receipt_only["signature_verified"] is True
    assert receipt_only["payload_provided"] is False
    assert receipt_only["digest_verified"] is False
    assert receipt_only["payload_verified"] is False


def test_receipt_signature_only_and_malformed_handling() -> None:
    ok = verify_receipt(_PRIVATE_LEDGER_RECEIPT, secret=_RECEIPT_SECRET)
    assert ok["status"] == "verified"
    assert ok["valid"] is True
    assert ok["signature_verified"] is True
    assert ok["digest_verified"] is False

    wrong_key = verify_receipt(_PRIVATE_LEDGER_RECEIPT, secret="x" * 32)
    assert wrong_key["status"] == "invalid_signature"
    assert wrong_key["valid"] is False

    # Non-canonical base64url trailing bit in digest
    digest_part = _PRIVATE_LEDGER_RECEIPT.split(".")[1]
    sig_part = _PRIVATE_LEDGER_RECEIPT.split(".")[2]
    non_canonical = f"mlin_rcpt_v1.{digest_part[:-1]}B.{sig_part}"
    bad_tokens = (
        "mlin_rcpt_v1.short.sig",
        f"mlin_rcpt_v2.{digest_part}.{sig_part}",
        non_canonical,
    )
    for bad in bad_tokens:
        res = verify_receipt(bad)
        assert res["status"] == "malformed"
        assert res["valid"] is False


def test_cli_verify_receipt_subcommand(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload_file = tmp_path / "response.json"
    payload_file.write_text(json.dumps(_COMMITMENT_VECTOR), encoding="utf-8")
    assert (
        main(
            [
                "verify-receipt",
                _COMMITMENT_VECTOR["receipt"],
                "--payload",
                str(payload_file),
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "digest_verified"
    assert out["digest_verified"] is True

    assert (
        main(
            [
                "verify-receipt",
                _COMMITMENT_VECTOR["receipt"],
                "--payload",
                json.dumps({"tampered": True}),
            ]
        )
        == 1
    )
    bad = json.loads(capsys.readouterr().out)
    assert bad["status"] == "payload_mismatch"


def test_registry_manifest_and_readme_alignment(capsys: pytest.CaptureFixture[str]) -> None:
    pkg_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((pkg_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert SERVER_VERSION == "0.1.2"
    assert pyproject["project"]["version"] == SERVER_VERSION
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == "0.1.2"

    manifest = json.loads((pkg_root / "server.json").read_text(encoding="utf-8"))
    assert manifest["name"] == REGISTRY_SERVER_NAME == "com.moleculelineage/molecule"
    assert len(manifest["description"]) <= 100
    assert manifest["remotes"][0]["type"] == "streamable-http"
    assert manifest["remotes"][0]["url"] == REMOTE_ENDPOINT
    assert manifest["packages"][0]["identifier"] == "molecule-mcp"

    readme = (pkg_root / "README.md").read_text(encoding="utf-8")
    assert f"<!-- mcp-name: {REGISTRY_SERVER_NAME} -->" in readme
    for tool_name in (
        "find_drug",
        "resolve_ndc",
        "get_price_benchmark",
        "get_equivalents",
        "diagnose_ndc_cohort",
        "verify_receipt",
    ):
        assert tool_name in readme
