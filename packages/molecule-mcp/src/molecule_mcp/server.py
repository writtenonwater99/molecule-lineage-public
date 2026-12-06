"""MCP tool semantics of the hosted Molecule Lineage server, over standalone backends."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import IO, Any

from . import SERVER_NAME, SERVER_VERSION
from .purple import hydrate_purple_book
from .snapshot import ApiDirBackend, Backend, SnapshotError, equivalence_key

MAX_STDIO_LINE_BYTES = 1_048_576
MAX_BATCH_ITEMS = 32

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
FOUND, NOT_FOUND, UNRESOLVED = "found", "not_found", "unresolved"
UPGRADE_URL = "https://moleculelineage.com/data/"


def _commercial_feed(reason: str) -> dict[str, str]:
    return {
        "scope": "starter_snapshot",
        "upgrade_url": UPGRADE_URL,
        "detail": f"{reason} Subscribe to the full rights-cleared commercial snapshot "
        f"(39,000+ benchmarked NDCs, 820,000+ dated CMS NADAC intervals, 38 Parquet views, "
        f"and 2,500+ ingredient JSON documents) at {UPGRADE_URL}.",
    }


def ndc_formatted(ndc11: str) -> str:
    return f"{ndc11[:5]}-{ndc11[5:9]}-{ndc11[9:]}" if len(ndc11) == 11 else ndc11


def covers(item: dict[str, Any], as_of: date) -> bool:
    """Whether a dated fact holds on `as_of` (valid_from <= as_of < valid_to)."""
    vf, vt = item.get("valid_from"), item.get("valid_to")
    if vf is not None and date.fromisoformat(str(vf)) > as_of:
        return False
    return vt is None or as_of < date.fromisoformat(str(vt))


def ndc_candidates(raw: str) -> tuple[list[str], str | None]:
    """NDC-11 readings of a user's NDC string, or ([], reason). Hyphenated 10-digit forms are
    exact (4-4-2, 5-3-2 and 5-4-1 pad the short segment); a bare 10-digit string has three
    readings."""
    s = raw.strip()
    if re.fullmatch(r"\d{5}-\d{4}-\d{2}|\d{11}", s, re.ASCII):
        return [s.replace("-", "")], None
    m = re.fullmatch(r"(\d{4,5})-(\d{3,4})-(\d{1,2})", s, re.ASCII)
    if m:
        a, b, c = m.groups()
        if len(a) + len(b) + len(c) != 10:
            return [], f"{raw!r} is not a 10- or 11-digit NDC"
        return [a.zfill(5) + b.zfill(4) + c.zfill(2)], None
    if re.fullmatch(r"\d{10}", s, re.ASCII):
        return (
            [
                "0" + s,  # 4-4-2
                s[:5] + "0" + s[5:],  # 5-3-2
                s[:9] + "0" + s[9:],  # 5-4-1
            ],
            None,
        )
    return [], f"{raw!r} is not an NDC (10 or 11 digits, optionally hyphenated)"


def _parse_date(v: Any) -> date | None:
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _cite(item: dict[str, Any]) -> dict[str, Any] | None:
    if item.get("fact_table") and item.get("fact_id"):
        return {"fact_table": item["fact_table"], "fact_id": item["fact_id"]}
    return None


def _cites(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    seen: set[tuple[str, str]] = set()
    for i in items:
        c = _cite(i)
        if c and (c["fact_table"], c["fact_id"]) not in seen:
            seen.add((c["fact_table"], c["fact_id"]))
            out.append(c)
    return out


class Tools:
    def __init__(self, backend: Backend, purple_csv: Path | None = None) -> None:
        self.b = backend
        self.purple_csv = purple_csv

    def _meta(self, status: str, **kw: Any) -> dict[str, Any]:
        return {
            "status": status,
            "release_id": self.b.release_id,
            "snapshot_as_of": self.b.as_of,
            **kw,
        }

    def _ndc(self, ndc: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """(document, None) or (None, the not_found / unresolved answer)."""
        cands, why = ndc_candidates(ndc)
        if why:
            return None, self._meta(NOT_FOUND, query=ndc, reason=why)
        hits = [(c, d) for c in cands if (d := self.b.ndc_doc(c)) is not None]
        incomplete = not self.b.ndc_complete()
        missing = len(hits) < len(cands) and not incomplete and self.b.expected_missing_ndc(cands)
        if len(hits) == 1 and len(cands) > 1 and (incomplete or missing):
            # the other readings may exist outside this limited snapshot: never pick one
            return None, self._meta(
                UNRESOLVED,
                query=ndc,
                reason="a bare 10-digit NDC has several readings and this snapshot exported a "
                "limited set of NDC documents; give it hyphenated",
                candidates=[ndc_formatted(c) for c in cands],
            )
        if len(hits) == 1:
            return hits[0][1], None
        if len(hits) > 1:
            return None, self._meta(
                UNRESOLVED,
                query=ndc,
                reason="a bare 10-digit NDC matches several NDC-11s; give it hyphenated",
                candidates=[ndc_formatted(c) for c, _ in hits],
            )
        if incomplete or missing:
            return None, self._meta(
                UNRESOLVED,
                query=ndc,
                reason=(
                    "this snapshot exported a limited set of NDC documents"
                    if incomplete
                    else "the snapshot's checksum inventory lists an NDC document that is missing"
                ),
                candidates=[ndc_formatted(c) for c in cands],
                **(
                    {
                        "commercial_feed": _commercial_feed(
                            "This NDC is outside the local starter snapshot."
                        )
                    }
                    if incomplete
                    else {}
                ),
            )
        return None, self._meta(
            NOT_FOUND,
            query=ndc,
            reason="no package, NADAC, shortage or IRA record for this NDC in the snapshot",
            candidates=[ndc_formatted(c) for c in cands],
        )

    def _ingredient_name(self, ingredient_id: str | None) -> str | None:
        if not ingredient_id:
            return None
        for r in self.b.drug_index():
            if r["ingredient_id"] == ingredient_id:
                return str(r["name"])
        return None

    def resolve_ndc(self, ndc: str) -> dict[str, Any]:
        doc, miss = self._ndc(ndc)
        if doc is None:
            return miss or {}
        pk = doc.get("packages", [])
        current = [p for p in pk if p.get("valid_to") is None]
        return self._meta(
            FOUND,
            query=ndc,
            ndc11=doc["ndc11"],
            ndc_formatted=doc["ndc_formatted"],
            proprietary_name=doc.get("proprietary_name"),
            family_id=doc.get("family_id"),
            ingredient_id=doc.get("ingredient_id"),
            ingredient_name=self._ingredient_name(doc.get("ingredient_id")),
            current_packages=current,
            package_history=len(pk),
            has_nadac=bool(doc.get("nadac")),
            citations=_cites(current or pk[-1:]),
        )

    def find_drug(self, query: str, limit: int = 10) -> dict[str, Any]:
        q = " ".join(str(query).lower().split())
        if len(q) < 2:
            return self._meta(NOT_FOUND, query=query, reason="query too short", results=[])
        ranked: list[tuple[int, str, dict[str, Any], str]] = []
        for r in self.b.drug_index():
            fields = [("name", str(r["name"])), ("slug", str(r["slug"]))]
            fields += [("brand_or_label_name", str(n)) for n in r.get("names", [])]
            best: tuple[int, str] | None = None
            for kind, text in fields:
                t = text.lower()
                rank = 0 if t == q else 1 if t.startswith(q) else 2 if q in t else None
                if rank is not None and (best is None or rank < best[0]):
                    best = (rank, f"{kind}:{text}")
            if best is not None:
                ranked.append((best[0], str(r["name"]).lower(), r, best[1]))
        ranked.sort(key=lambda x: (x[0], len(x[1]), x[1]))
        results = [
            {
                "ingredient_id": r["ingredient_id"],
                "name": r["name"],
                "slug": r["slug"],
                "kind": r.get("kind"),
                "matched_on": m,
                "match": ("exact", "prefix", "substring")[rank],
                "families": r.get("families", []),
            }
            for rank, _n, r, m in ranked[: max(1, min(int(limit), 50))]
        ]
        if not results:
            return self._meta(
                NOT_FOUND,
                query=query,
                reason="no ingredient or printed name contains it",
                results=[],
            )
        return self._meta(FOUND, query=query, results=results, total_matches=len(ranked))

    def get_equivalents(self, ndc: str) -> dict[str, Any]:
        doc, miss = self._ndc(ndc)
        if doc is None:
            return miss or {}
        current = [
            p
            for p in doc.get("packages", [])
            if p.get("valid_to") is None and p.get("evidence") == "evidenced"
        ]
        if not current:
            return self._meta(
                UNRESOLVED,
                ndc11=doc["ndc11"],
                reason="the NDC has no current evidenced product assignment",
            )
        eq = sorted(doc.get("equivalents", []), key=equivalence_key)
        if not eq:
            return self._meta(
                UNRESOLVED,
                ndc11=doc["ndc11"],
                product_ids=sorted({str(p["product_id"]) for p in current}),
                reason="the product has no current Orange Book A-rated TE code; equivalence is "
                "not established either way",
            )
        return self._meta(
            FOUND,
            ndc11=doc["ndc11"],
            product_ids=sorted({str(p["product_id"]) for p in current}),
            equivalents=eq,
            ab_rated_others=len({(e["appl_type"], e["appl_no"]) for e in eq if not e["is_self"]}),
            citations=_cites(eq),
        )

    def get_price(self, ndc: str, as_of: str | None = None) -> dict[str, Any]:
        doc, miss = self._ndc(ndc)
        if doc is None:
            return miss or {}
        snap = _parse_date(self.b.as_of)
        day = _parse_date(as_of) if as_of else snap
        if as_of and day is None:
            return self._meta(NOT_FOUND, ndc11=doc["ndc11"], reason=f"bad as_of {as_of!r}")
        if day is None:
            return self._meta(UNRESOLVED, ndc11=doc["ndc11"], reason="snapshot has no as-of date")
        if snap is not None and day > snap:
            feed = {}
            if not self.b.ndc_complete():
                feed["commercial_feed"] = _commercial_feed(
                    "This date is after the newest published NADAC week "
                    "in the local starter snapshot."
                )
            return self._meta(
                UNRESOLVED,
                ndc11=doc["ndc11"],
                as_of=day.isoformat(),
                reason=f"as_of is after the snapshot's newest NADAC week {snap.isoformat()}",
                **feed,
            )
        hits = [r for r in doc.get("nadac", []) if covers(r, day)]
        if not hits:
            return self._meta(
                NOT_FOUND,
                ndc11=doc["ndc11"],
                as_of=day.isoformat(),
                reason="CMS published no NADAC rate for this NDC covering that date",
                nadac_history_runs=len(doc.get("nadac", [])),
            )
        r = hits[-1]
        return self._meta(
            FOUND,
            ndc11=doc["ndc11"],
            as_of=day.isoformat(),
            benchmark="NADAC",
            per_unit=r["per_unit"],
            per_unit_literal=r["per_unit_literal"],
            pricing_unit=r["pricing_unit"],
            class_rate=r["class_rate"],
            effective_date=r["effective_date"],
            valid_from=r["valid_from"],
            valid_to=r["valid_to"],
            citations=_cites([r]),
        )

    def get_changes(self, id: str, since: str, until: str | None = None) -> dict[str, Any]:
        lo = _parse_date(since)
        hi = _parse_date(until) if until else None
        if lo is None or (until and hi is None):
            return self._meta(NOT_FOUND, id=id, reason="since/until must be YYYY-MM-DD")
        hi = hi or (_parse_date(self.b.as_of) or date.max)

        def inside(v: Any) -> bool:
            d = _parse_date(v)
            return d is not None and lo <= d <= hi

        events: list[dict[str, Any]] = []

        def add(d: Any, kind: str, item: dict[str, Any], summary: str) -> None:
            events.append({"date": d, "kind": kind, "summary": summary, "citation": _cite(item)})

        if str(id).startswith("ing_"):
            doc = self.b.drug_doc(str(id))
            if doc is None:
                return self._meta(NOT_FOUND, id=id, reason="no such ingredient in the snapshot")
            for a in doc["approvals"]:
                if inside(a["date"]):
                    add(
                        a["date"],
                        "approval",
                        a,
                        f"{a['kind']} {a['appl_type']}{a['appl_no']} {a.get('product_no') or ''}",
                    )
            for sec, label in (
                ("te_assignments", "te_code"),
                ("patents", "patent"),
                ("exclusivities", "exclusivity"),
                ("products", "product"),
            ):
                for r in doc[sec]:
                    what = (
                        r.get("te_code")
                        or r.get("patent_no")
                        or r.get("code")
                        or r.get("product_id")
                    )
                    if inside(r.get("valid_from")):
                        add(
                            r["valid_from"],
                            f"{label}_listed",
                            r,
                            f"{label} {what} listed on {r.get('product_id')}",
                        )
                    if inside(r.get("valid_to")):
                        add(
                            r["valid_to"],
                            f"{label}_removed",
                            r,
                            f"{label} {what} no longer listed on {r.get('product_id')}",
                        )
            subject = {"ingredient_id": id, "name": doc["ingredient"]["name"]}
        else:
            ndoc, miss = self._ndc(str(id))
            if ndoc is None:
                return miss or {}
            prev: dict[str, Any] | None = None
            for r in ndoc["nadac"]:
                if inside(r["valid_from"]):
                    was = f" from {prev['per_unit_literal']}" if prev else ""
                    add(
                        r["valid_from"],
                        "nadac_rate",
                        r,
                        f"NADAC {r['per_unit_literal']} per {r['pricing_unit']}{was}",
                    )
                prev = r
            for r in ndoc["shortages"]:
                if inside(r.get("update_date")):
                    add(
                        r["update_date"],
                        "shortage_update",
                        r,
                        f"FDA shortage {r['status']} {r.get('availability') or ''}".strip(),
                    )
            for r in ndoc["packages"]:
                if inside(r.get("valid_from")):
                    add(
                        r["valid_from"],
                        "package_assigned",
                        r,
                        f"{r['package_id']} assigned to {r.get('product_id')}",
                    )
                if inside(r.get("valid_to")):
                    add(
                        r["valid_to"],
                        "package_ended",
                        r,
                        f"{r['package_id']} assignment to {r.get('product_id')} ended",
                    )
            for r in ndoc["ira"]:
                if inside(r.get("valid_from")):
                    add(
                        r["valid_from"],
                        "ira_mfp_effective",
                        r,
                        f"IRA {r.get('cms_name')} MFP effective",
                    )
            subject = {"ndc11": ndoc["ndc11"]}
        events.sort(key=lambda e: (str(e["date"]), e["kind"], e["summary"]))
        return self._meta(
            FOUND if events else NOT_FOUND,
            **subject,
            since=lo.isoformat(),
            until=hi.isoformat() if hi != date.max else None,
            events=events,
            **({} if events else {"reason": "no recorded change in the window"}),
        )

    def cite_fact(self, fact_table: str, fact_id: str) -> dict[str, Any]:
        rows = self.b.locate(str(fact_table), str(fact_id))
        if not rows:
            return self._meta(
                NOT_FOUND,
                fact_table=fact_table,
                fact_id=fact_id,
                reason="no locator for this fact in the API snapshot",
            )
        for r in rows:
            if isinstance(r.get("locator_json"), str):
                try:
                    r["locator"] = json.loads(r["locator_json"])
                except ValueError:
                    pass
        return self._meta(FOUND, fact_table=fact_table, fact_id=fact_id, locators=rows)

    def hydrate_purple_book(self, bla_no: str) -> dict[str, Any]:
        if self.purple_csv is None:
            return self._meta(
                UNRESOLVED,
                bla_no=bla_no,
                reason="start the server with --purple-csv <your FDA download>",
            )
        return hydrate_purple_book(self.purple_csv, bla_no)


READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_NDC_PROP: dict[str, Any] = {
    "type": "string",
    "description": "US package National Drug Code (NDC) string, 10 or 11 digits, hyphenated "
    '(e.g. "00003-0894-21" or "3-0894-21") or plain 11-digit ("00003089421").',
}
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "resolve_ndc",
        "description": "Resolve an NDC (10 or 11 digits, hyphenated or not) to its package, "
        "version and ingredient. Returns status not_found/unresolved instead of guessing.",
        "annotations": READ_ONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {"ndc": _NDC_PROP},
            "required": ["ndc"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find_drug",
        "description": "Find ingredients by name, slug or printed brand/label name (exact, prefix "
        "or substring match only; no fuzzy guesses).",
        "annotations": READ_ONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Ingredient name, URL slug or FDA-listed brand/label name "
                    '(at least 2 characters, e.g. "apixaban" or "Eliquis").',
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Maximum number of matching ingredients to return (default 10).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_equivalents",
        "description": "Orange Book A-rated therapeutic equivalents of the product behind an NDC.",
        "annotations": READ_ONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {"ndc": _NDC_PROP},
            "required": ["ndc"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_price",
        "description": "The CMS NADAC per-unit rate of an NDC in effect on a date (default: the "
        "snapshot's newest published week), with its citation.",
        "annotations": READ_ONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ndc": _NDC_PROP,
                "as_of": {
                    "type": "string",
                    "format": "date",
                    "description": "Optional ISO-8601 date (YYYY-MM-DD) for historical NADAC "
                    "lookup; defaults to the snapshot's newest published week.",
                },
            },
            "required": ["ndc"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_changes",
        "description": "Dated changes for an NDC (NADAC rate, shortage, package, IRA) or an "
        "ingredient id ing_... (approvals, TE codes, patents, exclusivities, products) in "
        "[since, until].",
        "annotations": READ_ONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "US package NDC string (10 or 11 digits) or Molecule "
                    'ingredient identifier ("ing_...").',
                },
                "since": {
                    "type": "string",
                    "format": "date",
                    "description": "Inclusive start date (YYYY-MM-DD) of the change window.",
                },
                "until": {
                    "type": "string",
                    "format": "date",
                    "description": "Optional inclusive end date (YYYY-MM-DD) of the change window.",
                },
            },
            "required": ["id", "since"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cite_fact",
        "description": "Source file, row and occurrence of a fact (fact_table + fact_id from any "
        "answer's citations).",
        "annotations": READ_ONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "fact_table": {
                    "type": "string",
                    "description": 'Fact table name from a response citation (e.g. "nadac_run").',
                },
                "fact_id": {
                    "type": "string",
                    "description": "Fact identifier from a response citation.",
                },
            },
            "required": ["fact_table", "fact_id"],
            "additionalProperties": False,
        },
    },
]
PURPLE_SPEC: dict[str, Any] = {
    "name": "hydrate_purple_book",
    "description": "Rows for one BLA from the user's own local FDA Purple Book CSV (configured at "
    "server start; Purple Book data is never in the API snapshot).",
    "annotations": READ_ONLY_ANNOTATIONS,
    "inputSchema": {
        "type": "object",
        "properties": {
            "bla_no": {
                "type": "string",
                "description": "Biologics License Application number "
                '(e.g. "761052" or "BLA 761052").',
            }
        },
        "required": ["bla_no"],
        "additionalProperties": False,
    },
}


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Server:
    def __init__(self, tools: Tools) -> None:
        self.tools = tools
        self.specs = TOOL_SPECS + ([PURPLE_SPEC] if tools.purple_csv is not None else [])
        self.calls: dict[str, Callable[..., dict[str, Any]]] = {
            s["name"]: getattr(tools, s["name"]) for s in self.specs
        }
        self.schemas = {s["name"]: s["inputSchema"] for s in self.specs}

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in self.calls:
            raise RpcError(-32602, f"unknown tool {name!r}")
        schema = self.schemas[name]
        props = schema["properties"]
        missing = [k for k in schema.get("required", []) if k not in args]
        extra = [k for k in args if k not in props]
        if missing or extra:
            raise RpcError(-32602, f"{name}: missing {missing}, unknown {extra}")
        for key, value in args.items():
            if props[key]["type"] == "integer":
                if type(value) is not int or value < props[key]["minimum"]:
                    raise RpcError(-32602, f"{key} must be a positive integer")
            elif not isinstance(value, str):
                raise RpcError(-32602, f"{key} must be a string")
        backend = self.tools.b
        if isinstance(backend, ApiDirBackend):
            backend.refresh()
        result = self.calls[name](**args)
        if isinstance(backend, ApiDirBackend):
            backend.verify_revision()
        return {
            "content": [
                {"type": "text", "text": json.dumps(result, sort_keys=True, allow_nan=False)}
            ],
            "structuredContent": result,
            "isError": False,
        }

    def handle(self, msg: Any) -> dict[str, Any] | None:
        """One JSON-RPC message -> its response (None for a notification)."""
        if (
            not isinstance(msg, dict)
            or msg.get("jsonrpc") != "2.0"
            or not isinstance(msg.get("method"), str)
        ):
            return _error(None, -32600, "invalid request")
        mid = msg.get("id")
        if mid is not None and type(mid) not in (int, str):
            return _error(None, -32600, "invalid request ID")
        is_note = "id" not in msg
        try:
            params = msg.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(-32602, "params must be an object")
            result = self.dispatch(msg["method"], params)
        except RpcError as e:
            return None if is_note else _error(mid, e.code, e.message)
        except SnapshotError as e:
            return None if is_note else _error(mid, -32603, str(e))
        except Exception:  # noqa: BLE001 - a tool failure is reported, without exposing local data
            return None if is_note else _error(mid, -32603, "internal error during tool call")
        if is_note:
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            asked = str(params.get("protocolVersion", ""))
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": "Answer drug, NDC and price questions only from these tools; "
                "relay status not_found / unresolved as such and cite facts with cite_fact.",
            }
        if method in ("notifications/initialized", "notifications/cancelled"):
            return {}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.specs}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(args, dict):
                raise RpcError(-32602, "tools/call needs name and arguments")
            return self.call_tool(name, args)
        raise RpcError(-32601, f"method not found: {method}")

    def serve(self, stdin: IO[str], stdout: IO[str]) -> None:
        def send(value: object) -> None:
            stdout.write(json.dumps(value) + "\n")
            stdout.flush()

        while line := stdin.readline(MAX_STDIO_LINE_BYTES + 1):
            try:
                size = len(line.encode("utf-8"))
            except UnicodeError:  # undecodable input (surrogateescape bytes) is not JSON text
                while line and not line.endswith("\n"):
                    line = stdin.readline(MAX_STDIO_LINE_BYTES + 1)
                send(_error(None, -32700, "parse error"))
                continue
            if len(line) > MAX_STDIO_LINE_BYTES or size > MAX_STDIO_LINE_BYTES + 1:
                # drain the rest of the oversized line without buffering it
                while line and not line.endswith("\n"):
                    line = stdin.readline(MAX_STDIO_LINE_BYTES + 1)
                send(_error(None, -32600, "request too large"))
                continue
            if not line.strip():
                continue
            try:
                msg = json.loads(line, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                resp: dict[str, Any] | None = _error(None, -32700, "parse error")
            else:
                if isinstance(msg, list):
                    if not msg or len(msg) > MAX_BATCH_ITEMS:
                        send(_error(None, -32600, "invalid request: batch must hold 1-32 items"))
                        continue
                    batch = [r for m in msg if (r := self.handle(m)) is not None]
                    if batch:
                        send(batch)
                    continue
                resp = self.handle(msg)
            if resp is not None:
                send(resp)


def _error(mid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _reject_constant(value: str) -> None:
    raise ValueError(f"{value} is not a JSON constant")
