"""Write claims to memory only when their quotes are grounded in the source."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Sequence

from .ports import (ACTIVE, ClaimInput, EngramRecord, ExtractorPort, IngestResult, MemoryStorePort,
                    QuoteAnchor, RejectedClaimRecord, SourceRecord, spans_overlap)


def _normalize(text: str) -> str:
    """Apply the ontology's normalizedMatch rule: NFC, case folding, collapsed whitespace."""
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _valid_anchor(anchor: QuoteAnchor, source: SourceRecord) -> bool:
    return (bool(anchor.quote.strip())
            and anchor.source_id == source.source_id
            and anchor.source_hash == source.source_hash
            and 0 <= anchor.start_offset < anchor.end_offset <= len(source.text)
            and _normalize(source.text[anchor.start_offset:anchor.end_offset]) == _normalize(anchor.quote))


def ground_quote(source: SourceRecord, quote: str, extractor: ExtractorPort, *,
                 validate_evidence: bool = True) -> tuple[list[QuoteAnchor], str | None]:
    """Return ``(anchors, None)`` for a grounded quote, or ``([], reason)``."""
    if not quote.strip():
        return [], "invalid_evidence_span"
    if source.retracted:
        return [], "source_retracted"
    anchors = extractor.extract_quotes(source.source_id, source.text, quote)
    if not anchors:
        return [], "ungrounded_quote"
    if validate_evidence and not all(_valid_anchor(anchor, source) for anchor in anchors):
        return [], "invalid_evidence_span"
    anchors = [anchor for anchor in anchors
               if not any(spans_overlap((anchor.start_offset, anchor.end_offset), span)
                          for span in source.retracted_spans)]
    return (anchors, None) if anchors else ([], "source_retracted")


def is_inactive_parent(store: MemoryStorePort, tenant_id: str, parent_id: str) -> bool:
    """Whether a parent is recalled or rejected. IDs never seen before do not count."""
    parent = store.get_engram(tenant_id, parent_id)
    if parent is not None:
        return parent.status != ACTIVE
    return bool(store.list_rejected_claims(tenant_id, claim_id=parent_id))


def _claim_id(claim: ClaimInput) -> str:
    """Return the caller's ID, or a content-derived one so that retries are idempotent."""
    if claim.claim_id:
        return claim.claim_id
    identity = json.dumps([claim.source_id, claim.content, claim.quote, sorted(set(claim.derived_from))])
    return "claim-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def ingest_claim(tenant_id: str, source_id: str, source_text: str, claim: ClaimInput, *,
                 extractor: ExtractorPort, store: MemoryStorePort,
                 validate_evidence: bool = True) -> IngestResult:
    """Store the source and write the claim as an active engram if it is grounded.

    Otherwise a rejected claim is recorded and no engram is written. Besides
    failed evidence checks, a claim is rejected if its source was retracted, a
    known parent is not active, or its ID belongs to an engram from another source.

    Passing changed text makes it the current revision but does not recheck
    engrams already grounded in the source. Use ``recall_source`` for revisions.
    """
    if not tenant_id:
        raise ValueError("tenant_id is required")
    claim_id = _claim_id(claim)

    with store.transaction():
        anchors: list[QuoteAnchor] = []
        source = store.put_source(tenant_id, source_id, source_text) if source_id.strip() else None
        if source is None or not claim.source_id.strip():
            reason: str | None = "invalid_evidence_span"
        elif claim.source_id != source_id:
            reason = "source_mismatch"
        else:
            anchors, reason = ground_quote(source, claim.quote, extractor,
                                           validate_evidence=validate_evidence)

        existing = store.get_engram(tenant_id, claim_id)
        if reason is None and existing is not None and existing.source_id != source_id:
            reason = "claim_id_conflict"
        if reason is None and any(is_inactive_parent(store, tenant_id, parent_id)
                                  for parent_id in claim.derived_from if parent_id != claim_id):
            reason = "inactive_parent"

        if reason is not None:
            recorded = {(old.source_id, old.content, old.quote, old.reason)
                        for old in store.list_rejected_claims(tenant_id, claim_id=claim_id)}
            if (source_id, claim.content, claim.quote, reason) not in recorded:
                store.record_rejected_claim(RejectedClaimRecord(
                    claim_id, tenant_id, source_id, claim.content, claim.quote, reason))
            return IngestResult(False, tenant_id, source_id, claim_id, reason=reason)

        engram = EngramRecord(
            engram_id=claim_id, tenant_id=tenant_id, content=claim.content, status=ACTIVE,
            source_id=source_id, anchors=anchors, derived_from=list(dict.fromkeys(claim.derived_from)),
            concept_id=claim.concept_id, metadata=dict(claim.metadata))
        if existing is not None:
            engram.revision = existing.revision
            engram.created_at, engram.updated_at = existing.created_at, existing.updated_at
        if engram != existing:
            if existing is not None:
                engram.revision += 1
                store.dequeue_reverification(tenant_id, claim_id)
            store.put_engram(engram)
        return IngestResult(True, tenant_id, source_id, claim_id, engram_id=claim_id, anchors=tuple(anchors))


def ingest_document(tenant_id: str, source_id: str, source_text: str, claims: Sequence[ClaimInput], *,
                    extractor: ExtractorPort, store: MemoryStorePort) -> list[IngestResult]:
    """Ingest a document's claims atomically, returning results in input order.

    Claims are processed parents first, so a claim listed before a parent that
    turns out to be ungrounded is rejected too.
    """
    if not tenant_id:
        raise ValueError("tenant_id is required")
    by_id: dict[str, list[int]] = {}
    for index, claim in enumerate(claims):
        by_id.setdefault(_claim_id(claim), []).append(index)

    order: list[int] = []
    visited: set[int] = set()
    for root in range(len(claims)):
        stack = [(root, False)]
        while stack:
            index, parents_done = stack.pop()
            if parents_done:
                order.append(index)
            elif index not in visited:
                visited.add(index)
                stack.append((index, True))
                stack.extend((parent, False) for parent_id in reversed(claims[index].derived_from)
                             for parent in reversed(by_id.get(parent_id, [])))

    results: dict[int, IngestResult] = {}
    with store.transaction():
        if source_id.strip():
            store.put_source(tenant_id, source_id, source_text)
        for index in order:
            results[index] = ingest_claim(tenant_id, source_id, source_text, claims[index],
                                          extractor=extractor, store=store)
    return [results[index] for index in range(len(claims))]
