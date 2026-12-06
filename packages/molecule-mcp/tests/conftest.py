from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from molecule_mcp.integrity import write_checksums

NDC = "00003089421"
INGREDIENT = "ing_fixture"
FACT = "example-rate-1"


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


@pytest.fixture
def starter(tmp_path: Path) -> Path:
    root = tmp_path / "starter"
    write_json(
        root / "manifest.json",
        {
            "release_id": "test-starter-1",
            "as_of": "2026-11-18",
            "scope": "starter_snapshot",
            "docs": {"drugs": 1, "ndc": 1, "ndc_complete": False, "ndc_universe": 10},
            "rights": {"checks": "passed", "denied_sources": ["FDA Purple Book"]},
        },
    )
    ref = {"fact_table": "nadac_run", "fact_id": FACT}
    pkg: dict[str, Any] = {
        "package_id": "pkg_example",
        "valid_from": "2026-10-01",
        "valid_to": None,
        "product_id": "N202155-001",
        "evidence": "evidenced",
        "fact_table": "package_assignment",
        "fact_id": "pkg-fact",
    }
    rate = {
        "per_unit": 10.25,
        "per_unit_literal": "10.25000",
        "pricing_unit": "EA",
        "class_rate": "B",
        "effective_date": "2026-10-07",
        "valid_from": "2026-10-07",
        "valid_to": None,
        **ref,
    }
    equivalent = {
        "appl_type": "N",
        "appl_no": "202155",
        "product_id": "N202155-001",
        "is_self": True,
        "te_code": "AB",
        "fact_table": "te_assignment",
        "fact_id": "te-fact",
    }
    write_json(
        root / "ndc" / f"{NDC}.json",
        {
            "ndc11": NDC,
            "ndc_formatted": "00003-0894-21",
            "ingredient_id": INGREDIENT,
            "proprietary_name": "ELIQUIS",
            "packages": [pkg],
            "equivalents": [equivalent],
            "nadac": [rate],
            "shortages": [],
            "ira": [],
        },
    )
    write_json(
        root / "drugs" / f"{INGREDIENT}.json",
        {
            "ingredient": {"ingredient_id": INGREDIENT, "name": "APIXABAN"},
            "te_assignments": [],
            "approvals": [
                {
                    "date": "2012-12-28",
                    "kind": "final_approval",
                    "appl_type": "N",
                    "appl_no": "202155",
                    "product_no": "001",
                    "fact_table": "application_event",
                    "fact_id": "event-fact",
                }
            ],
            "patents": [],
            "exclusivities": [],
            "products": [],
        },
    )
    write_json(
        root / "index" / "drugs.json",
        [
            {
                "ingredient_id": INGREDIENT,
                "name": "APIXABAN",
                "slug": "apixaban",
                "names": ["ELIQUIS"],
                "families": [],
                "kind": "single",
            }
        ],
    )
    with closing(sqlite3.connect(root / "index" / "fact_locator.sqlite")) as con, con:
        con.execute(
            "create table fact_locator (fact_table text, fact_id text, occ_id text, file text, "
            "row_no integer, role text, field_group text, locator_kind text, locator_json text)"
        )
        con.execute("create index fact_locator_key on fact_locator (fact_table, fact_id)")
        con.execute(
            "insert into fact_locator values (?,?,?,?,?,?,?,?,?)",
            (
                "nadac_run",
                FACT,
                "nadac-2026-11-18",
                "nadac.csv",
                42,
                "primary",
                "price",
                "csv_row",
                '{"line":42}',
            ),
        )
    write_checksums(root)
    return root
