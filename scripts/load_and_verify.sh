#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PY:-python3}"
SRC="${ENGRAM_ONTOLOGY_DIR:-$ROOT/vendor/engram-ontology}"
ONTOLOGY="$SRC/ontology/engram.ttl"
SHAPES="$SRC/shapes/engram.shacl.ttl"
TRUSTGRAPH_URL="${TRUSTGRAPH_URL:-http://localhost:8888/}"
COLLECTION="${COLLECTION:-grounded-mvp}"
OUT="${OUT:-$ROOT/out}"

usage() {
    echo "Usage: $0 [--rdflib-only] FILE.ttl [FILE.ttl ...]"
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --rdflib-only) offline=1; shift ;;
    *) offline=0 ;;
esac
if [[ $# -lt 1 ]]; then usage >&2; exit 2; fi

for path in "$@"; do
    if [[ "$path" != *.ttl || ! -f "$path" ]]; then
        echo "Expected an existing .ttl input: $path" >&2
        exit 2
    fi
done
if [[ ! -f "$ONTOLOGY" || ! -f "$SHAPES" ]]; then
    echo "Missing Engram ontology or shapes under $SRC" >&2
    exit 2
fi
if [[ "$offline" == 0 ]]; then
    : "${TRUSTGRAPH_TOKEN:?Set TRUSTGRAPH_TOKEN for live TrustGraph}"
    export TRUSTGRAPH_TOKEN
    for cmd in tg-put-ontology tg-load-knowledge tg-invoke-sparql-query tg-graph-to-turtle; do
        if ! command -v "$cmd" >/dev/null; then
            echo "Missing $cmd (install trustgraph-cli==3.2.5)" >&2
            exit 2
        fi
    done
fi

mkdir -p "$OUT"
RUN="$(mktemp -d "$OUT/run.XXXXXXXX")"
echo "Artifacts: $RUN"
"$PY" -m grounded_memory_store validate --ontology "$ONTOLOGY" --shapes "$SHAPES" --data "$@"

if [[ "$offline" == 0 ]]; then
    mkdir "$RUN/transport" "$RUN/trustgraph"
    "$PY" "$ROOT/scripts/_trustgraph.py" prepare "$RUN/transport" "$ONTOLOGY" "$@"
    baseline_ontology="$RUN/transport/0.ttl"
    inputs=()
    for ((i=1; i<=$#; i++)); do inputs+=("$RUN/transport/$i.ttl"); done
else
    baseline_ontology="$ONTOLOGY"
    inputs=("$@")
fi

"$PY" -m grounded_memory_store query --ontology "$baseline_ontology" --data "${inputs[@]}" --out "$RUN/rdflib.json"
"$PY" - "$RUN/rdflib.json" <<'PYEOF'
import json
import sys
from grounded_memory_store.queries import Q3, Q4

with open(sys.argv[1], encoding="utf-8") as f:
    rows = json.load(f)
if rows[Q3]:
    sys.exit(f"Unsupported citations: {rows[Q3]}")
print("Summary:", rows[Q4][0])
PYEOF

if [[ "$offline" == 1 ]]; then
    echo "Offline verification passed"
    exit 0
fi

tg-put-ontology -u "$TRUSTGRAPH_URL" -i engram "$ONTOLOGY"
tg-load-knowledge -u "$TRUSTGRAPH_URL" -C "$COLLECTION" -i urn:doc:engram-ontology "$baseline_ontology"
for ((i=0; i<${#inputs[@]}; i++)); do
    tg-load-knowledge -u "$TRUSTGRAPH_URL" -C "$COLLECTION" -i "urn:doc:engram-input:$((i+1))" "${inputs[i]}"
done

"$PY" "$ROOT/scripts/_trustgraph.py" poll "$TRUSTGRAPH_URL" "$COLLECTION" \
    "$ROOT/queries/q4-summary-counts.rq" "$RUN/rdflib.json" "$RUN/transport"
for query in "$ROOT"/queries/*.rq; do
    tg-invoke-sparql-query -u "$TRUSTGRAPH_URL" -C "$COLLECTION" -i "$query" --format json \
        > "$RUN/trustgraph/$(basename "$query" .rq).json"
done

tg-graph-to-turtle -u "$TRUSTGRAPH_URL" -C "$COLLECTION" -l 50000 > "$RUN/export.ttl"
"$PY" -m grounded_memory_store validate --ontology "$ONTOLOGY" --shapes "$SHAPES" --data "$RUN/export.ttl"
"$PY" "$ROOT/scripts/_trustgraph.py" check-export "$RUN/export.ttl" "$RUN/transport"
"$PY" -m grounded_memory_store check-parity --rdflib "$RUN/rdflib.json" --trustgraph-dir "$RUN/trustgraph"
