"""Molecule Lineage MCP stdio-to-HTTPS bridge, receipt verifier, and snapshot reader."""

from .integrity import (
    RECEIPT_PREFIX,
    answer_digest,
    canonical_json,
    commitment_hmac,
    parse_receipt,
    verify_receipt,
)

SERVER_NAME = "molecule-mcp"
REGISTRY_SERVER_NAME = "com.moleculelineage/molecule"
SERVER_VERSION = "0.1.2"
COMMERCIAL_ENDPOINT = "https://moleculelineage.com/api/gated/api-manifest.json"
REMOTE_ENDPOINT = "https://moleculelineage.com/api/mcp"

__all__ = [
    "COMMERCIAL_ENDPOINT",
    "RECEIPT_PREFIX",
    "REGISTRY_SERVER_NAME",
    "REMOTE_ENDPOINT",
    "SERVER_NAME",
    "SERVER_VERSION",
    "answer_digest",
    "canonical_json",
    "commitment_hmac",
    "parse_receipt",
    "verify_receipt",
]
