"""Find the engrams that depend on a source, directly or through derivation."""

from __future__ import annotations

from dataclasses import dataclass

from .ports import MemoryStorePort, Span, spans_overlap


@dataclass(frozen=True)
class Traversal:
    """Engram IDs in BFS order, and whether a bound left some dependents out."""

    engram_ids: list[str]
    truncated: bool = False


class EvidenceIndex:
    """A reverse index from sources to dependent engrams, read live from the store."""

    def __init__(self, store: MemoryStorePort) -> None:
        self._store = store

    def grounded_engrams(self, tenant_id: str, source_id: str, *,
                         span_range: Span | None = None) -> list[str]:
        """Return engrams quoting the source, optionally only those overlapping a span.

        ``span_range`` is half-open and refers to the current source text. An
        anchor made against an older revision has incomparable offsets, so it
        counts as overlapping: recalling too much can be undone by
        re-verification, while missing a dependent cannot.
        """
        if span_range is not None and not 0 <= span_range[0] < span_range[1]:
            raise ValueError("span_range must satisfy 0 <= start < end")
        source = self._store.get_source(tenant_id, source_id) if span_range is not None else None
        found: dict[str, None] = {}
        for engram_id, anchor in self._store.list_anchors(tenant_id, source_id):
            if (span_range is None
                    or (source is not None and anchor.source_hash != source.source_hash)
                    or spans_overlap((anchor.start_offset, anchor.end_offset), span_range)):
                found[engram_id] = None
        return list(found)

    def traverse(self, tenant_id: str, source_id: str, *, max_depth: int = 10, max_nodes: int = 10000,
                 span_range: Span | None = None) -> Traversal:
        """Walk from grounded engrams through at most ``max_depth`` derivation hops.

        ``max_nodes`` bounds the total number of engrams returned, including
        the directly grounded ones. Engrams are followed whatever their status.
        """
        if max_depth < 0 or max_nodes < 0:
            raise ValueError("max_depth and max_nodes must not be negative")
        visited: dict[str, None] = {}
        frontier = self.grounded_engrams(tenant_id, source_id, span_range=span_range)
        depth = 0
        while frontier:
            if depth > max_depth:
                return Traversal(list(visited), truncated=True)
            for engram_id in frontier:
                if len(visited) >= max_nodes:
                    return Traversal(list(visited), truncated=True)
                visited[engram_id] = None
            frontier = list(dict.fromkeys(
                child for parent in frontier for child in self._store.list_derived(tenant_id, parent)
                if child not in visited))
            depth += 1
        return Traversal(list(visited))

    def find_derived(self, tenant_id: str, source_id: str, *, max_depth: int = 10,
                     max_nodes: int = 10000, span_range: Span | None = None) -> list[str]:
        return self.traverse(tenant_id, source_id, max_depth=max_depth, max_nodes=max_nodes,
                             span_range=span_range).engram_ids


def find_derived_engrams(store: MemoryStorePort, tenant_id: str, source_id: str, *, max_depth: int = 10,
                         max_nodes: int = 10000, span_range: Span | None = None) -> list[str]:
    """Return the engrams that depend on a source, in deterministic BFS order."""
    return EvidenceIndex(store).find_derived(tenant_id, source_id, max_depth=max_depth,
                                             max_nodes=max_nodes, span_range=span_range)
