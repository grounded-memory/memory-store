# Grounded memory store

Stage 1 queries and verifies Engram Ontology v0.2.0 RDF records against
rdflib and TrustGraph 3.2.5. That path does not perform quote matching or
assign verification status; it reads the evidence assertions already in the
graph. The separate [Recall Memory](#recall-memory) API does match quotes.

## Offline quickstart

With Python 3.10 or newer and Bash:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest
scripts/load_and_verify.sh --rdflib-only \
  vendor/engram-ontology/examples/evidence-grounding.ttl \
  tests/fixtures/multi-doc.ttl
```

The script runs SHACL and fails if Q3 finds any unsupported citations. With
both fixtures, Q4 returns 5 engrams, 7 evidence segments and 4 rejected
claims. Artifacts are stored under a fresh `out/run.*` directory by default.
Offline mode uses only vendored assets and does not contact TrustGraph.

## Live reproduction

Install the pinned CLI with `python -m pip install -e '.[trustgraph]'`.
Use a running TrustGraph 3.2.5 instance with a configured flow and a fresh,
isolated collection. The script writes to the collection and registers an
ontology under ID `engram` in the target workspace; use a workspace where
that registration is intended. Configure `TRUSTGRAPH_TOKEN` in your
environment before running:

```sh
TRUSTGRAPH_URL=http://localhost:8888/ COLLECTION=grounded-mvp \
  scripts/load_and_verify.sh vendor/engram-ontology/examples/evidence-grounding.ttl
```

The script registers the vocabulary, loads the ontology and one or more RDF
files, polls summary and triple counts for up to 30 seconds, and saves all
four TrustGraph SELECT outputs. It exports up to 50,000 triples, validates
that export against the shapes, checks that no RDF triples were lost or
added, and compares the query outputs to rdflib. TrustGraph 3.2.5's loader
turns blank nodes into relative IRIs, so live mode first maps blank nodes to
stable, file-scoped absolute IRIs in a transport copy. Inputs stay unchanged.
The live rdflib baseline uses those same transport copies.

See the [January 1, 2027 live parity evidence](docs/evidence/README.md)
for the TrustGraph 3.2.5 results.

TrustGraph 3.2.5 can return the expected row counts for Q1 and Q2 but leave
`quote` and `source` unbound when property paths are used inside nested
`OPTIONAL` blocks. Keep these queries in their flat `OPTIONAL` form: use
explicit triples for the selector and `UNION` for the two source predicates.

Optional environment variables: `ENGRAM_ONTOLOGY_DIR` (a checkout containing
`ontology/engram.ttl` and `shapes/engram.shacl.ttl`; defaults to the vendored
files), `OUT` (artifact parent), and `PY` (Python executable).

## Recall Memory

The Python API stores claims only when their quotes occur in the source, and
recalls everything derived from a source when that source changes:

```python
from grounded_memory_store import (ClaimInput, SimpleQuoteExtractor, SQLiteRecallStore,
                                   ingest_document, recall_source, reverify_pending)

extractor = SimpleQuoteExtractor()
with SQLiteRecallStore("recall.db") as store:
    ingest_document("team", "memo", "Ship on Monday. Use the blue box.", [
        ClaimInput("day", "Shipping is on Monday.", "memo", "Ship on Monday"),
        ClaimInput("box", "Boxes are blue.", "memo", "Use the blue box"),
    ], extractor=extractor, store=store)
    recall_source(store, "team", "memo", "rev-2", new_text="Ship on Friday. Use the blue box.")
    for result in reverify_pending(store, "team", extractor=extractor):
        print(result.engram_id, result.status)  # box active, day rejected
    turtle = store.export_turtle("team")
```

- Omit `new_text` to retract a source, or pass `span_range` to recall part of it.
- Use `recall_source`, not ingest, to revise a source. Ingesting changed text
  does not recheck engrams already grounded in it.
- Check `truncated` on the report: if it is set, `max_depth` or the node limit
  left some derived engrams active.
- Re-verification checks that a quote still occurs, not that it still supports
  the meaning of the claim.
- The Turtle export passes the vendored SHACL shapes. Because `eng:active`
  requires an evaluation gate, active engrams export as `eng:candidate`, with
  the store status in `recall:lifecycleStatus`. Engram-to-engram derivation
  uses `prov:qualifiedDerivation`. `eng:strength` is a fixed 0.5 placeholder.

## Python CLI

```sh
v=vendor/engram-ontology
python -m grounded_memory_store query --ontology "$v/ontology/engram.ttl" \
  --data "$v/examples/evidence-grounding.ttl" --out results.json
python -m grounded_memory_store validate --ontology "$v/ontology/engram.ttl" \
  --shapes "$v/shapes/engram.shacl.ttl" --data "$v/examples/evidence-grounding.ttl"
python -m grounded_memory_store check-parity --rdflib results.json --trustgraph-dir /path/to/outputs
```

Q1 lists engrams and their evidence, Q2 lists rejected claims, Q3 flags
`notFound`, `unchecked`, or source/provenance mismatches on engram citations,
and Q4 counts the three record types. Q3 is intentionally stricter than
upstream SHACL about `unchecked`.

Parity compares projected values and row multiplicity, not row order.
Each output file must use the query stem and `.json`, `.tsv`, or `.txt`.
Prefer `tg-invoke-sparql-query --format json`: table output can lose literal
whitespace and cannot represent multiline cells faithfully. The 3.2.5 CLI's
JSON emits lexical strings, not full RDF terms; it drops datatype and
language metadata and cannot distinguish an unbound cell from an empty
string. Query parity uses the same projection, canonical decimals, and
integer counts/locators. Live export comparison separately checks the RDF,
including literal language and datatype.

Apache-2.0 for this project; the pinned Engram vocabulary, shapes, and
synthetic example are CC BY 4.0. See `NOTICE` for attribution and provenance.

Part of the [grounded-memory](https://github.com/grounded-memory) project.
