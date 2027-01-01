import sqlite3
from pathlib import Path

import pytest
from rdflib import Graph, Literal, Namespace
from rdflib.namespace import DCTERMS, PROV, RDF

from grounded_memory_store import (ClaimInput, ExtractorPort, MemoryStorePort, QuoteAnchor,
                                   SimpleQuoteExtractor, SQLiteRecallStore, find_derived_engrams,
                                   ingest_claim, ingest_document, recall_source, reverify_engram,
                                   reverify_pending)
from grounded_memory_store.evidence_index import EvidenceIndex
from grounded_memory_store.ports import hash_text
from grounded_memory_store.queries import Q3, run_queries
from grounded_memory_store.validate import validate_graph

VENDOR = Path(__file__).resolve().parents[1] / "vendor/engram-ontology"
ENG = Namespace("https://kairose-master.github.io/engram-ontology/ns#")
RECALL = Namespace("urn:recall-memory:vocab:")
EXTRACTOR = SimpleQuoteExtractor()
TEXT = "Alpha ships on Monday. Beta ships on Friday. Gamma is cancelled."
A, B = "tenant-a", "tenant-b"


@pytest.fixture(params=["memory", "file"])
def store(request, tmp_path):
    with SQLiteRecallStore(":memory:" if request.param == "memory" else tmp_path / "recall.db") as value:
        yield value


def add(store, claim_id, quote, *parents, tenant=A, source="S1", text=TEXT):
    claim = ClaimInput(claim_id, f"Content of {claim_id}", source, quote, parents)
    return ingest_claim(tenant, source, text, claim, extractor=EXTRACTOR, store=store)


def add_chain(store, tenant=A):
    """S1 -> E1 -> E2 -> E3, where E2 and E3 quote other sources."""
    assert add(store, "E1", "Alpha ships on Monday", tenant=tenant).accepted
    assert add(store, "E2", "second", "E1", tenant=tenant, source="S2", text="second source").accepted
    assert add(store, "E3", "third", "E2", tenant=tenant, source="S3", text="third source").accepted


def statuses(store, tenant=A):
    return {engram.engram_id: engram.status for engram in store.list_engrams(tenant)}


def pending(store, tenant=A):
    return [item.engram_id for item in store.list_reverifications(tenant)]


# Extraction and ingest


def test_defaults_implement_the_ports(store):
    assert isinstance(store, MemoryStorePort)
    assert isinstance(EXTRACTOR, ExtractorPort)


@pytest.mark.parametrize("text, quote, spans, status", [
    ("a cat, a cat", "a cat", [(0, 5), (7, 12)], "exact"),
    ("é one\n\t two.", "one two", [(2, 11)], "normalized"),
    ("a.b axb", "a.b", [(0, 3)], "exact"),
    ("text", "missing", [], None),
    ("text", "  ", [], None),
])
def test_extractor_offsets(text, quote, spans, status):
    anchors = EXTRACTOR.extract_quotes("S", text, quote)
    assert [(anchor.start_offset, anchor.end_offset) for anchor in anchors] == spans
    assert all(anchor.match_status == status and anchor.source_hash == hash_text(text) for anchor in anchors)


def test_grounded_claim_becomes_active_engram(store):
    claim = ClaimInput("E1", "Beta date", "S1", "Beta ships on Friday", concept_id="dates", metadata={"k": [1]})
    result = ingest_claim(A, "S1", TEXT, claim, extractor=EXTRACTOR, store=store)
    assert result.accepted and result.engram_id == "E1"
    engram = store.get_engram(A, "E1")
    assert (engram.status, engram.concept_id, engram.metadata) == ("active", "dates", {"k": [1]})
    assert TEXT[engram.anchors[0].start_offset:engram.anchors[0].end_offset] == "Beta ships on Friday"
    assert store.get_source(A, "S1").source_hash == hash_text(TEXT)
    # An identical retry changes nothing.
    ingest_claim(A, "S1", TEXT, claim, extractor=EXTRACTOR, store=store)
    assert store.get_engram(A, "E1") == engram


@pytest.mark.parametrize("quote", ["Alpha ships on Mondays", "Alpha ships in 2 weeks", "Gamma is not cancelled"])
def test_ungrounded_quote_is_rejected_once(store, quote):
    for _ in range(2):
        result = add(store, "E1", quote)
        assert (result.accepted, result.engram_id, result.reason) == (False, None, "ungrounded_quote")
    assert store.list_engrams(A) == []
    assert [(claim.claim_id, claim.reason) for claim in store.list_rejected_claims(A)] == [
        ("E1", "ungrounded_quote")]


class FixedExtractor:
    def __init__(self, start, end, source_hash=hash_text(TEXT)):
        self.start, self.end, self.source_hash = start, end, source_hash

    def extract_quotes(self, source_id, source_text, quote):
        return [QuoteAnchor(source_id, quote, self.start, self.end, self.source_hash)]


@pytest.mark.parametrize("extractor", [
    FixedExtractor(-1, 4), FixedExtractor(0, len(TEXT) + 1), FixedExtractor(5, 5),
    FixedExtractor(6, 11), FixedExtractor(0, 5, source_hash="stale"),
])
def test_invalid_spans_are_rejected(store, extractor):
    claim = ClaimInput("E1", "x", "S1", "Alpha")
    result = ingest_claim(A, "S1", TEXT, claim, extractor=extractor, store=store)
    assert result.reason == "invalid_evidence_span"
    assert store.list_engrams(A) == []
    assert ingest_claim(A, "S1", TEXT, claim, extractor=extractor, store=store,
                        validate_evidence=False).accepted


@pytest.mark.parametrize("claim_source, quote, reason", [
    ("S1", " ", "invalid_evidence_span"), ("", "Alpha", "invalid_evidence_span"),
    ("S2", "Alpha", "source_mismatch"),
])
def test_incomplete_evidence_is_rejected(store, claim_source, quote, reason):
    claim = ClaimInput(None, "x", claim_source, quote)
    assert ingest_claim(A, "S1", TEXT, claim, extractor=EXTRACTOR, store=store).reason == reason
    assert store.list_engrams(A) == []


def test_claim_id_cannot_overwrite_another_sources_engram(store):
    add(store, "E1", "Alpha")
    assert add(store, "E1", "other", source="S2", text="other").reason == "claim_id_conflict"
    assert store.get_engram(A, "E1").source_id == "S1"


def test_document_rejects_children_of_ungrounded_claims_in_any_order(store):
    claims = [ClaimInput("child", "c", "S1", "Beta", ("parent",)), ClaimInput("parent", "p", "S1", "Delta"),
              ClaimInput("other", "o", "S1", "Gamma")]
    results = ingest_document(A, "S1", TEXT, claims, extractor=EXTRACTOR, store=store)
    assert [(result.claim_id, result.reason) for result in results] == [
        ("child", "inactive_parent"), ("parent", "ungrounded_quote"), ("other", None)]


def test_document_ingest_is_atomic(store):
    claims = [ClaimInput("E1", "a", "S1", "Alpha"), ClaimInput("E2", "b", "S1", "Beta", metadata={"x": object()})]
    with pytest.raises(TypeError):
        ingest_document(A, "S1", TEXT, claims, extractor=EXTRACTOR, store=store)
    assert store.list_engrams(A) == [] and store.get_source(A, "S1") is None


# Traversal


def test_recall_reaches_all_derived_engrams(store):
    add_chain(store)
    assert find_derived_engrams(store, A, "S1") == ["E1", "E2", "E3"]
    report = recall_source(store, A, "S1", "rev-2", reason="error")
    assert report.affected_engram_ids == report.queued_reverification_ids == ["E1", "E2", "E3"]
    assert not report.idempotent_replay and not report.truncated
    assert statuses(store) == dict.fromkeys(["E1", "E2", "E3"], "recalled")
    assert store.get_engram(A, "E3").recall_reason == "error"
    assert pending(store) == ["E1", "E2", "E3"]


def test_traversal_order_and_bounds(store):
    add(store, "E1", "Alpha")
    for claim_id, parents in (("E3", ["E1"]), ("E2", ["E1"]), ("E4", ["E2", "E3"])):
        add(store, claim_id, "two", *parents, source="S2", text="two")
    assert find_derived_engrams(store, A, "S1") == ["E1", "E2", "E3", "E4"]
    assert find_derived_engrams(store, A, "S1", max_depth=0) == ["E1"]
    assert find_derived_engrams(store, A, "S1", max_depth=1) == ["E1", "E2", "E3"]
    assert find_derived_engrams(store, A, "S1", max_nodes=2) == ["E1", "E2"]
    index = EvidenceIndex(store)
    assert index.traverse(A, "S1", max_depth=1).truncated
    assert index.traverse(A, "S1", max_nodes=3).truncated
    assert not index.traverse(A, "S1", max_depth=2, max_nodes=4).truncated
    assert recall_source(store, A, "S1", "r", max_depth=1).truncated
    assert recall_source(store, A, "S1", "r").truncated  # Replays keep the warning.


def test_derivation_cycle_terminates_and_can_recover(store):
    add(store, "E1", "Alpha", "E2")
    add(store, "E2", "Beta", "E1")
    assert find_derived_engrams(store, A, "S1") == ["E1", "E2"]
    assert recall_source(store, A, "S1", "r2", new_text="New. " + TEXT).affected_engram_ids == ["E1", "E2"]
    assert all(result.restored for result in reverify_pending(store, A, extractor=EXTRACTOR))
    assert statuses(store) == {"E1": "active", "E2": "active"}
    recall_source(store, A, "S1", "r3", new_text="Alpha only")
    reverify_pending(store, A, extractor=EXTRACTOR)
    assert statuses(store) == {"E1": "rejected", "E2": "rejected"}


# Recall


def test_recall_is_idempotent(store):
    add_chain(store)
    first = recall_source(store, A, "S1", "rev-2")
    rejected = store.list_rejected_claims(A)
    second = recall_source(store, A, "S1", "rev-2", new_text="ignored", reason="ignored")
    assert second.idempotent_replay
    assert {**vars(second), "idempotent_replay": False} == vars(first)
    assert store.list_rejected_claims(A) == rejected and len(rejected) == 3
    assert len(store.list_recall_events(A)) == 1 and pending(store) == ["E1", "E2", "E3"]


def test_failed_recall_leaves_no_partial_state(store, monkeypatch):
    add_chain(store)

    def fail(record):
        raise RuntimeError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(store, "record_recall_event", fail)
        with pytest.raises(RuntimeError):
            recall_source(store, A, "S1", "rev-2")
    assert set(statuses(store).values()) == {"active"}
    assert not store.list_rejected_claims(A) and not store.get_source(A, "S1").retracted
    assert not recall_source(store, A, "S1", "rev-2").idempotent_replay


def test_full_retraction_rejects_claims_and_cannot_be_undone_by_reverification(store):
    add_chain(store)
    report = recall_source(store, A, "S1", "rev-2", reason="fraud")
    assert report.rejected_claim_ids == ["E1", "E2", "E3"]
    assert {claim.reason for claim in store.list_rejected_claims(A)} == {"source_retracted:fraud"}
    results = reverify_pending(store, A, extractor=EXTRACTOR)
    assert [(result.status, result.reason) for result in results] == [
        ("rejected", "source_retracted"), ("rejected", "inactive_parent"), ("rejected", "inactive_parent")]
    assert len(store.list_rejected_claims(A)) == 3  # Already recorded by the recall.
    assert [item.to_engram_id for item in store.list_concept_migrations(A)] == [None] * 3
    assert pending(store) == []
    # Ingesting the retracted text again does not bring it back.
    assert add(store, "E4", "Beta").reason == "source_retracted"


def test_revision_restores_supported_claims_and_rejects_the_rest(store):
    add(store, "keep", "Beta ships on Friday")
    add(store, "drop", "Alpha ships on Monday")
    add(store, "keep-child", "two", "keep", source="S2", text="two")
    add(store, "drop-child", "two", "drop", source="S2", text="two")
    new_text = "Update: Alpha is delayed. Beta ships on Friday."
    report = recall_source(store, A, "S1", "rev-2", new_text=new_text)
    assert report.rejected_claim_ids == [] and store.list_rejected_claims(A) == []
    assert set(statuses(store).values()) == {"recalled"}

    results = {result.engram_id: result for result in reverify_pending(store, A, extractor=EXTRACTOR)}
    assert statuses(store) == {"keep": "active", "keep-child": "active",
                               "drop": "rejected", "drop-child": "rejected"}
    keep = store.get_engram(A, "keep")
    assert (keep.revision, keep.recall_reason) == (2, None)
    assert keep.anchors[0].source_hash == hash_text(new_text)
    assert new_text[keep.anchors[0].start_offset:keep.anchors[0].end_offset] == "Beta ships on Friday"
    # The child's own evidence did not move, so it was not migrated.
    assert results["keep-child"].migration_id is None and results["keep-child"].revision == 1
    assert {(item.from_engram_id, item.to_engram_id, item.revision_hash)
            for item in store.list_concept_migrations(A)} == {
        ("keep", "keep", "rev-2"), ("drop", None, "rev-2"), ("drop-child", None, "rev-2")}
    assert {claim.claim_id: claim.reason for claim in store.list_rejected_claims(A)} == {
        "drop": "ungrounded_quote", "drop-child": "inactive_parent"}
    assert reverify_pending(store, A, extractor=EXTRACTOR) == []


def test_reverify_single_engram(store):
    add_chain(store)
    recall_source(store, A, "S1", "rev-2", new_text="No longer there")
    result = reverify_engram(store, A, "E1", extractor=EXTRACTOR, new_source_text="Alpha ships on Monday!")
    assert result.restored and result.anchors[0].start_offset == 0
    assert reverify_engram(store, A, "E1", extractor=EXTRACTOR).reason == "not_recalled"
    # E3's parent E2 is still recalled.
    assert reverify_engram(store, A, "E3", extractor=EXTRACTOR).reason == "inactive_parent"
    with pytest.raises(LookupError):
        reverify_engram(store, A, "nope", extractor=EXTRACTOR)


def test_source_filter_defers_engrams_waiting_on_another_recall(store):
    add(store, "P", "Alpha")
    add(store, "C", "two", "P", source="S2", text="two")
    recall_source(store, A, "S2", "r", new_text="two again")
    recall_source(store, A, "S1", "r", new_text="Alpha again")
    assert reverify_pending(store, A, extractor=EXTRACTOR, source_id="S2") == []
    assert [result.engram_id for result in
            reverify_pending(store, A, extractor=EXTRACTOR, source_id="S1")] == ["P", "C"]
    assert set(statuses(store).values()) == {"active"}


def test_claims_cannot_derive_from_recalled_engrams(store):
    add(store, "E1", "Alpha")
    recall_source(store, A, "S1", "r", new_text=TEXT + " More.")
    assert add(store, "E2", "two", "E1", source="S2", text="two").reason == "inactive_parent"


def test_span_recall_spares_unrelated_claims(store):
    add(store, "alpha", "Alpha ships on Monday")
    add(store, "beta", "Beta ships on Friday")
    add(store, "alpha-child", "two", "alpha", source="S2", text="two")
    add(store, "beta-child", "two", "beta", source="S2", text="two")
    span = (0, TEXT.index("Beta"))
    assert find_derived_engrams(store, A, "S1", span_range=span) == ["alpha", "alpha-child"]
    assert recall_source(store, A, "S1", "r2", span_range=span).affected_engram_ids == ["alpha", "alpha-child"]
    reverify_pending(store, A, extractor=EXTRACTOR)
    assert statuses(store) == {"alpha": "rejected", "alpha-child": "rejected",
                               "beta": "active", "beta-child": "active"}
    # The rest of the document can still ground claims, but the retracted span cannot.
    assert add(store, "gamma", "Gamma is cancelled").accepted
    assert add(store, "alpha-again", "Alpha ships").reason == "source_retracted"


def test_span_bounds(store):
    add(store, "E1", "Alpha")  # [0, 5)
    assert find_derived_engrams(store, A, "S1", span_range=(4, 9)) == ["E1"]
    assert find_derived_engrams(store, A, "S1", span_range=(5, 9)) == []
    with pytest.raises(ValueError):
        find_derived_engrams(store, A, "S1", span_range=(5, 5))


def test_span_recall_includes_anchors_from_older_revisions(store):
    add(store, "alpha", "Alpha ships on Monday")
    add(store, "gamma", "Gamma is cancelled")
    new_text = "Gamma is cancelled. Alpha ships on Tuesday."
    recall_source(store, A, "S1", "r2", new_text=new_text, span_range=(0, 10))
    assert statuses(store) == {"alpha": "recalled", "gamma": "active"}
    # Gamma's offsets predate the current text, so they cannot rule it out.
    report = recall_source(store, A, "S1", "r3", new_text=new_text, span_range=(0, 10))
    assert report.affected_engram_ids == ["alpha", "gamma"]


# Isolation, persistence and export


def test_tenants_are_isolated(store):
    add_chain(store)
    assert store.get_engram(B, "E1") is None and store.get_source(B, "S1") is None
    assert store.list_engrams(B) == [] and find_derived_engrams(store, B, "S1") == []
    assert recall_source(store, B, "S1", "rev-2").affected_engram_ids == []
    with pytest.raises(LookupError):
        reverify_engram(store, B, "E1", extractor=EXTRACTOR)
    assert not store.mark_recalled(B, "E1", "x") and not store.delete_engram(B, "E1")
    assert set(statuses(store).values()) == {"active"}
    assert "Content of" not in store.export_turtle(B)

    # The same IDs in both tenants stay independent, including recall keys.
    add_chain(store, tenant=B)
    report = recall_source(store, A, "S1", "rev-2")
    assert not report.idempotent_replay and len(report.affected_engram_ids) == 3
    assert set(statuses(store, B).values()) == {"active"}
    assert pending(store, B) == [] and store.list_rejected_claims(B) == []
    assert reverify_pending(store, B, extractor=EXTRACTOR) == [] and len(pending(store)) == 3


def test_file_store_uses_wal_and_persists(tmp_path):
    path = tmp_path / "recall.db"
    with SQLiteRecallStore(path) as store:
        add_chain(store)
        recall_source(store, A, "S1", "rev-2")
    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    connection.close()
    with SQLiteRecallStore(path) as store:
        assert set(statuses(store).values()) == {"recalled"}
        assert recall_source(store, A, "S1", "rev-2").idempotent_replay


def test_turtle_export_conforms_to_engram_shapes(store):
    add_chain(store)
    add(store, 'odd "id" <é>', "Beta   ships")
    add(store, "bad", "not there")
    recall_source(store, A, "S1", "rev-2", new_text="Alpha ships on Monday.\nBeta gone.")
    reverify_pending(store, A, extractor=EXTRACTOR)
    graph = Graph().parse(data=store.export_turtle(A), format="turtle")
    conforms, _, report = validate_graph(graph, ontology=VENDOR / "ontology/engram.ttl",
                                         shapes=VENDOR / "shapes/engram.shacl.ttl")
    assert conforms, report
    assert run_queries(graph)[Q3] == []

    def engram(engram_id):
        return next(node for node in graph.subjects(DCTERMS.identifier, Literal(engram_id))
                    if (node, RDF.type, ENG.Engram) in graph)

    assert len(set(graph.subjects(RDF.type, ENG.Engram))) == 4
    assert len(set(graph.subjects(RDF.type, ENG.RejectedClaim))) == 2
    assert graph.value(engram("E1"), RECALL.lifecycleStatus) == Literal("active")
    assert graph.value(engram('odd "id" <é>'), ENG.status) == ENG.archived
    derivation = graph.value(engram("E2"), PROV.qualifiedDerivation)
    assert graph.value(derivation, PROV.entity) == engram("E1")
