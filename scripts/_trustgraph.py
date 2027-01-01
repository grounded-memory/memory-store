"""Transport and visibility helpers for load_and_verify.sh."""

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

from rdflib import BNode, Graph, Literal, URIRef, XSD
from rdflib.compare import to_canonical_graph

from grounded_memory_store.parity import parse_output
from grounded_memory_store.queries import Q4, load_graph

SKOLEM_PREFIX = "urn:grounded-memory-store:skolem:"


def prepare(out, files):
    # tg-load-knowledge 3.2.5 emits blank nodes as bare relative IRIs. Use
    # stable, file-scoped absolute IRIs instead, without altering the inputs.
    for index, path in enumerate(files):
        graph = load_graph([path])
        if any(isinstance(term, URIRef) and term.startswith(SKOLEM_PREFIX)
               for triple in graph for term in triple):
            raise ValueError(f"{path}: uses the reserved IRI prefix {SKOLEM_PREFIX}")
        prepared = Graph()
        if any(isinstance(term, BNode) for triple in graph for term in triple):
            graph = to_canonical_graph(graph)
        for triple in graph:
            prepared.add(tuple(URIRef(f"{SKOLEM_PREFIX}{index}:{term}")
                               if isinstance(term, BNode) else term for term in triple))
        prepared.serialize(out / f"{index}.ttl", format="turtle")


def wait_until_visible(url, collection, q4, baseline, transport):
    expected_counts = json.loads(baseline.read_text(encoding="utf-8"))[Q4]
    expected_triples = len(load_graph(sorted(transport.glob("*.ttl"))))
    if expected_triples > 50000:
        raise ValueError("Input exceeds the 50,000-triple export limit")
    command = ["tg-invoke-sparql-query", "-u", url, "-C", collection, "--format", "json"]
    deadline = monotonic() + 30
    last = "no response"

    def run(arguments):
        result = subprocess.run(command + arguments, capture_output=True, check=True, text=True,
                                timeout=max(0.001, deadline - monotonic()))
        return result.stdout

    while monotonic() < deadline:
        try:
            counts = parse_output(run(["-i", str(q4)]))
            if counts == expected_counts:
                triples = json.loads(run(["-q", "SELECT (COUNT(*) AS ?triples) WHERE { ?s ?p ?o }"]),
                                     parse_float=Decimal)
                if len(triples) == 1 and int(triples[0]["triples"]) == expected_triples:
                    return
                last = f"total triples: {triples!r} (expected {expected_triples})"
            else:
                last = f"summary counts: {counts!r} (expected {expected_counts!r})"
        except subprocess.CalledProcessError as exc:
            last = exc.stderr.strip() or f"query exited with status {exc.returncode}"
        except subprocess.TimeoutExpired:
            last = "count query timed out"
        except (ValueError, TypeError, KeyError) as exc:
            last = str(exc)
        sleep(max(0, min(1, deadline - monotonic())))
    raise ValueError(f"Collection {collection!r} did not reach expected counts within 30s: {last}")


def check_export(export, transport):
    def rdf_triples(graph):
        # RDF 1.1 plain strings and explicit xsd:string are equivalent.
        return {tuple(Literal(str(term)) if isinstance(term, Literal) and term.datatype == XSD.string
                      else term for term in triple) for triple in graph}

    expected = rdf_triples(load_graph(sorted(transport.glob("*.ttl"))))
    actual = rdf_triples(load_graph([export]))
    if actual != expected:
        raise ValueError(f"Export differs from input: {len(expected - actual)} missing and "
                         f"{len(actual - expected)} unexpected triples")
    print("Export matches the loaded RDF")


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    try:
        if command == "prepare":
            prepare(Path(args[0]), list(map(Path, args[1:])))
        elif command == "poll":
            wait_until_visible(*args[:2], *map(Path, args[2:]))
        elif command == "check-export":
            check_export(*map(Path, args))
        else:
            raise ValueError(f"Unknown command: {command}")
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
