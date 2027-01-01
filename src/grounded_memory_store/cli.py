"""Command line for the grounded memory store."""

import argparse
import json
from pathlib import Path
import sys

from rdflib.exceptions import ParserError

from .parity import compare_directory
from .queries import json_text, load_graph, query_paths, run_queries
from .validate import validate_graph


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    query = commands.add_parser("query", help="Run the four Engram SELECT queries")
    query.add_argument("--out", type=Path, help="Write results here instead of stdout")
    validate = commands.add_parser("validate", help="Run SHACL validation")
    validate.add_argument("--shapes", type=Path, required=True)
    for command in (query, validate):
        command.add_argument("--ontology", type=Path, required=True)
        command.add_argument("--data", type=Path, nargs="+", required=True, action="extend")
    parity = commands.add_parser("check-parity", help="Compare all four SELECT results")
    parity.add_argument("--rdflib", type=Path, required=True)
    parity.add_argument("--trustgraph-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "query":
            text = json_text(run_queries(load_graph([args.ontology, *args.data])))
            if args.out is None:
                print(text, end="")
            else:
                args.out.write_text(text, encoding="utf-8")
        elif args.command == "validate":
            conforms, _, report = validate_graph(
                load_graph(args.data), ontology=args.ontology, shapes=args.shapes)
            print(report, end="\n" if not report.endswith("\n") else "")
            return 0 if conforms else 1
        else:
            expected = json.loads(args.rdflib.read_text(encoding="utf-8"))
            if (not isinstance(expected, dict) or set(expected) != {path.stem for path in query_paths()}
                    or not all(isinstance(rows, list) for rows in expected.values())):
                raise ValueError("rdflib JSON must contain results for all four queries")
            differences = compare_directory(expected, args.trustgraph_dir)
            if differences:
                print(json_text(differences), end="", file=sys.stderr)
                return 1
            print("Parity OK (all four queries)")
    except (OSError, ValueError, ParserError, SyntaxError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1
    return 0
