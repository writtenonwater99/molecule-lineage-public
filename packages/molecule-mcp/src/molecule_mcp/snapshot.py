"""Read the versioned public API documents and their citation index."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    import sqlite3

JsonObject = dict[str, Any]
SQLITE_LOCATOR = "index/fact_locator.sqlite"
PARQUET_LOCATOR = "parquet/api__fact_locator.parquet"
LOCATOR_ORDER = (
    "occ_id nulls last, file nulls last, row_no nulls last, role nulls last, field_group nulls last"
)


class SnapshotError(ValueError):
    """An unavailable or invalid local snapshot."""


class SqlConnection(Protocol):
    @property
    def description(self) -> list[tuple[Any, ...]]: ...

    def execute(self, statement: str, parameters: list[Any] | None = None) -> SqlConnection: ...

    def fetchone(self) -> tuple[Any, ...] | None: ...

    def fetchall(self) -> list[tuple[Any, ...]]: ...

    def close(self) -> None: ...


def equivalence_key(row: JsonObject) -> tuple[tuple[bool, str], ...]:
    # Preserve the exporter's ordering and break ties between TE rows for one product.
    columns = (
        "comparator_context",
        "appl_type",
        "appl_no",
        "product_no",
        "comparator_group",
        "te_code",
        "fact_id",
    )
    return tuple((row.get(column) is None, str(row.get(column))) for column in columns)


class Backend(Protocol):
    release_id: str | None
    as_of: str | None

    def ndc_doc(self, ndc11: str) -> JsonObject | None: ...

    def ndc_complete(self) -> bool: ...

    def expected_missing_ndc(self, candidates: list[str]) -> bool: ...

    def drug_doc(self, ingredient_id: str) -> JsonObject | None: ...

    def drug_index(self) -> list[JsonObject]: ...

    def locate(self, fact_table: str, fact_id: str) -> list[JsonObject]: ...


def read_object(path: Path) -> JsonObject:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise SnapshotError(f"{path.name} must contain a JSON object")
    return doc


def optional_duckdb() -> Any:
    try:
        import duckdb
    except ImportError as exc:
        raise SnapshotError(
            "Install molecule-mcp[parquet] to read a DuckDB or a Parquet-only citation index."
        ) from exc
    return duckdb


class ApiDirBackend:
    """Read lazily so starting stdio needs only the lightweight manifest."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._sqlite: sqlite3.Connection | None = None
        self._duckdb: SqlConnection | None = None
        self._inventory: set[str] | None = None
        self._index: list[JsonObject] | None = None
        self.refresh()

    def _identity(self) -> tuple[int, int, int]:
        info = (self.root / "manifest.json").stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns

    def refresh(self) -> None:
        if not (self.root / "manifest.json").is_file():
            raise SnapshotError(
                f"No snapshot at {self.root}. Run molecule-mcp sync-commercial for an air-gapped "
                "snapshot, or omit --snapshot-dir to bridge to https://moleculelineage.com/api/mcp."
            )
        identity = self._identity()
        if identity == getattr(self, "_revision", None):
            return
        self.close()
        self._index = None
        self._inventory = None
        self.manifest = read_object(self.root / "manifest.json")
        release = self.manifest.get("release_id")
        as_of = self.manifest.get("nadac_as_of", self.manifest.get("as_of"))
        self.release_id: str | None = release if isinstance(release, str) else None
        self.as_of: str | None = as_of if isinstance(as_of, str) else None
        self._revision = identity

    def verify_revision(self) -> None:
        if self._revision != self._identity():
            raise SnapshotError("The snapshot changed during this lookup. Retry the tool call.")

    def close(self) -> None:
        if self._sqlite is not None:
            self._sqlite.close()
            self._sqlite = None
        if self._duckdb is not None:
            self._duckdb.close()
            self._duckdb = None

    def ndc_doc(self, ndc11: str) -> JsonObject | None:
        if not re.fullmatch(r"[0-9]{11}", ndc11):
            return None
        path = self.root / "ndc" / f"{ndc11}.json"
        return read_object(path) if path.is_file() else None

    def ndc_complete(self) -> bool:
        docs = self.manifest.get("docs", {})
        if self.manifest.get("scope") == "starter_snapshot" or self.manifest.get("limit_ndcs"):
            return False
        if not isinstance(docs, dict) or docs.get("ndc_complete") is not True:
            return False
        return "ndc_universe" not in docs or docs.get("ndc") == docs["ndc_universe"]

    def expected_missing_ndc(self, candidates: list[str]) -> bool:
        # With complete exports, an inventory entry distinguishes a missing file from
        # an NDC that was absent in the source population.
        if self._inventory is None:
            checksums = self.root / "SHA256SUMS"
            self._inventory = (
                {
                    line.partition("  ")[2]
                    for line in checksums.read_text(encoding="utf-8").splitlines()
                }
                if checksums.is_file()
                else set()
            )
        return any(
            f"ndc/{code}.json" in self._inventory and self.ndc_doc(code) is None
            for code in candidates
        )

    def drug_doc(self, ingredient_id: str) -> JsonObject | None:
        if not re.fullmatch(r"[A-Za-z0-9_]+", ingredient_id):
            return None
        path = self.root / "drugs" / f"{ingredient_id}.json"
        return read_object(path) if path.is_file() else None

    def drug_index(self) -> list[JsonObject]:
        if self._index is None:
            path = self.root / "index" / "drugs.json"
            rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise SnapshotError("index/drugs.json must contain a list of objects")
            self._index = rows
        return self._index

    def locate(self, fact_table: str, fact_id: str) -> list[JsonObject]:
        db = self.root / SQLITE_LOCATOR
        if db.is_file():
            if self._sqlite is None:
                self._sqlite = open_locator(db)
            return [
                dict(row)
                for row in self._sqlite.execute(
                    "select * from fact_locator where fact_table = ? and fact_id = ? "
                    "order by " + LOCATOR_ORDER,
                    (fact_table, fact_id),
                )
            ]

        parquet = self.root / PARQUET_LOCATOR
        if not parquet.is_file():
            return []
        if self._duckdb is None:
            duckdb = optional_duckdb()
            self._duckdb = cast(SqlConnection, duckdb.connect(":memory:"))
        con = self._duckdb
        cursor = con.execute(
            "select * from read_parquet(?) where fact_table = ? and fact_id = ? "
            "order by " + LOCATOR_ORDER,
            [str(parquet), fact_table, fact_id],
        )
        return duckdb_rows(cursor)


def open_locator(path: Path) -> sqlite3.Connection:
    import sqlite3

    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        # A snapshot file is data, not code: never run schema-defined SQL functions or views
        # with side effects from an untrusted database file.
        connection.execute("PRAGMA trusted_schema=OFF")
    except BaseException:
        connection.close()
        raise
    connection.row_factory = sqlite3.Row
    return connection


def duckdb_rows(cursor: SqlConnection) -> list[JsonObject]:
    from datetime import date
    from decimal import Decimal

    def val(value: Any) -> Any:
        if isinstance(value, date):
            return value.isoformat()
        return float(value) if isinstance(value, Decimal) else value

    cols = [d[0] for d in cursor.description]
    return [{k: val(v) for k, v in zip(cols, row, strict=True)} for row in cursor.fetchall()]
