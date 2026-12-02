"""Replay the source-data fixture with a small, unmapped OWL vocabulary imported into its graph."""
import json
from urllib.parse import quote

import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import OWL, RDF, RDFS

from context_export import cli
from context_export.crawl import edge_key
from context_export.snapshot import build
from context_export.writers import markdown
from context_export.writers.owl import CX, OwlWriter
from context_export.writers.taxi import TaxiWriter

from .conftest import API_CALLS, crawl_fixture

IRI = "https://example.org/vocabulary#"
PARENT = "ontology-schema:" + IRI + "Parcel"
CHILD = "ontology-schema:" + IRI + "PriorityParcel"


@pytest.fixture
def imported_snapshot():
    result, budget = crawl_fixture(API_CALLS)
    graph = result["graph"]
    for label in ("Parcel", "PriorityParcel"):
        graph.add_node("ontology-schema:" + IRI + label, {
            "nodeType": "AWS::CONTEXT::ONTOLOGY_CLASS", "classLabel": label, "termKind": "CLASS",
            "iri": IRI + label, "definition": f"Example {label}.",
        }, "traverse")
    graph.add_edge(CHILD, PARENT, {"edgeType": "rdfs:subClassOf"}, "traverse")
    column = next(n["id"] for n in graph.nodes.values() if n["properties"].get("columnName") == "settlement_ref")
    graph.add_edge(column, CHILD, {"edgeType": "MAPPED_TO"}, "traverse")
    graph.add_edge(column, CHILD, {"edgeType": "skos:related"}, "traverse")
    alias = "iri:" + quote(IRI + "PriorityParcel", safe=":/")
    result["curation"]["changeSets"].append({
        "id": "cs-example", "status": "PUBLISHED", "generatedBy": "DIRECT_MODIFICATION",
        "operations": [{"put": {"entity": {"edgeId": {"from": column, "to": alias}},
                                "properties": {"edgeType": {"stringValue": "MAPPED_TO"}}}}],
    })
    result["curation"]["proposals"].append({"id": "cp-example", "changeSetId": "cs-example", "status": "APPROVED"})
    return build(result, region="eu-west-1", transport="replay", budget_report=budget.report())


def test_taxi_exports_unmapped_imported_classes_and_inheritance(imported_snapshot, tmp_path):
    TaxiWriter(imported_snapshot, tmp_path, name="example").write()
    types = (tmp_path / "example-ontology/src/types.taxi").read_text()

    assert "type Parcel inherits String\n" in types
    assert "type PriorityParcel inherits Parcel\n" in types
    assert f'nodeId = "{CHILD}"' in types


def test_owl_exports_unmapped_imported_classes_and_subclass_edges(imported_snapshot, tmp_path):
    path = tmp_path / "example.ttl"
    report = OwlWriter(imported_snapshot).write(path)
    graph = Graph().parse(path, format="turtle")
    child = graph.value(predicate=CX.nodeId, object=Literal(CHILD))
    parent = graph.value(predicate=CX.nodeId, object=Literal(PARENT))

    assert report["ok"]
    assert child == URIRef(IRI + "PriorityParcel") and parent == URIRef(IRI + "Parcel")
    assert (child, RDF.type, OWL.Class) in graph and (parent, RDF.type, OWL.Class) in graph
    assert (child, RDFS.subClassOf, parent) in graph


def test_grounding_preserves_one_edge_per_source_target_and_kind(imported_snapshot):
    edges = imported_snapshot["edges"]
    mapped = [e for e in edges if e["type"] == "MAPPED_TO"]

    assert len(mapped) == 1
    edge = mapped[0]
    assert edge["to"] == CHILD and set(edge["seenBy"]) == {"traverse", "changelog"}
    assert edge["curation"]["state"] == "approved"
    assert any(e["from"] == edge["from"] and e["to"] == CHILD and e["type"] == "skos:related" for e in edges)
    child = next(t for t in imported_snapshot["terms"] if t["nodeId"] == CHILD)
    assert child["links"].count({"edge": "MAPPED_TO", "from": edge["from"]}) == 1


def test_cli_regenerates_an_older_snapshot_with_imported_nodes(imported_snapshot, tmp_path):
    snapshot = imported_snapshot
    snapshot["terms"] = []
    mapped = next(e for e in snapshot["edges"] if e["type"] == "MAPPED_TO")
    alias = "iri:" + quote(IRI + "PriorityParcel", safe=":/")
    snapshot["edges"].append({**mapped, "to": alias, "seenBy": ["changelog"]})
    snapshot["crawl"]["onlyInChangelog"]["edges"].append(edge_key(mapped["from"], alias, "MAPPED_TO"))
    mapped["seenBy"] = ["traverse"]
    mapped["curation"] = {"state": "unknown", "reviewed": False, "changes": []}
    path = tmp_path / "old.json"
    path.write_text(json.dumps(snapshot))

    out = tmp_path / "export"
    cli.main(["--from-snapshot", str(path), "--out", str(out), "--format", "json,taxi,owl,md", "--quiet"])

    saved = json.loads((out / "snapshot.json").read_text())
    assert {t["name"] for t in saved["terms"]} == {"Parcel", "PriorityParcel"}
    assert saved["counts"]["terms"] == saved["coverage"]["terms"]["found"] == 2
    assert saved["crawl"]["onlyInChangelog"]["edges"] == []
    assert [e["curation"]["state"] for e in saved["edges"] if e["type"] == "MAPPED_TO"] == ["approved"]
    assert "type PriorityParcel inherits Parcel" in next(out.rglob("types.taxi")).read_text()
    assert "rdfs:subClassOf" in next(out.glob("*.ttl")).read_text()
    assert "| PriorityParcel |" in (out / "data-dictionary.md").read_text()


def test_grounding_to_an_imported_property_is_visible_once_in_each_format(imported_snapshot, tmp_path):
    snapshot = imported_snapshot
    edge = next(e for e in snapshot["edges"] if e["type"] == "MAPPED_TO")
    prop_iri = IRI + "trackingCode"
    prop = {**next(n for n in snapshot["nodes"] if n["id"] == CHILD), "id": "ontology-schema:" + prop_iri,
            "type": "AWS::CONTEXT::ONTOLOGY_PROPERTY", "name": "trackingCode",
            "properties": {"iri": prop_iri, "classLabel": "trackingCode", "termKind": "DATATYPE_PROPERTY"}}
    snapshot["nodes"].append(prop)
    snapshot["edges"].append({**edge, "to": prop["id"]})

    TaxiWriter(snapshot, tmp_path, name="example").write()
    graph = OwlWriter(snapshot).build()
    dictionary = markdown.dictionary_md(snapshot)

    source = graph.value(predicate=CX.nodeId, object=Literal(edge["from"]))
    assert (source, CX.mappedTo, URIRef(prop_iri)) in graph
    types = (tmp_path / "example-ontology/src/types.taxi").read_text()
    assert types.count(prop_iri) == 1
    assert dictionary.count(prop_iri) == 1
