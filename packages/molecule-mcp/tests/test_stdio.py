from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from molecule_mcp.cli import main
from molecule_mcp.integrity import write_checksums
from molecule_mcp.server import Tools
from molecule_mcp.snapshot import ApiDirBackend

NDC = "00003089421"
REF = {"fact_table": "nadac_run", "fact_id": "example-rate-1"}
SOURCE = str(Path(__file__).resolve().parents[1] / "src")


def rpc(method: str, mid: int, **params: object) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}


def run_stdio(starter: Path, lines: list[object], *opts: str) -> list[Any]:
    code = (
        "import sys\n"
        "sys.modules['duckdb'] = None\n"
        "sys.modules['pyarrow'] = None\n"
        "from molecule_mcp.cli import main\n"
        "raise SystemExit(main())\n"
    )
    env = {**os.environ, "PYTHONPATH": SOURCE, "MOLECULE_MCP_API_DIR": str(starter)}
    result = subprocess.run(
        [sys.executable, "-c", code, "serve", *opts],
        env=env,
        input="".join(json.dumps(line) + "\n" for line in lines),
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert result.stderr == ""
    return [json.loads(line) for line in result.stdout.splitlines()]


def test_stdio_protocol_and_all_tools(starter: Path, tmp_path: Path) -> None:
    purple = tmp_path / "local.csv"
    purple.write_text(
        "FDA Purple Book – locally supplied\n\nBLA Number,Proprietary Name\n"
        "761052,Example biologic\n",
        encoding="cp1252",
    )
    calls: dict[str, dict[str, Any]] = {
        "resolve_ndc": {"ndc": "0003-0894-21"},
        "find_drug": {"query": "Eliquis"},
        "get_equivalents": {"ndc": NDC},
        "get_price": {"ndc": NDC, "as_of": "2026-11-18"},
        "get_changes": {"id": NDC, "since": "2026-10-01"},
        "cite_fact": REF,
        "hydrate_purple_book": {"bla_no": "BLA 761052"},
    }
    responses = run_stdio(
        starter,
        [
            rpc("initialize", 1, protocolVersion="2025-06-18"),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc("tools/list", 2),
            [rpc("ping", 3), {"jsonrpc": "2.0", "method": "ping"}],
            *[
                rpc("tools/call", i, name=name, arguments=args)
                for i, (name, args) in enumerate(calls.items(), start=4)
            ],
            rpc(
                "tools/call",
                11,
                name="hydrate_purple_book",
                arguments={"bla_no": "761052", "csv_path": "/another/file.csv"},
            ),
            [],
        ],
        "--purple-csv",
        str(purple),
    )
    assert responses[0]["result"]["protocolVersion"] == "2025-06-18"
    assert responses[0]["result"]["serverInfo"]["name"] == "molecule-mcp"
    assert {spec["name"] for spec in responses[1]["result"]["tools"]} == calls.keys()
    for spec in responses[1]["result"]["tools"]:
        assert spec["annotations"]["readOnlyHint"] is True
        assert spec["inputSchema"]["additionalProperties"] is False
        for prop in spec["inputSchema"]["properties"].values():
            assert isinstance(prop.get("description"), str) and len(prop["description"]) >= 20
    assert responses[2] == [{"jsonrpc": "2.0", "id": 3, "result": {}}]
    answers = {}
    for name, response in zip(calls, responses[3:-2], strict=True):
        result = response["result"]
        answer = result["structuredContent"]
        assert result["isError"] is False
        assert json.loads(result["content"][0]["text"]) == answer
        assert answer["status"] == "found"
        answers[name] = answer
    assert answers["resolve_ndc"]["ndc11"] == NDC
    assert answers["resolve_ndc"]["ingredient_name"] == "APIXABAN"
    assert answers["find_drug"]["results"][0]["matched_on"] == "brand_or_label_name:ELIQUIS"
    assert answers["get_equivalents"]["equivalents"][0]["te_code"] == "AB"
    assert answers["get_price"]["per_unit_literal"] == "10.25000"
    assert answers["get_price"]["citations"] == [REF]
    assert answers["get_changes"]["events"][1]["citation"] == REF
    locator = answers["cite_fact"]["locators"][0]
    assert (locator["file"], locator["row_no"], locator["locator"]) == (
        "nadac.csv",
        42,
        {"line": 42},
    )
    assert answers["hydrate_purple_book"]["rows"][0]["Proprietary Name"] == "Example biologic"
    assert responses[-2]["error"]["code"] == -32602
    assert responses[-1]["error"]["code"] == -32600


def test_protocol_negotiation_and_bad_calls(starter: Path) -> None:
    responses = run_stdio(
        starter,
        [
            rpc("initialize", 1, protocolVersion="2024-11-05"),
            rpc("initialize", 2, protocolVersion="2025-03-26"),
            rpc("initialize", 3, protocolVersion="unrecognized"),
            rpc("tools/list", 4),
            rpc("tools/call", 5, name="find_drug", arguments={"query": "Eliquis", "limit": True}),
            rpc("tools/call", 6, name="get_price", arguments={"ndc": 3089421}),
            rpc("tools/call", 7, name="hydrate_purple_book", arguments={"bla_no": "761052"}),
            [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
            rpc("missing/method", 8),
        ],
    )
    assert [r["result"]["protocolVersion"] for r in responses[:3]] == [
        "2024-11-05",
        "2025-03-26",
        "2025-11-25",
    ]
    assert len(responses[3]["result"]["tools"]) == 6
    assert [r["error"]["code"] for r in responses[4:]] == [-32602, -32602, -32602, -32601]


def test_starter_unresolved_pointers(starter: Path) -> None:
    backend = ApiDirBackend(starter)
    tools = Tools(backend)
    outside = tools.resolve_ndc("99999-9999-99")
    assert outside["status"] == "unresolved"
    assert outside["commercial_feed"] == {
        "scope": "starter_snapshot",
        "upgrade_url": "https://moleculelineage.com/data/",
        "detail": "This NDC is outside the local starter snapshot. Subscribe to the full "
        "rights-cleared commercial snapshot (39,000+ benchmarked NDCs, 820,000+ dated CMS "
        "NADAC intervals, 38 Parquet views, and 2,500+ ingredient JSON documents) at "
        "https://moleculelineage.com/data/.",
    }
    future = tools.get_price(NDC, "2026-11-19")
    assert future["status"] == "unresolved"
    assert future["commercial_feed"]["scope"] == "starter_snapshot"
    absent = tools.get_price(NDC, "2026-01-01")
    assert absent["status"] == "not_found"
    assert "commercial_feed" not in absent
    assert "commercial_feed" not in tools.resolve_ndc("not an NDC")
    backend.close()


def test_complete_snapshot_distinguishes_missing_files(starter: Path) -> None:
    manifest = starter / "manifest.json"
    value = json.loads(manifest.read_text())
    del value["scope"]
    value["docs"].update(ndc_complete=True, ndc_universe=1)
    manifest.write_text(json.dumps(value), encoding="utf-8")
    write_checksums(starter)
    (starter / "ndc" / f"{NDC}.json").unlink()
    backend = ApiDirBackend(starter)
    tools = Tools(backend)
    assert tools.resolve_ndc("99999-9999-99")["status"] == "not_found"
    assert tools.resolve_ndc(NDC)["status"] == "unresolved"
    backend.close()


def test_doctor_and_local_purple_cli(
    starter: Path,
    tmp_path: Path,
    capsys: Any,
) -> None:
    assert main(["doctor", "--api-dir", str(starter)]) == 0
    good = capsys.readouterr().out
    for line in (
        "Release ID: test-starter-1",
        "Drug count: 1",
        "NDC doc count: 1",
        "SHA256SUMS: PASS",
        "Rights check: PASS",
    ):
        assert line in good
    path = starter / "index" / "drugs.json"
    path.write_text('["fda_purple_book"]', encoding="utf-8")
    assert main(["doctor", "--api-dir", str(starter)]) == 1
    output = capsys.readouterr().out
    assert "SHA256SUMS: FAIL" in output
    assert "Rights check: FAIL" in output
    purple = tmp_path / "local.csv"
    purple.write_text("BLA Number,Proprietary Name\n01234,Local\n", encoding="utf-8")
    assert main(["hydrate-purple", "--csv", str(purple), "--bla", "1234"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "found"


def test_snapshot_dir_flag_and_missing_doctor_message(
    starter: Path,
    tmp_path: Path,
    capsys: Any,
) -> None:
    assert main(["doctor", "--snapshot-dir", str(starter)]) == 0
    assert "SHA256SUMS: PASS" in capsys.readouterr().out

    missing = tmp_path / "absent"
    assert main(["doctor", "--snapshot-dir", str(missing)]) == 1
    out = capsys.readouterr().out
    assert "No local snapshot found" in out
    assert "https://moleculelineage.com/api/mcp" in out
    assert "sync-commercial" in out


def _serve_text(starter: Path, text: str) -> list[Any]:
    from io import StringIO

    from molecule_mcp.server import Server

    snapshot = ApiDirBackend(starter)
    out = StringIO()
    try:
        Server(Tools(snapshot, None)).serve(StringIO(text), out)
    finally:
        snapshot.close()
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_stdio_bounds_lines_batches_and_nesting(starter: Path) -> None:
    from molecule_mcp.server import MAX_BATCH_ITEMS, MAX_STDIO_LINE_BYTES

    assert MAX_STDIO_LINE_BYTES == 1_048_576
    assert MAX_BATCH_ITEMS == 32
    ping = rpc("ping", 9)
    ok = _serve_text(starter, json.dumps([rpc("ping", i) for i in range(32)]) + "\n")
    assert len(ok) == 1
    assert len(ok[0]) == 32
    for batch in ([], [rpc("ping", i) for i in range(33)]):
        (got,) = _serve_text(starter, json.dumps(batch) + "\n")
        assert got["id"] is None
        assert got["error"]["code"] == -32600

    huge = '{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + "x" * MAX_STDIO_LINE_BYTES + '"}\n'
    got = _serve_text(starter, huge + json.dumps(ping) + "\n")
    assert got[0]["error"]["code"] == -32600
    assert got[1] == {"jsonrpc": "2.0", "id": 9, "result": {}}

    deep = "[" * 200_000 + "]" * 200_000
    got = _serve_text(starter, deep + "\n" + json.dumps(ping) + "\n")
    assert got[0]["error"]["code"] == -32700
    assert got[1]["id"] == 9


def test_stdio_undecodable_bytes_are_a_parse_error(starter: Path) -> None:
    """Bytes that are not UTF-8 reach the loop as surrogateescape text: a -32700 parse error, and
    the loop goes on (in-process, over both servers, and through a real stdin pipe)."""
    from io import StringIO

    from molecule_mcp import REMOTE_ENDPOINT, remote

    ping = json.dumps(rpc("ping", 9)) + "\n"
    bad = b"\xff\n".decode("utf-8", "surrogateescape")
    for text in (bad + ping, b"\xff".decode("utf-8", "surrogateescape")):
        got = _serve_text(starter, text)
        assert got[0] == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "parse error"},
        }
        assert got[1:] in ([], [{"jsonrpc": "2.0", "id": 9, "result": {}}])
    out = StringIO()
    remote.serve_remote(StringIO(bad), out, REMOTE_ENDPOINT)
    (got,) = [json.loads(line) for line in out.getvalue().splitlines()]
    assert got["id"] is None and got["error"]["code"] == -32700
    code = (
        "import sys\n"
        "sys.stdin.reconfigure(errors='surrogateescape')\n"
        "from molecule_mcp.cli import main\n"
        "raise SystemExit(main())\n"
    )
    env = {**os.environ, "PYTHONPATH": SOURCE, "MOLECULE_MCP_API_DIR": str(starter)}
    result = subprocess.run(
        [sys.executable, "-c", code, "serve"],
        env=env,
        input=b"\xff\n" + ping.encode(),
        capture_output=True,
        check=True,
        timeout=10,
    )
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert [m["id"] for m in lines] == [None, 9]
    assert lines[0]["error"]["code"] == -32700


def test_snapshot_sqlite_connections_distrust_the_schema(tmp_path: Path) -> None:
    import sqlite3

    from molecule_mcp.snapshot import open_locator

    db = tmp_path / "locator.sqlite"
    sqlite3.connect(db).close()
    connection = open_locator(db)
    try:
        assert connection.execute("PRAGMA trusted_schema").fetchone()[0] == 0
    finally:
        connection.close()
