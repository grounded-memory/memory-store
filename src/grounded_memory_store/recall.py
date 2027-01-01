"""Recall everything derived from a changed source, then re-verify it.

Re-verification checks that quotes still occur in the source. It does not judge
whether a surviving quote still supports the meaning of the claim.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Sequence

from .evidence_index import EvidenceIndex
from .ingest import ground_quote, is_inactive_parent
from .ports import (ACTIVE, RECALLED, REJECTED, ConceptMigrationRecord, EngramRecord, ExtractorPort,
                    MemoryStorePort, QuoteAnchor, RecallEventRecord, RecallReport, RejectedClaimRecord,
                    ReverificationItem, ReverifyResult, Span, utc_now)


def _report(event: RecallEventRecord, *, replay: bool) -> RecallReport:
    return RecallReport(
        recall_id=event.recall_id, tenant_id=event.tenant_id, source_id=event.source_id,
        revision_hash=event.revision_hash, reason=event.reason,
        affected_engram_ids=event.affected_engram_ids,
        queued_reverification_ids=event.queued_reverification_ids,
        rejected_claim_ids=event.rejected_claim_ids, idempotent_replay=replay,
        truncated=event.truncated, created_at=event.created_at)


def _reject(store: MemoryStorePort, engram: EngramRecord, reason: str) -> None:
    store.record_rejected_claim(RejectedClaimRecord(
        engram.engram_id, engram.tenant_id, engram.source_id, engram.content,
        engram.anchors[0].quote if engram.anchors else "", reason))


def recall_source(store: MemoryStorePort, tenant_id: str, source_id: str, revision_hash: str, *,
                  new_text: str | None = None, reason: str = "retracted",
                  span_range: Span | None = None, max_depth: int = 10) -> RecallReport:
    """Recall every engram that depends on a source, and queue it for re-verification.

    Without ``new_text`` the source, or only ``span_range`` of it, is retracted
    and can no longer ground claims. With ``new_text`` the source is revised.
    ``span_range`` refers to the text stored before this call.

    Each ``(tenant_id, source_id, revision_hash)`` is processed once; repeats
    return the recorded report. If the report is ``truncated``, call again with
    a larger ``max_depth`` and a different ``revision_hash``.
    """
    if not tenant_id or not source_id or not revision_hash:
        raise ValueError("tenant_id, source_id and revision_hash are required")

    with store.transaction():
        recorded = store.get_recall_event(tenant_id, source_id, revision_hash)
        if recorded is not None:
            return _report(recorded, replay=True)

        found = EvidenceIndex(store).traverse(tenant_id, source_id, max_depth=max_depth,
                                              span_range=span_range)
        if new_text is None:
            store.retract_source(tenant_id, source_id, span_range=span_range)
            rejection_reason = f"source_retracted:{reason}"
        else:
            store.put_source(tenant_id, source_id, new_text, reinstate=True)
            rejection_reason = None

        affected: list[str] = []
        rejected: list[str] = []
        for engram_id in found.engram_ids:
            engram = store.get_engram(tenant_id, engram_id)
            # Engrams still awaiting an earlier recall are requeued for this one.
            if engram is None or engram.status not in (ACTIVE, RECALLED):
                continue
            already_rejected = any(item.rejection_reason for item in
                                   store.list_reverifications(tenant_id, engram_id=engram_id))
            store.mark_recalled(tenant_id, engram_id, reason)
            store.enqueue_reverification(ReverificationItem(
                tenant_id, engram_id, source_id, revision_hash, rejection_reason))
            affected.append(engram_id)
            if rejection_reason is not None and not already_rejected:
                _reject(store, engram, rejection_reason)
                rejected.append(engram_id)

        event = RecallEventRecord(
            recall_id=f"recall-{uuid.uuid4().hex}", tenant_id=tenant_id, source_id=source_id,
            revision_hash=revision_hash, reason=reason, affected_engram_ids=affected,
            queued_reverification_ids=list(affected), created_at=utc_now(),
            rejected_claim_ids=rejected, truncated=found.truncated)
        store.record_recall_event(event)
        return _report(event, replay=False)


def _ground_engram(store: MemoryStorePort, engram: EngramRecord,
                   extractor: ExtractorPort) -> tuple[list[QuoteAnchor], str | None]:
    """Locate all of an engram's quotes in the current source texts."""
    anchors: list[QuoteAnchor] = []
    for source_id, quote in dict.fromkeys((anchor.source_id, anchor.quote) for anchor in engram.anchors):
        source = store.get_source(engram.tenant_id, source_id)
        if source is None:
            return [], "source_missing"
        found, reason = ground_quote(source, quote, extractor)
        if reason is not None:
            return [], reason
        anchors.extend(found)
    return (anchors, None) if anchors else ([], "ungrounded_quote")


def _reverify(store: MemoryStorePort, tenant_id: str, engrams: Sequence[EngramRecord],
              extractor: ExtractorPort, *, defer: bool) -> list[ReverifyResult]:
    """Settle a batch of recalled engrams together.

    Every grounded engram starts as restorable and is dropped once a parent is
    neither active nor restorable. Settling the batch jointly makes the result
    independent of queue order and lets supported derivation cycles recover.
    With ``defer``, engrams waiting on a recalled parent outside the batch stay
    queued instead of being rejected.
    """
    batch = {engram.engram_id: engram for engram in engrams}
    grounded = {engram_id: _ground_engram(store, engram, extractor) for engram_id, engram in batch.items()}
    rejections = {engram_id: reason for engram_id, (_, reason) in grounded.items() if reason is not None}

    inactive: set[str] = set()
    waiting: set[str] = set()  # Engrams, and parents outside the batch, that are still pending.
    for parent_id in dict.fromkeys(parent for engram in engrams for parent in engram.derived_from):
        if parent_id in batch:
            continue
        parent = store.get_engram(tenant_id, parent_id)
        if defer and parent is not None and parent.status == RECALLED:
            waiting.add(parent_id)
        elif is_inactive_parent(store, tenant_id, parent_id):
            inactive.add(parent_id)

    changed = True
    while changed:
        changed = False
        for engram_id, engram in batch.items():
            if engram_id in rejections:
                continue
            if any(parent in rejections or parent in inactive for parent in engram.derived_from):
                rejections[engram_id] = "inactive_parent"
                changed = True
            elif engram_id not in waiting and not waiting.isdisjoint(engram.derived_from):
                waiting.add(engram_id)
                changed = True

    return [_finalize(store, engram, grounded[engram_id][0], rejections.get(engram_id))
            for engram_id, engram in batch.items() if engram_id in rejections or engram_id not in waiting]


def _finalize(store: MemoryStorePort, engram: EngramRecord, anchors: list[QuoteAnchor],
              rejection: str | None) -> ReverifyResult:
    tenant_id, engram_id = engram.tenant_id, engram.engram_id
    items = store.list_reverifications(tenant_id, engram_id=engram_id)
    source = store.get_source(tenant_id, engram.source_id)
    revision_hash = items[-1].revision_hash if items else source.source_hash if source else ""

    if rejection is None:
        migrated = anchors != engram.anchors
        updated = replace(engram, status=ACTIVE, recall_reason=None, anchors=anchors,
                          revision=engram.revision + int(migrated))
    else:
        migrated = True
        updated = replace(engram, status=REJECTED)
        if not any(item.rejection_reason for item in items):
            _reject(store, engram, rejection)

    migration_id = None
    if migrated:
        migration_id = f"migration-{uuid.uuid4().hex}"
        store.record_concept_migration(ConceptMigrationRecord(
            migration_id, tenant_id, engram_id, engram_id if rejection is None else None,
            engram.source_id, revision_hash, rejection or "reverified"))
    store.put_engram(updated)
    store.dequeue_reverification(tenant_id, engram_id)
    return ReverifyResult(engram_id, tenant_id, updated.status, rejection is None, updated.revision,
                          rejection, tuple(updated.anchors), migration_id)


def reverify_engram(store: MemoryStorePort, tenant_id: str, engram_id: str, *, extractor: ExtractorPort,
                    new_source_text: str | None = None) -> ReverifyResult:
    """Restore one recalled engram if it is still supported, or finalize it as rejected.

    A parent that is still recalled counts as unsupported, so re-verify parents
    first or use ``reverify_pending``. Engrams that are not recalled are
    returned unchanged. ``new_source_text`` becomes the engram's current source
    text. Raises ``LookupError`` if the tenant has no such engram.
    """
    with store.transaction():
        engram = store.get_engram(tenant_id, engram_id)
        if engram is None:
            raise LookupError(f"No engram {engram_id!r} for this tenant")
        if engram.status != RECALLED:
            return ReverifyResult(engram_id, tenant_id, engram.status, False, engram.revision,
                                  "not_recalled", tuple(engram.anchors))
        if new_source_text is not None:
            store.put_source(tenant_id, engram.source_id, new_source_text)
        return _reverify(store, tenant_id, [engram], extractor, defer=False)[0]


def reverify_pending(store: MemoryStorePort, tenant_id: str, *, extractor: ExtractorPort,
                     source_id: str | None = None) -> list[ReverifyResult]:
    """Re-verify the queue, optionally only engrams queued by one source's recall.

    Results follow queue order. With ``source_id``, engrams whose parents are
    still pending because of another source's recall stay queued and are omitted.
    """
    with store.transaction():
        queued = dict.fromkeys(item.engram_id for item in
                               store.list_reverifications(tenant_id, source_id=source_id))
        engrams = [engram for engram_id in queued
                   if (engram := store.get_engram(tenant_id, engram_id)) is not None
                   and engram.status == RECALLED]
        return _reverify(store, tenant_id, engrams, extractor, defer=True)
