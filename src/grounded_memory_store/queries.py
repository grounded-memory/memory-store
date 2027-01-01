"""Execute the packaged SELECT queries and serialize their projected values."""

import json
from pathlib import Path

from rdflib import BNode, Graph
from rdflib.compare import to_canonical_graph

from .parity import normalize_rows

Q3 = "q3-unsupported-citations"
Q4 = "q4-summary-counts"


def query_paths():
    installed = Path(__file__).with_name("_queries")
    directory = installed if installed.is_dir() else Path(__file__).resolve().parents[2] / "queries"
    paths = sorted(directory.glob("*.rq"))
    if not paths:
        raise FileNotFoundError(f"No queries packaged in {directory}")
    return paths


def load_graph(files):
    graph = Graph()
    for path in files:
        graph.parse(path, format="turtle")
    return graph


def _select(graph, paths):
    return {
        path.stem: [row.asdict() for row in graph.query(path.read_text(encoding="utf-8"))]
        for path in paths
    }


def run_queries(graph):
    paths = query_paths()
    result = _select(graph, paths)
    if any(isinstance(term, BNode) for rows in result.values() for row in rows for term in row.values()):
        result = _select(to_canonical_graph(graph), paths)
    return {name: normalize_rows(rows) for name, rows in result.items()}


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
