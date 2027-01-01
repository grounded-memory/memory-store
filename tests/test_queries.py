from pathlib import Path

import pytest
from rdflib import Graph, Namespace
from rdflib.namespace import PROV
from rdflib.paths import Path as PropertyPath
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.algebra import traverse
from rdflib.plugins.sparql.parserutils import CompValue

from grounded_memory_store.queries import Q3, Q4, load_graph, query_paths, run_queries
from grounded_memory_store.validate import validate_graph

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor/engram-ontology"
ONTOLOGY = VENDOR / "ontology/engram.ttl"
SHAPES = VENDOR / "shapes/engram.shacl.ttl"
EXAMPLE = VENDOR / "examples/evidence-grounding.ttl"
MULTI = ROOT / "tests/fixtures/multi-doc.ttl"
ENG = Namespace("https://kairose-master.github.io/engram-ontology/ns#")
NS = "https://kairose-master.github.io/engram-ontology/examples/evidence#"
Q1 = "q1-engrams-with-evidence"
Q2 = "q2-rejected-claims"


def evidence(base, engram, content, strength, segment, quote, source,
             status="candidate", verification="verbatim", **locators):
    return {"engram": base + engram, "content": content, "strength": strength,
            "status": str(ENG[status]), "segment": base + segment, "quote": quote,
            "source": base + source, "verificationStatus": str(ENG[verification]), **locators}


def rejected(base, claim, content, reason, **optional):
    return {"claim": base + claim, "content": content, "rejectionReason": str(ENG[reason]), **optional}


@pytest.mark.parametrize("name", [Q1, Q2])
def test_evidence_queries_use_trustgraph_compatible_form(name):
    path = next(path for path in query_paths() if path.stem == name)
    algebra = prepareQuery(path.read_text(encoding="utf-8")).algebra

    def check_optional_body(node):
        assert not (isinstance(node, CompValue) and node.name == "LeftJoin"), "Nested OPTIONAL"

    def check_form(node):
        assert not isinstance(node, PropertyPath), "Property path"
        if isinstance(node, CompValue) and node.name == "LeftJoin":
            traverse(node.p2, visitPre=check_optional_body)

    traverse(algebra, visitPre=check_form)


def test_vendored_example_exact_rows():
    assert run_queries(load_graph([ONTOLOGY, EXAMPLE])) == {
        Q1: [
            evidence(NS, "invoice-memory", "Include the invoice when replying to billing questions.",
                     "0.55", "invoice-segment", "ATTACH   THE INVOICE", "invoice", verification="normalizedMatch"),
            evidence(NS, "tracking-memory", "Send tracking details after dispatch.",
                     "0.65", "tracking-segment", "send the tracking link", "dispatch", page=1, line=1),
        ],
        Q2: [
            rejected(NS, "rejected-refund", "Issue all refunds automatically.", "evidenceNotFound",
                     quote="refunds are automatic", source=NS + "invoice"),
            rejected(NS, "rejected-status", "Store the candidate with lifecycle status urgent.", "schemaViolation"),
        ],
        Q3: [],
        Q4: [{"engrams": 2, "evidenceSegments": 3, "rejectedClaims": 2}],
    }


def test_multi_document_exact_rows():
    base = "urn:fixture:"
    assert run_queries(load_graph([ONTOLOGY, MULTI])) == {
        Q1: [
            evidence(base, "calibrate", "Calibrate first.", "0.8", "pdf-segment",
                     "Calibrate before sampling.", "pdf", page=12),
            evidence(base, "record", "Record both measurements.", "0.7", "lecture-segment",
                     "Record both readings.", "lecture", line=42),
            evidence(base, "archive", "Retain the reviewed file.", "0.6", "hwp-paragraph",
                     "검토 후 문서를 보관한다.", "hwp", status="archived"),
        ],
        Q2: [
            rejected(base, "rejected-delete", "Delete the reviewed file.", "evidenceNotFound",
                     quote="Delete every file.", source=base + "hwp"),
            rejected(base, "rejected-other", "No supported claim.", "schemaViolation"),
        ],
        Q3: [],
        Q4: [{"engrams": 3, "evidenceSegments": 4, "rejectedClaims": 2}],
    }


def test_empty_graph():
    assert run_queries(Graph()) == {
        Q1: [], Q2: [], Q3: [], Q4: [{"engrams": 0, "evidenceSegments": 0, "rejectedClaims": 0}],
    }


@pytest.mark.parametrize("files", [[EXAMPLE], [MULTI], [EXAMPLE, MULTI]])
def test_valid_shacl(files):
    conforms, _, report = validate_graph(load_graph(files), ontology=ONTOLOGY, shapes=SHAPES)
    assert conforms, report


@pytest.mark.parametrize("status,wrong_source,shacl_conforms", [
    (ENG.notFound, False, False),
    (ENG.unchecked, False, True),  # Store policy is stricter than the upstream shape.
    (ENG.verbatim, True, False),
    (None, True, False),
])
def test_unsupported_citations(status, wrong_source, shacl_conforms):
    ns = Namespace("urn:fixture:")
    graph = load_graph([MULTI])
    if status is None:
        graph.remove((ns["pdf-segment"], ENG.verificationStatus, None))
    else:
        graph.set((ns["pdf-segment"], ENG.verificationStatus, status))
    if wrong_source:
        graph.set((ns.calibrate, PROV.wasDerivedFrom, ns.lecture))
    row = {"engram": str(ns.calibrate), "segment": str(ns["pdf-segment"]), "source": str(ns.pdf)}
    if status:
        row["verificationStatus"] = str(status)
    assert run_queries(graph)[Q3] == [row]
    conforms, _, _ = validate_graph(graph, ontology=ONTOLOGY, shapes=SHAPES)
    assert conforms is shacl_conforms
