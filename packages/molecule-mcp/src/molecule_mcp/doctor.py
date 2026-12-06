"""Inspect the local snapshot without loading optional dependencies."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .integrity import verify_snapshot
from .snapshot import SQLITE_LOCATOR, JsonObject, open_locator, read_object

_DENIED = b"fda_purple_book"


def check_rights(root: Path, manifest: JsonObject) -> None:
    rights = manifest.get("rights")
    if not isinstance(rights, dict) or rights.get("checks") != "passed":
        raise ValueError("manifest does not record a passed API rights check")
    views = manifest.get("views", {})
    if not isinstance(views, dict):
        raise ValueError("manifest views are invalid")  # noqa: TRY004 - callers catch ValueError
    for name, fields in views.items():
        columns = fields.get("columns", []) if isinstance(fields, dict) else None
        if not isinstance(columns, list) or not all(isinstance(col, str) for col in columns):
            raise ValueError(f"manifest view {name} has invalid columns")
        if name == "api__biologic_product" or any("purple" in col.lower() for col in columns):
            raise ValueError(f"manifest view {name} includes a Purple Book field or view")
    for folder in ("drugs", "ndc", "index"):
        for path in (root / folder).glob("*.json"):
            if _DENIED in path.read_bytes().lower():
                raise ValueError(f"{path.relative_to(root)} contains a Purple Book source")
    locator = root / SQLITE_LOCATOR
    parquet_locator = root / "parquet" / "api__fact_locator.parquet"
    if locator.is_file():
        with closing(open_locator(locator)) as con:
            if con.execute(
                "select 1 from fact_locator where lower(file) like '%fda_purple_book%' "
                "or lower(locator_json) like '%fda_purple_book%' limit 1"
            ).fetchone():
                raise ValueError("citation index contains a Purple Book source")
    elif parquet_locator.is_file():
        try:
            import duckdb
        except ImportError as exc:
            raise ValueError(
                "parquet citation index present without sqlite index, and duckdb is unavailable"
            ) from exc
        with duckdb.connect(":memory:") as dcon:
            if dcon.execute(
                "select 1 from read_parquet(?) "
                "where lower(coalesce(file, '')) like '%fda_purple_book%' "
                "or lower(coalesce(locator_json, '')) like '%fda_purple_book%' limit 1",
                [str(parquet_locator)],
            ).fetchone():
                raise ValueError("parquet citation index contains a Purple Book source")


def doctor(root: Path) -> int:
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        print(f"No local snapshot found at {root}.")
        print(
            "Hosted mode ('molecule-mcp' or 'molecule-mcp serve') connects directly to "
            "https://moleculelineage.com/api/mcp with zero local snapshot."
        )
        print(
            "For an air-gapped Commercial Data Feed snapshot, install one with "
            "'molecule-mcp sync-commercial --dest <dir>' and pass '--snapshot-dir <dir>'."
        )
        return 1
    manifest = read_object(manifest_path)
    print(f"Release ID: {manifest.get('release_id', 'unknown')}")
    print(f"Drug count: {sum(1 for path in (root / 'drugs').glob('*.json') if path.is_file())}")
    print(f"NDC doc count: {sum(1 for path in (root / 'ndc').glob('*.json') if path.is_file())}")
    passed = True
    try:
        verify_snapshot(root)
    except (OSError, ValueError) as exc:
        passed = False
        print(f"SHA256SUMS: FAIL ({exc})")
    else:
        print("SHA256SUMS: PASS")
    try:
        check_rights(root, manifest)
    except (OSError, ValueError, sqlite3.Error) as exc:
        passed = False
        print(f"Rights check: FAIL ({exc})")
    else:
        print("Rights check: PASS")
    return 0 if passed else 1
