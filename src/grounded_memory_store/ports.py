"""Recall Memory records, ports, and the default quote extractor and SQLite store.

The protocols isolate the recall logic from upstream extractor and store
signatures. Every store operation takes a tenant ID and sees only that tenant.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Protocol, runtime_checkable
from urllib.parse import quote as percent_encode

ACTIVE = "active"
RECALLED = "recalled"
REJECTED = "rejected"

Span = tuple[int, int]


def hash_text(text: str) -> str:
    """Return the SHA-256 hex digest that identifies a source revision."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def spans_overlap(first: Span, second: Span) -> bool:
    """Whether two half-open character ranges share at least one character."""
    return first[0] < second[1] and second[0] < first[1]


# Records ---------------------------------------------------------------


@dataclass(frozen=True)
class QuoteAnchor:
    """A quote located at ``[start_offset, end_offset)`` in one source revision."""

    source_id: str
    quote: str
    start_offset: int
    end_offset: int
    source_hash: str
    match_status: str = "exact"


@dataclass(frozen=True)
class ClaimInput:
    claim_id: str | None
    content: str
    source_id: str
    quote: str
    derived_from: tuple[str, ...] = ()
    concept_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class EngramRecord:
    engram_id: str
    tenant_id: str
    content: str
    status: str
    source_id: str
    anchors: list[QuoteAnchor]
    derived_from: list[str]
    revision: int = 1
    concept_id: str | None = None
    recall_reason: str | None = None
    created_at: str = ""
    updated_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class RejectedClaimRecord:
    claim_id: str
    tenant_id: str
    source_id: str
    content: str
    quote: str
    reason: str
    created_at: str = ""


@dataclass
class ConceptMigrationRecord:
    migration_id: str
    tenant_id: str
    from_engram_id: str
    to_engram_id: str | None
    source_id: str
    revision_hash: str
    reason: str
    created_at: str = ""


@dataclass
class RecallEventRecord:
    recall_id: str
    tenant_id: str
    source_id: str
    revision_hash: str
    reason: str
    affected_engram_ids: list[str]
    queued_reverification_ids: list[str]
    created_at: str = ""
    rejected_claim_ids: list[str] = field(default_factory=list)
    truncated: bool = False


@dataclass(frozen=True)
class SourceRecord:
    """The current revision of a source and what has been retracted from it."""

    tenant_id: str
    source_id: str
    text: str
    source_hash: str
    retracted: bool = False
    retracted_spans: tuple[Span, ...] = ()


@dataclass(frozen=True)
class ReverificationItem:
    """A queued engram. ``source_id`` is the recalled source, not the engram's own.

    ``rejection_reason`` is set when the recall already recorded a rejected
    claim, so that finalizing the engram does not record a second one.
    """

    tenant_id: str
    engram_id: str
    source_id: str
    revision_hash: str
    rejection_reason: str | None = None


@dataclass(frozen=True)
class IngestResult:
    accepted: bool
    tenant_id: str
    source_id: str
    claim_id: str
    engram_id: str | None = None
    reason: str | None = None
    anchors: tuple[QuoteAnchor, ...] = ()


@dataclass(frozen=True)
class RecallReport:
    """The outcome of a recall.

    ``truncated`` means a traversal bound was hit, so some derived engrams
    were not reached and may still be active.
    """

    recall_id: str
    tenant_id: str
    source_id: str
    revision_hash: str
    reason: str
    affected_engram_ids: list[str]
    queued_reverification_ids: list[str]
    rejected_claim_ids: list[str] = field(default_factory=list)
    idempotent_replay: bool = False
    truncated: bool = False
    created_at: str = ""


@dataclass(frozen=True)
class ReverifyResult:
    engram_id: str
    tenant_id: str
    status: str
    restored: bool
    revision: int
    reason: str | None = None
    anchors: tuple[QuoteAnchor, ...] = ()
    migration_id: str | None = None


# Ports -----------------------------------------------------------------


@runtime_checkable
class ExtractorPort(Protocol):
    def extract_quotes(self, source_id: str, source_text: str, quote: str) -> list[QuoteAnchor]:
        """Return every anchor for ``quote``, or an empty list if it is absent."""
        ...


@runtime_checkable
class MemoryStorePort(Protocol):
    """Tenant-scoped persistence. Listings must have a deterministic order."""

    def transaction(self) -> AbstractContextManager[None]:
        """Group operations atomically. Nested use joins the outer transaction."""
        ...

    def put_source(self, tenant_id: str, source_id: str, text: str, *,
                   reinstate: bool = False) -> SourceRecord:
        """Make ``text`` current. Retractions of that exact text persist unless reinstated."""
        ...

    def get_source(self, tenant_id: str, source_id: str) -> SourceRecord | None: ...

    def retract_source(self, tenant_id: str, source_id: str, *, span_range: Span | None = None) -> None:
        """Retract the current revision, or only one span of it."""
        ...

    def put_engram(self, record: EngramRecord) -> EngramRecord:
        """Insert or replace an engram with its anchors and derivation edges."""
        ...

    def get_engram(self, tenant_id: str, engram_id: str) -> EngramRecord | None: ...

    def list_engrams(self, tenant_id: str, *, status: str | None = None,
                     source_id: str | None = None) -> list[EngramRecord]: ...

    def delete_engram(self, tenant_id: str, engram_id: str) -> bool: ...

    def mark_recalled(self, tenant_id: str, engram_id: str, reason: str) -> bool:
        """Move an active engram to recalled. Return whether it changed."""
        ...

    def add_derivation(self, tenant_id: str, engram_id: str, parent_id: str) -> None: ...

    def list_derived(self, tenant_id: str, parent_id: str) -> list[str]:
        """Return IDs of engrams directly derived from ``parent_id``."""
        ...

    def list_anchors(self, tenant_id: str, source_id: str) -> list[tuple[str, QuoteAnchor]]:
        """Return ``(engram_id, anchor)`` pairs grounded in a source."""
        ...

    def record_rejected_claim(self, record: RejectedClaimRecord) -> None: ...

    def list_rejected_claims(self, tenant_id: str, *, claim_id: str | None = None,
                             source_id: str | None = None) -> list[RejectedClaimRecord]: ...

    def record_concept_migration(self, record: ConceptMigrationRecord) -> None: ...

    def list_concept_migrations(self, tenant_id: str, *,
                                engram_id: str | None = None) -> list[ConceptMigrationRecord]: ...

    def record_recall_event(self, record: RecallEventRecord) -> None: ...

    def get_recall_event(self, tenant_id: str, source_id: str,
                         revision_hash: str) -> RecallEventRecord | None: ...

    def list_recall_events(self, tenant_id: str) -> list[RecallEventRecord]: ...

    def enqueue_reverification(self, item: ReverificationItem) -> None: ...

    def list_reverifications(self, tenant_id: str, *, source_id: str | None = None,
                             engram_id: str | None = None) -> list[ReverificationItem]: ...

    def dequeue_reverification(self, tenant_id: str, engram_id: str) -> None: ...


# Default extractor -----------------------------------------------------


class SimpleQuoteExtractor:
    """Find exact quotes, falling back to matches that differ only in whitespace.

    Offsets count characters of the original source text. Each anchor keeps
    the quote as it was claimed, which may differ in whitespace from the source.
    """

    def extract_quotes(self, source_id: str, source_text: str, quote: str) -> list[QuoteAnchor]:
        words = quote.split()
        if not words:
            return []
        status = "exact"
        spans = [match.span() for match in re.finditer(re.escape(quote), source_text)]
        if not spans:
            status = "normalized"
            pattern = r"\s+".join(map(re.escape, words))
            spans = [match.span() for match in re.finditer(pattern, source_text)]
        source_hash = hash_text(source_text)
        return [QuoteAnchor(source_id, quote, start, end, source_hash, status) for start, end in spans]


# Default store ---------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_revisions (
    tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, source_hash TEXT NOT NULL,
    text TEXT NOT NULL, retracted INTEGER NOT NULL DEFAULT 0,
    retracted_spans TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, source_id, source_hash)
);
CREATE TABLE IF NOT EXISTS sources (
    tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, source_hash TEXT NOT NULL,
    PRIMARY KEY (tenant_id, source_id),
    FOREIGN KEY (tenant_id, source_id, source_hash)
        REFERENCES source_revisions (tenant_id, source_id, source_hash)
);
CREATE TABLE IF NOT EXISTS engrams (
    tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, content TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'recalled', 'rejected')),
    source_id TEXT NOT NULL, revision INTEGER NOT NULL, concept_id TEXT,
    recall_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    metadata TEXT NOT NULL,
    PRIMARY KEY (tenant_id, engram_id)
);
CREATE TABLE IF NOT EXISTS anchors (
    tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, position INTEGER NOT NULL,
    source_id TEXT NOT NULL, quote TEXT NOT NULL, start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL, source_hash TEXT NOT NULL, match_status TEXT NOT NULL,
    PRIMARY KEY (tenant_id, engram_id, position),
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams (tenant_id, engram_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS anchors_by_source ON anchors (tenant_id, source_id, engram_id);
-- parent_id is not a foreign key: a claim may arrive before its parent.
CREATE TABLE IF NOT EXISTS derivations (
    tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, parent_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, engram_id, parent_id),
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams (tenant_id, engram_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS derivations_by_parent ON derivations (tenant_id, parent_id, engram_id);
CREATE TABLE IF NOT EXISTS rejected_claims (
    seq INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, claim_id TEXT NOT NULL,
    source_id TEXT NOT NULL, content TEXT NOT NULL, quote TEXT NOT NULL,
    reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rejected_by_claim ON rejected_claims (tenant_id, claim_id);
CREATE TABLE IF NOT EXISTS concept_migrations (
    seq INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, migration_id TEXT NOT NULL,
    from_engram_id TEXT NOT NULL, to_engram_id TEXT, source_id TEXT NOT NULL,
    revision_hash TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (tenant_id, migration_id)
);
CREATE TABLE IF NOT EXISTS recall_events (
    seq INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, recall_id TEXT NOT NULL,
    source_id TEXT NOT NULL, revision_hash TEXT NOT NULL, reason TEXT NOT NULL,
    affected_engram_ids TEXT NOT NULL, queued_reverification_ids TEXT NOT NULL,
    created_at TEXT NOT NULL, rejected_claim_ids TEXT NOT NULL, truncated INTEGER NOT NULL,
    UNIQUE (tenant_id, source_id, revision_hash)
);
CREATE TABLE IF NOT EXISTS reverification_queue (
    seq INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL,
    source_id TEXT NOT NULL, revision_hash TEXT NOT NULL, rejection_reason TEXT,
    UNIQUE (tenant_id, engram_id, source_id),
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams (tenant_id, engram_id) ON DELETE CASCADE
);
"""


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class SQLiteRecallStore:
    """``MemoryStorePort`` on SQLite, in memory or in a WAL-mode file."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._lock = threading.RLock()
        self._depth = 0
        self._db = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> SQLiteRecallStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            if self._depth == 0:
                self._db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._db.execute("ROLLBACK")
                raise
            self._depth -= 1
            if self._depth == 0:
                self._db.execute("COMMIT")

    def _rows(self, sql: str, *params: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, *params: Any) -> int:
        with self.transaction():
            return self._db.execute(sql, params).rowcount

    def _filtered(self, table: str, order: str, tenant_id: str, **filters: Any) -> list[sqlite3.Row]:
        """Select a tenant's rows. Table, order and filter names are internal constants."""
        used = {name: value for name, value in filters.items() if value is not None}
        where = "".join(f" AND {name} = ?" for name in used)
        return self._rows(f"SELECT * FROM {table} WHERE tenant_id = ?{where} ORDER BY {order}",
                          tenant_id, *used.values())

    # Sources

    def put_source(self, tenant_id: str, source_id: str, text: str, *,
                   reinstate: bool = False) -> SourceRecord:
        source_hash = hash_text(text)
        with self.transaction():
            self._write("INSERT INTO source_revisions (tenant_id, source_id, source_hash, text, created_at)"
                        " VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                        tenant_id, source_id, source_hash, text, utc_now())
            if reinstate:
                self._write("UPDATE source_revisions SET retracted = 0, retracted_spans = '[]'"
                            " WHERE tenant_id = ? AND source_id = ? AND source_hash = ?",
                            tenant_id, source_id, source_hash)
            self._write("INSERT INTO sources VALUES (?, ?, ?) ON CONFLICT (tenant_id, source_id)"
                        " DO UPDATE SET source_hash = excluded.source_hash",
                        tenant_id, source_id, source_hash)
            source = self.get_source(tenant_id, source_id)
        assert source is not None
        return source

    def get_source(self, tenant_id: str, source_id: str) -> SourceRecord | None:
        rows = self._rows("SELECT r.* FROM sources s JOIN source_revisions r"
                          " ON r.tenant_id = s.tenant_id AND r.source_id = s.source_id"
                          " AND r.source_hash = s.source_hash"
                          " WHERE s.tenant_id = ? AND s.source_id = ?", tenant_id, source_id)
        if not rows:
            return None
        row = rows[0]
        return SourceRecord(row["tenant_id"], row["source_id"], row["text"], row["source_hash"],
                            bool(row["retracted"]),
                            tuple((start, end) for start, end in json.loads(row["retracted_spans"])))

    def retract_source(self, tenant_id: str, source_id: str, *, span_range: Span | None = None) -> None:
        with self.transaction():
            source = self.get_source(tenant_id, source_id)
            if source is None:
                return
            spans = source.retracted_spans + ((span_range,) if span_range else ())
            self._write("UPDATE source_revisions SET retracted = ?, retracted_spans = ?"
                        " WHERE tenant_id = ? AND source_id = ? AND source_hash = ?",
                        int(source.retracted or span_range is None), _dump(spans),
                        tenant_id, source_id, source.source_hash)

    # Engrams and derivations

    def put_engram(self, record: EngramRecord) -> EngramRecord:
        tenant_id, engram_id, now = record.tenant_id, record.engram_id, utc_now()
        with self.transaction():
            self._write(
                "INSERT INTO engrams VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (tenant_id, engram_id) DO UPDATE SET content = excluded.content,"
                " status = excluded.status, source_id = excluded.source_id, revision = excluded.revision,"
                " concept_id = excluded.concept_id, recall_reason = excluded.recall_reason,"
                " updated_at = excluded.updated_at, metadata = excluded.metadata",
                tenant_id, engram_id, record.content, record.status, record.source_id, record.revision,
                record.concept_id, record.recall_reason, record.created_at or now, now,
                _dump(record.metadata))
            self._write("DELETE FROM anchors WHERE tenant_id = ? AND engram_id = ?", tenant_id, engram_id)
            for position, anchor in enumerate(record.anchors):
                self._write("INSERT INTO anchors VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            tenant_id, engram_id, position, anchor.source_id, anchor.quote,
                            anchor.start_offset, anchor.end_offset, anchor.source_hash, anchor.match_status)
            self._write("DELETE FROM derivations WHERE tenant_id = ? AND engram_id = ?", tenant_id, engram_id)
            for parent_id in record.derived_from:
                self.add_derivation(tenant_id, engram_id, parent_id)
            stored = self.get_engram(tenant_id, engram_id)
        assert stored is not None
        return stored

    def _engram(self, row: sqlite3.Row) -> EngramRecord:
        tenant_id, engram_id = row["tenant_id"], row["engram_id"]
        anchors = self._filtered("anchors", "position", tenant_id, engram_id=engram_id)
        parents = self._filtered("derivations", "position", tenant_id, engram_id=engram_id)
        return EngramRecord(
            engram_id=engram_id, tenant_id=tenant_id, content=row["content"], status=row["status"],
            source_id=row["source_id"], anchors=[self._anchor(anchor) for anchor in anchors],
            derived_from=[parent["parent_id"] for parent in parents], revision=row["revision"],
            concept_id=row["concept_id"], recall_reason=row["recall_reason"],
            created_at=row["created_at"], updated_at=row["updated_at"], metadata=json.loads(row["metadata"]))

    @staticmethod
    def _anchor(row: sqlite3.Row) -> QuoteAnchor:
        return QuoteAnchor(row["source_id"], row["quote"], row["start_offset"], row["end_offset"],
                           row["source_hash"], row["match_status"])

    def get_engram(self, tenant_id: str, engram_id: str) -> EngramRecord | None:
        with self._lock:
            rows = self._filtered("engrams", "engram_id", tenant_id, engram_id=engram_id)
            return self._engram(rows[0]) if rows else None

    def list_engrams(self, tenant_id: str, *, status: str | None = None,
                     source_id: str | None = None) -> list[EngramRecord]:
        with self._lock:
            rows = self._filtered("engrams", "engram_id", tenant_id, status=status, source_id=source_id)
            return [self._engram(row) for row in rows]

    def delete_engram(self, tenant_id: str, engram_id: str) -> bool:
        return self._write("DELETE FROM engrams WHERE tenant_id = ? AND engram_id = ?",
                           tenant_id, engram_id) > 0

    def mark_recalled(self, tenant_id: str, engram_id: str, reason: str) -> bool:
        return self._write("UPDATE engrams SET status = 'recalled', recall_reason = ?, updated_at = ?"
                           " WHERE tenant_id = ? AND engram_id = ? AND status = 'active'",
                           reason, utc_now(), tenant_id, engram_id) > 0

    def add_derivation(self, tenant_id: str, engram_id: str, parent_id: str) -> None:
        self._write("INSERT INTO derivations SELECT ?, ?, ?, COALESCE(MAX(position) + 1, 0)"
                    " FROM derivations WHERE tenant_id = ? AND engram_id = ? ON CONFLICT DO NOTHING",
                    tenant_id, engram_id, parent_id, tenant_id, engram_id)

    def list_derived(self, tenant_id: str, parent_id: str) -> list[str]:
        return [row["engram_id"] for row in
                self._filtered("derivations", "engram_id", tenant_id, parent_id=parent_id)]

    def list_anchors(self, tenant_id: str, source_id: str) -> list[tuple[str, QuoteAnchor]]:
        return [(row["engram_id"], self._anchor(row)) for row in
                self._filtered("anchors", "engram_id, position", tenant_id, source_id=source_id)]

    # Audit records

    def record_rejected_claim(self, record: RejectedClaimRecord) -> None:
        self._write("INSERT INTO rejected_claims (tenant_id, claim_id, source_id, content, quote, reason,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    record.tenant_id, record.claim_id, record.source_id, record.content, record.quote,
                    record.reason, record.created_at or utc_now())

    def list_rejected_claims(self, tenant_id: str, *, claim_id: str | None = None,
                             source_id: str | None = None) -> list[RejectedClaimRecord]:
        return [RejectedClaimRecord(row["claim_id"], row["tenant_id"], row["source_id"], row["content"],
                                    row["quote"], row["reason"], row["created_at"])
                for row in self._filtered("rejected_claims", "seq", tenant_id,
                                          claim_id=claim_id, source_id=source_id)]

    def record_concept_migration(self, record: ConceptMigrationRecord) -> None:
        self._write("INSERT INTO concept_migrations (tenant_id, migration_id, from_engram_id, to_engram_id,"
                    " source_id, revision_hash, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    record.tenant_id, record.migration_id, record.from_engram_id, record.to_engram_id,
                    record.source_id, record.revision_hash, record.reason, record.created_at or utc_now())

    def list_concept_migrations(self, tenant_id: str, *,
                                engram_id: str | None = None) -> list[ConceptMigrationRecord]:
        return [ConceptMigrationRecord(row["migration_id"], row["tenant_id"], row["from_engram_id"],
                                       row["to_engram_id"], row["source_id"], row["revision_hash"],
                                       row["reason"], row["created_at"])
                for row in self._filtered("concept_migrations", "seq", tenant_id, from_engram_id=engram_id)]

    def record_recall_event(self, record: RecallEventRecord) -> None:
        self._write("INSERT INTO recall_events (tenant_id, recall_id, source_id, revision_hash, reason,"
                    " affected_engram_ids, queued_reverification_ids, created_at, rejected_claim_ids,"
                    " truncated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    record.tenant_id, record.recall_id, record.source_id, record.revision_hash,
                    record.reason, _dump(record.affected_engram_ids),
                    _dump(record.queued_reverification_ids), record.created_at or utc_now(),
                    _dump(record.rejected_claim_ids), int(record.truncated))

    @staticmethod
    def _event(row: sqlite3.Row) -> RecallEventRecord:
        return RecallEventRecord(
            row["recall_id"], row["tenant_id"], row["source_id"], row["revision_hash"], row["reason"],
            json.loads(row["affected_engram_ids"]), json.loads(row["queued_reverification_ids"]),
            row["created_at"], json.loads(row["rejected_claim_ids"]), bool(row["truncated"]))

    def get_recall_event(self, tenant_id: str, source_id: str,
                         revision_hash: str) -> RecallEventRecord | None:
        rows = self._filtered("recall_events", "seq", tenant_id,
                              source_id=source_id, revision_hash=revision_hash)
        return self._event(rows[0]) if rows else None

    def list_recall_events(self, tenant_id: str) -> list[RecallEventRecord]:
        return [self._event(row) for row in self._filtered("recall_events", "seq", tenant_id)]

    # Re-verification queue

    def enqueue_reverification(self, item: ReverificationItem) -> None:
        self._write("INSERT INTO reverification_queue (tenant_id, engram_id, source_id, revision_hash,"
                    " rejection_reason) VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT (tenant_id, engram_id, source_id) DO UPDATE SET"
                    " revision_hash = excluded.revision_hash, rejection_reason = excluded.rejection_reason",
                    item.tenant_id, item.engram_id, item.source_id, item.revision_hash,
                    item.rejection_reason)

    def list_reverifications(self, tenant_id: str, *, source_id: str | None = None,
                             engram_id: str | None = None) -> list[ReverificationItem]:
        return [ReverificationItem(row["tenant_id"], row["engram_id"], row["source_id"],
                                   row["revision_hash"], row["rejection_reason"])
                for row in self._filtered("reverification_queue", "seq", tenant_id,
                                          source_id=source_id, engram_id=engram_id)]

    def dequeue_reverification(self, tenant_id: str, engram_id: str) -> None:
        self._write("DELETE FROM reverification_queue WHERE tenant_id = ? AND engram_id = ?",
                    tenant_id, engram_id)

    # RDF

    def export_turtle(self, tenant_id: str) -> str:
        """Export one tenant as Turtle that conforms to the Engram SHACL shapes.

        The shapes constrain how recall state is written:

        - ``eng:active`` requires an evaluation gate, which this store does not
          run, so active engrams export as ``eng:candidate``. Recalled and
          rejected engrams export as ``eng:archived``. The exact store status
          is in ``recall:lifecycleStatus``.
        - ``prov:wasDerivedFrom`` may point only to raw events, so edges between
          engrams use PROV's qualified form, ``prov:qualifiedDerivation``.
        - ``eng:strength`` is required but not tracked here; 0.5 is a placeholder.
        """
        from decimal import Decimal

        from rdflib import RDF, RDFS, XSD, Graph, Literal, Namespace, URIRef
        from rdflib.namespace import DCTERMS, PROV

        eng = Namespace("https://kairose-master.github.io/engram-ontology/ns#")
        oa = Namespace("http://www.w3.org/ns/oa#")
        recall = Namespace("urn:recall-memory:vocab:")
        statuses = {ACTIVE: eng.candidate, RECALLED: eng.archived, REJECTED: eng.archived}
        reasons = {"ungrounded_quote": eng.evidenceNotFound, "source_retracted": eng.sourceMissing,
                   "source_missing": eng.sourceMissing, "inactive_parent": eng.unresolvedReference}

        def iri(kind: str, *parts: object) -> URIRef:
            path = ":".join(percent_encode(str(part), safe="") for part in (tenant_id, *parts))
            return URIRef(f"urn:recall-memory:{kind}:{path}")

        def timestamp(value: str) -> Literal:
            return Literal(value, datatype=XSD.dateTime)

        with self.transaction():  # A consistent snapshot across tables.
            revisions = self._filtered("source_revisions", "source_id, source_hash", tenant_id)
            engrams = self.list_engrams(tenant_id)
            rejections = self.list_rejected_claims(tenant_id)
            migrations = self.list_concept_migrations(tenant_id)
            events = self.list_recall_events(tenant_id)

        graph = Graph()
        for prefix, namespace in (("eng", eng), ("oa", oa), ("prov", PROV), ("recall", recall),
                                  ("dcterms", DCTERMS)):
            graph.bind(prefix, namespace)
        tenant = iri("tenant")
        graph.add((tenant, RDF.type, eng.Tenant))
        graph.add((tenant, RDFS.label, Literal(tenant_id)))

        def raw_event(source_id: str, source_hash: str) -> URIRef:
            node = iri("source", source_id, source_hash)
            graph.add((node, RDF.type, eng.RawEvent))
            graph.add((node, eng.immutable, Literal(True)))
            graph.add((node, eng.tenant, tenant))
            graph.add((node, DCTERMS.identifier, Literal(source_id)))
            graph.add((node, recall.sourceHash, Literal(source_hash)))
            return node

        for row in revisions:
            node = raw_event(row["source_id"], row["source_hash"])
            graph.add((node, eng.content, Literal(row["text"])))
            graph.add((node, recall.retracted, Literal(bool(row["retracted"]))))

        for engram in engrams:
            node = iri("engram", engram.engram_id)
            graph.add((node, RDF.type, eng.Engram))
            graph.add((node, DCTERMS.identifier, Literal(engram.engram_id)))
            graph.add((node, eng.tenant, tenant))
            graph.add((node, eng.content, Literal(engram.content)))
            graph.add((node, eng.status, statuses[engram.status]))
            graph.add((node, eng.strength, Literal(Decimal("0.5"))))
            graph.add((node, recall.lifecycleStatus, Literal(engram.status)))
            graph.add((node, recall.revision, Literal(engram.revision)))
            if engram.recall_reason is not None:
                graph.add((node, recall.recallReason, Literal(engram.recall_reason)))
            if engram.concept_id is not None:
                graph.add((node, recall.conceptId, Literal(engram.concept_id)))
            for position, anchor in enumerate(engram.anchors):
                source = raw_event(anchor.source_id, anchor.source_hash)
                segment = iri("segment", engram.engram_id, position)
                text, offsets = URIRef(f"{segment}:quote"), URIRef(f"{segment}:position")
                graph.add((node, PROV.wasDerivedFrom, source))
                graph.add((node, eng.hasEvidenceSegment, segment))
                graph.add((segment, RDF.type, eng.EvidenceSegment))
                graph.add((segment, RDF.type, oa.SpecificResource))
                graph.add((segment, oa.hasSource, source))
                graph.add((segment, eng.verificationStatus,
                           eng.verbatim if anchor.match_status == "exact" else eng.normalizedMatch))
                graph.add((segment, oa.hasSelector, text))
                graph.add((text, RDF.type, oa.TextQuoteSelector))
                graph.add((text, oa.exact, Literal(anchor.quote)))
                graph.add((segment, oa.hasSelector, offsets))
                graph.add((offsets, RDF.type, oa.TextPositionSelector))
                graph.add((offsets, oa.start, Literal(anchor.start_offset)))
                graph.add((offsets, oa.end, Literal(anchor.end_offset)))
            for parent_id in engram.derived_from:
                derivation = iri("derivation", engram.engram_id, parent_id)
                graph.add((node, PROV.qualifiedDerivation, derivation))
                graph.add((derivation, RDF.type, PROV.Derivation))
                graph.add((derivation, PROV.entity, iri("engram", parent_id)))

        for position, claim in enumerate(rejections):
            node = iri("rejected-claim", claim.claim_id, position)
            graph.add((node, RDF.type, eng.RejectedClaim))
            graph.add((node, DCTERMS.identifier, Literal(claim.claim_id)))
            graph.add((node, eng.tenant, tenant))
            graph.add((node, eng.content, Literal(claim.content)))
            graph.add((node, eng.rejectionReason,
                       reasons.get(claim.reason.partition(":")[0], eng.schemaViolation)))
            graph.add((node, recall.rejectionDetail, Literal(claim.reason)))
            graph.add((node, recall.claimedQuote, Literal(claim.quote)))
            graph.add((node, recall.sourceId, Literal(claim.source_id)))
            graph.add((node, PROV.generatedAtTime, timestamp(claim.created_at)))

        for migration in migrations:
            node = iri("migration", migration.migration_id)
            graph.add((node, RDF.type, recall.ConceptMigration))
            graph.add((node, RDF.type, PROV.Activity))
            graph.add((node, recall.fromEngram, iri("engram", migration.from_engram_id)))
            if migration.to_engram_id is not None:
                graph.add((node, recall.toEngram, iri("engram", migration.to_engram_id)))
            graph.add((node, recall.sourceId, Literal(migration.source_id)))
            graph.add((node, recall.revisionHash, Literal(migration.revision_hash)))
            graph.add((node, recall.reason, Literal(migration.reason)))
            graph.add((node, PROV.endedAtTime, timestamp(migration.created_at)))

        for event in events:
            node = iri("recall", event.recall_id)
            graph.add((node, RDF.type, recall.RecallEvent))
            graph.add((node, RDF.type, PROV.Activity))
            graph.add((node, recall.sourceId, Literal(event.source_id)))
            graph.add((node, recall.revisionHash, Literal(event.revision_hash)))
            graph.add((node, recall.reason, Literal(event.reason)))
            graph.add((node, PROV.endedAtTime, timestamp(event.created_at)))
            for engram_id in event.affected_engram_ids:
                graph.add((node, recall.affectedEngram, iri("engram", engram_id)))

        return graph.serialize(format="turtle")
