import json
import os
import runpy
import subprocess
import sys

import pytest
from rdflib import BNode

from test_queries import EXAMPLE, MULTI, ONTOLOGY, Q1, Q2, Q3, Q4, ROOT, SHAPES
from grounded_memory_store.queries import load_graph


def cli(*args):
    return subprocess.run([sys.executable, "-m", "grounded_memory_store", *args],
                          text=True, capture_output=True, cwd=ROOT)


def test_cli_parity_roundtrip(tmp_path):
    output = tmp_path / "rdflib.json"
    tg = tmp_path / "tg"
    tg.mkdir()
    args = ("query", "--ontology", ONTOLOGY, "--data", EXAMPLE, "--data", MULTI)
    run = cli(*args, "--out", output)
    assert run.returncode == 0, run.stderr
    stdout = cli(*args)
    assert stdout.stdout == output.read_text(encoding="utf-8")
    results = json.loads(stdout.stdout)
    for name, rows in results.items():
        text = "No results.\n" if not rows else json.dumps([
            {column: str(value) for column, value in row.items()} for row in reversed(rows)
        ])
        (tg / f"{name}.json").write_text(text, encoding="utf-8")

    parity_args = ("check-parity", "--rdflib", output, "--trustgraph-dir", tg)
    run = cli(*parity_args)
    assert run.returncode == 0, run.stderr
    assert "Parity OK" in run.stdout
    (tg / f"{Q1}.json").write_text("[]", encoding="utf-8")
    (tg / f"{Q3}.json").unlink()
    run = cli(*parity_args)
    assert run.returncode == 1
    assert json.loads(run.stderr) == {Q1: {"missing": results[Q1], "unexpected": []},
                                      Q3: {"error": "Missing output"}}


def test_cli_parity_rejects_empty_evidence_cells(tmp_path):
    output = tmp_path / "rdflib.json"
    tg = tmp_path / "tg"
    tg.mkdir()
    run = cli("query", "--ontology", ONTOLOGY, "--data", EXAMPLE, "--out", output)
    assert run.returncode == 0, run.stderr
    results = json.loads(output.read_text(encoding="utf-8"))

    expected = {}
    for name, rows in results.items():
        live_rows = [{column: str(value) for column, value in row.items()} for row in rows]
        if name in (Q1, Q2):
            index = next(i for i, row in enumerate(rows) if "quote" in row and "source" in row)
            live_rows[index].update(quote="", source="")
            expected[name] = {
                "missing": [rows[index]],
                "unexpected": [{key: value for key, value in rows[index].items()
                                if key not in ("quote", "source")}],
            }
        (tg / f"{name}.json").write_text(json.dumps(live_rows), encoding="utf-8")

    run = cli("check-parity", "--rdflib", output, "--trustgraph-dir", tg)
    assert run.returncode == 1
    assert json.loads(run.stderr) == expected


def test_offline_script_and_unchecked_policy(tmp_path):
    script = ROOT / "scripts/load_and_verify.sh"
    env = {**os.environ, "OUT": str(tmp_path), "PY": sys.executable}
    env.pop("TRUSTGRAPH_TOKEN", None)
    env.pop("ENGRAM_ONTOLOGY_DIR", None)
    run = subprocess.run([script, "--rdflib-only", EXAMPLE, MULTI], cwd=tmp_path,
                         env=env, text=True, capture_output=True)
    assert run.returncode == 0, run.stderr
    assert "Offline verification passed" in run.stdout
    baseline, = tmp_path.glob("run.*/rdflib.json")
    results = json.loads(baseline.read_text(encoding="utf-8"))
    assert results[Q3] == []
    assert results[Q4] == [{"engrams": 5, "evidenceSegments": 7, "rejectedClaims": 4}]
    unchecked = tmp_path / "unchecked.ttl"
    unchecked.write_text(MULTI.read_text(encoding="utf-8").replace("eng:verbatim", "eng:unchecked", 1),
                         encoding="utf-8")
    run = subprocess.run([script, "--rdflib-only", unchecked], cwd=tmp_path,
                         env=env, text=True, capture_output=True)
    assert run.returncode == 1
    assert "Conforms: True" in run.stdout
    assert "Unsupported citations" in run.stderr


def test_invalid_shacl_cli(tmp_path):
    invalid = tmp_path / "invalid.ttl"
    invalid.write_text(MULTI.read_text(encoding="utf-8").replace("eng:immutable true", "eng:immutable false"),
                       encoding="utf-8")
    run = cli("validate", "--ontology", ONTOLOGY, "--shapes", SHAPES, "--data", invalid)
    assert run.returncode == 1
    assert "Conforms: False" in run.stdout


def test_transport_preparation_and_export_guard(tmp_path):
    script = ROOT / "scripts/_trustgraph.py"
    transport = tmp_path / "transport"
    transport.mkdir()

    def helper(*args):
        return subprocess.run([sys.executable, script, *args], capture_output=True, text=True, check=True)

    helper("prepare", transport, ONTOLOGY, EXAMPLE, MULTI)
    files = sorted(transport.glob("*.ttl"))
    first = [set(load_graph([file])) for file in files]
    helper("prepare", transport, ONTOLOGY, EXAMPLE, MULTI)
    assert first == [set(load_graph([file])) for file in files]
    assert len(files) == 3
    union = load_graph(files)
    assert not any(isinstance(term, BNode) for triple in union for term in triple)
    assert len(union) == len(load_graph([ONTOLOGY, EXAMPLE, MULTI]))
    exported = tmp_path / "export.ttl"
    union.serialize(exported, format="turtle")
    run = helper("check-export", exported, transport)
    assert "Export matches" in run.stdout
    exported.write_text("", encoding="utf-8")
    run = subprocess.run([sys.executable, script, "check-export", exported, transport], capture_output=True, text=True)
    assert run.returncode == 1
    assert "Export differs" in run.stderr


@pytest.mark.parametrize("visible", [True, False])
def test_visibility_poll_retries_and_has_deadline(tmp_path, monkeypatch, visible):
    helper = runpy.run_path(str(ROOT / "scripts/_trustgraph.py"))
    poll = helper["wait_until_visible"]
    now = 0
    queries = []
    expected = {"engrams": 1, "evidenceSegments": 0, "rejectedClaims": 0}
    baseline = tmp_path / "rdflib.json"
    baseline.write_text(json.dumps({Q4: [expected]}), encoding="utf-8")
    transport = tmp_path / "transport"
    transport.mkdir()
    (transport / "0.ttl").write_text("<urn:s> <urn:p> <urn:o> .", encoding="utf-8")

    def tick(seconds):
        nonlocal now
        now += seconds

    def run(argv, *, timeout, **kwargs):
        assert 0 < timeout <= 30
        assert argv[:7] == ["tg-invoke-sparql-query", "-u", "http://localhost:8888/", "-C",
                            "test-collection", "--format", "json"]
        queries.append(argv[-2])
        if argv[-2] == "-i":
            counts = expected if visible and now >= 1 else {**expected, "engrams": 0}
        else:
            counts = {"triples": 1 if now >= 2 else 0}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([counts]))

    monkeypatch.setitem(poll.__globals__, "monotonic", lambda: now)
    monkeypatch.setitem(poll.__globals__, "sleep", tick)
    monkeypatch.setattr(subprocess, "run", run)
    args = ("http://localhost:8888/", "test-collection", ROOT / "queries" / f"{Q4}.rq", baseline, transport)
    if visible:
        poll(*args)
        assert queries == ["-i", "-i", "-q", "-i", "-q"]
    else:
        with pytest.raises(ValueError, match="did not reach expected counts within 30s"):
            poll(*args)
        assert now == 30
