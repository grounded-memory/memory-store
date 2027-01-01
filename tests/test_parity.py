import json

import pytest

from grounded_memory_store.parity import compare_rows, parse_output


def test_parse_cli_json_preserves_lexical_text():
    quote = '  Café\n "quoted" | <urn:a>\t  '
    text = json.dumps([{"source": "<urn:source>", "quote": quote, "strength": "0.6500", "line": ""}])
    assert parse_output(text) == [{"source": "urn:source", "quote": quote, "strength": "0.65"}]


def test_parse_typed_results():
    assert parse_output(json.dumps({"head": {"vars": ["source", "page", "quote"]}, "results": {"bindings": [{
        "source": {"type": "uri", "value": "urn:source"},
        "page": {"type": "literal", "value": "012", "datatype": "http://www.w3.org/2001/XMLSchema#positiveInteger"},
        "quote": {"type": "literal", "value": "문서", "xml:lang": "ko"},
    }]}})) == [{"source": "urn:source", "page": 12, "quote": "문서"}]
    assert compare_rows([{"source": "urn:source", "quote": "문서"}], [{
        "source": {"t": "i", "i": "urn:source"}, "quote": {"t": "l", "v": "문서", "ln": "ko"},
    }]) == ([], [])


def test_parse_fixed_width_table():
    assert parse_output("quote   | source    | line\n--------+-----------+-----\nA | B   | urn:event | 2   \n") == [
        {"quote": "A | B", "source": "urn:event", "line": 2},
    ]


def test_parse_tsv():
    assert parse_output('?quote\t?source\t?line\n"Ligne\\tdeux"@fr\t<urn:event>\t002\n') == [
        {"quote": "Ligne\tdeux", "source": "urn:event", "line": 2},
    ]


@pytest.mark.parametrize("text", ["[]", "No results.\n", "?source\t?line\n"])
def test_parse_empty_select(text):
    assert parse_output(text) == []


@pytest.mark.parametrize("text", ["", "Exception: failed\n", "{\"results\": null}", "[[]]", "source\tline\nurn:x"])
def test_malformed_select(text):
    with pytest.raises(ValueError):
        parse_output(text)


def test_duplicates_and_whitespace_are_not_ignored():
    row = {"quote": "leading  space"}
    different = {"quote": "leading space"}
    assert compare_rows([row, row], [different, row]) == ([row], [different])
    assert compare_rows([row, different], [different, row]) == ([], [])
    assert compare_rows([{"strength": "0.123456789012345678901234567891"}],
                        [{"strength": "0.123456789012345678901234567892"}]) != ([], [])
