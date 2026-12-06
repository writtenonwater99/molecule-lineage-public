"""Read locally supplied FDA Purple Book CSVs."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

_FOUND, _NOT_FOUND, _UNRESOLVED = "found", "not_found", "unresolved"


def _norm_bla(v: str) -> str:
    d = re.sub(r"\D", "", str(v))
    return d.lstrip("0") or "0"


def hydrate_purple_book(csv_path: Path, bla_no: str) -> dict[str, Any]:
    """Rows of a user's own FDA Purple Book CSV download for one BLA. The file may carry title,
    caption and note records before and between sections (FDA's layouts since 2020); the header
    is the first record with a 'BLA Number' cell, and data records are those of its width.
    Purple Book values never enter the API snapshot: this reads only the local file."""
    p = Path(csv_path)
    if not p.is_file():
        return {"status": _NOT_FOUND, "bla_no": bla_no, "reason": f"no file {p}"}
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    header: list[str] | None = None
    want = _norm_bla(bla_no)
    rows: list[dict[str, str]] = []
    for rec in csv.reader(io.StringIO(text)):
        cells = [c.strip() for c in rec]
        if header is None:
            if "BLA Number" in cells:
                header = cells
            continue
        if len(cells) != len(header) or cells == header:
            continue
        row = {h or "code": c for h, c in zip(header, cells, strict=True) if c}
        if _norm_bla(row.get("BLA Number", "")) == want:
            rows.append(row)
    if header is None:
        return {
            "status": _UNRESOLVED,
            "bla_no": bla_no,
            "reason": "no 'BLA Number' header record: not a Purple Book CSV download",
        }
    base = {
        "bla_no": bla_no,
        "source": f"local file {p.name} (your Purple Book download; not redistributed)",
    }
    if not rows:
        return {"status": _NOT_FOUND, **base, "reason": "no row for this BLA in the file"}
    return {"status": _FOUND, **base, "rows": rows}
