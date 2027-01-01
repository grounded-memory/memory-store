# Grounded memory store

Stage 1 queries and verifies Engram Ontology v0.2.0 RDF records against
rdflib and TrustGraph 3.2.5. It does not perform quote matching or assign
verification status; it reads the evidence assertions already in the graph.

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
