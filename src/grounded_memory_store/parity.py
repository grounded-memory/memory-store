"""Compare projected values without depending on row order or CLI formatting."""

from collections import Counter
from decimal import Decimal, InvalidOperation
import json
import re

from rdflib import BNode
from rdflib.util import from_n3

IRI_COLUMNS = {"engram", "segment", "claim", "status", "source", "verificationStatus", "rejectionReason"}
INTEGER_COLUMNS = {"page", "line", "engrams", "evidenceSegments", "rejectedClaims"}
OUTPUT_SUFFIXES = (".json", ".tsv", ".txt")


def _cell(column, value):
    if isinstance(value, dict):
        if "value" in value:  # SPARQL results JSON
            value = ("_:" if value.get("type") == "bnode" else "") + value["value"]
        elif value.get("t") == "i":  # TrustGraph wire term
            value = value["i"]
        elif value.get("t") == "l":
            value = value["v"]
        else:
            raise ValueError(f"Unknown term encoding in {column}")
    if value is None or (type(value) is str and value == ""):
        # TrustGraph 3.2.5 projects both unbound and empty literals as "".
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError(f"Unexpected value in {column}: {value!r}")
    if isinstance(value, BNode):
        return f"_:{value}"
    text = str(value)
    if column in IRI_COLUMNS and text.startswith("<") and text.endswith(">"):
        return text[1:-1]
    if column in INTEGER_COLUMNS:
        return int(text)
    if column == "strength":
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal strength: {text!r}") from exc
        if not number.is_finite():
            raise ValueError(f"Invalid decimal strength: {text!r}")
        if number.is_zero():
            return "0"
        fixed = format(number, "f")
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed
    return text


def _row_key(row):
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_rows(rows):
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected a row object")
        result = {}
        for key, value in row.items():
            column = str(key).removeprefix("?")
            cell = _cell(column, value)
            if cell is not None:
                result[column] = cell
        if not result:
            raise ValueError("Expected at least one bound value per row")
        normalized.append(result)
    return sorted(normalized, key=_row_key)


def parse_output(text):
    """Parse 3.2.5 JSON/table, SPARQL Results JSON, or tab-separated output."""
    if text.strip() == "No results.":
        return []
    if text.lstrip().startswith(("[", "{")):
        payload = json.loads(text, parse_float=Decimal)
        if isinstance(payload, dict):
            results = payload.get("results")
            payload = results.get("bindings") if isinstance(results, dict) else None
        if not isinstance(payload, list):
            raise ValueError("Expected SELECT rows in JSON output")
        return normalize_rows(payload)

    lines = text.splitlines()
    if not lines:
        raise ValueError("Empty TrustGraph output (expected SELECT results)")
    if len(lines) > 1 and re.fullmatch(r"-+(?:\+-+)*", lines[1]):
        # TrustGraph pads each field to the width encoded in the separator.
        # Using these widths preserves embedded ' | ' inside literal cells.
        segments = lines[1].split("+")
        widths = [len(part) - (i > 0) - (i < len(segments) - 1) for i, part in enumerate(segments)]
        if any(width < 1 for width in widths):
            raise ValueError("Malformed TrustGraph table separator")

        def table_cells(line):
            cells = []
            for width in widths[:-1]:
                if line[width:width + 3] != " | ":
                    raise ValueError("Malformed TrustGraph table; use --format json")
                cells.append(line[:width].rstrip(" "))
                line = line[width + 3:]
            if len(line) > widths[-1]:
                raise ValueError("Malformed TrustGraph table; use --format json")
            return cells + [line.rstrip(" ")]

        columns = table_cells(lines[0])
        cells = [table_cells(line) for line in lines[2:]]
    else:
        columns = lines[0].split("\t")
        if not all(re.fullmatch(r"\??[A-Za-z_]\w*", name) for name in columns):
            raise ValueError("Unrecognized TrustGraph table or TSV header")
        sparql_tsv = all(name.startswith("?") for name in columns)
        cells = [line.split("\t") for line in lines[1:]]
        if sparql_tsv:
            cells = [[from_n3(cell) if cell.startswith(('"', '<', '_:')) else cell
                      for cell in row] for row in cells]
    if len(set(columns)) != len(columns) or any(len(row) != len(columns) for row in cells):
        raise ValueError("Malformed TrustGraph output columns")
    return normalize_rows(dict(zip(columns, row)) for row in cells)


def compare_rows(expected, actual):
    """Return multiset differences as lists (including duplicate rows)."""
    left = Counter(_row_key(row) for row in normalize_rows(expected))
    right = Counter(_row_key(row) for row in normalize_rows(actual))
    return ([json.loads(row) for row in sorted((left - right).elements())],
            [json.loads(row) for row in sorted((right - left).elements())])


def compare_directory(expected, directory):
    """Return per-query missing/unexpected rows or output errors."""
    differences = {}
    for name, rows in sorted(expected.items()):
        paths = [directory / f"{name}{suffix}" for suffix in OUTPUT_SUFFIXES]
        found = [path for path in paths if path.is_file()]
        if len(found) != 1:
            differences[name] = {"error": "Missing output" if not found else "Ambiguous output"}
            continue
        try:
            actual = parse_output(found[0].read_text(encoding="utf-8"))
            missing, unexpected = compare_rows(rows, actual)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            differences[name] = {"error": str(exc)}
            continue
        if missing or unexpected:
            differences[name] = {"missing": missing, "unexpected": unexpected}
    return differences
