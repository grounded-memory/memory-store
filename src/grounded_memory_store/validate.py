"""Validate Turtle data against the Engram Ontology SHACL shapes."""

from pyshacl import validate

from .queries import load_graph


def validate_graph(graph, *, ontology, shapes):
    return validate(graph, ont_graph=load_graph([ontology]), shacl_graph=load_graph([shapes]),
                    inference="none", advanced=True)
