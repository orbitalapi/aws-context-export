import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from context_export.writers import markdown
from context_export.writers.owl import OwlWriter, check, read
from context_export.writers.taxi import TaxiWriter, join_names, primitive

ROOT = Path(__file__).resolve().parents[1]
STRIP = ["example-"]


@pytest.fixture()
def taxi(snap_copy, tmp_path):
    report = TaxiWriter(snap_copy, tmp_path, org="com.acme", name="acme-context", strip_prefix=STRIP,
                        writable=["example-crm-accounts", "settlements"]).write()
    return report, tmp_path


def test_taxi_ontology_is_pure_taxi_with_context_provenance(taxi, snapshot):
    # Arrange
    report, out = taxi
    src = out / "acme-context-ontology" / "src"
    # Act
    types = (src / "types.taxi").read_text()
    models = (src / "models.taxi").read_text()
    # Assert
    assert "import com.orbitalhq" not in types + models
    assert (out / "acme-context-ontology" / "taxi.conf").read_text().startswith("name: com.acme/acme-context-ontology")
    assert types.count("@context.Node(") == 18  # 19 columns, owner_rep_id shares rep_id's type
    assert types.count("@context.Draft") == report["ontology"]["draft"] > 0
    assert len(re.findall(r"^   model ", models, re.M)) == 3
    for t in snapshot["tables"]:
        assert t["nodeId"] in models


def test_a_curated_join_makes_two_columns_share_a_type(taxi):
    # Arrange
    _, out = taxi
    # Act
    models = (out / "acme-context-ontology" / "src" / "models.taxi").read_text()
    # Assert
    assert "owner_rep_id : CrmSalesRepId?" in models
    assert "rep_id : CrmSalesRepId\n" in models


def test_taxi_bindings_cover_s3_and_dynamodb_with_declared_keys(taxi):
    # Arrange
    report, out = taxi
    src = out / "acme-context-bindings" / "src"
    # Act
    s3, ddb = (src / "s3.taxi").read_text(), (src / "dynamodb.taxi").read_text()
    # Assert
    assert report["bindings"]["s3"] == 1 and report["bindings"]["dynamodb"] == 2
    assert re.search(r'@S3Operation\(bucket = "example-payments-[a-z0-9]+"\)', s3)
    assert "@Csv" in s3 and 'FilenamePattern = "*.csv"' in s3
    assert 'tableName = "example-crm-accounts"' in ddb and "@Id account_id" in ddb
    assert ddb.count("write operation") == 1  # writable only where a key is declared; S3 never


def test_taxi_names_do_not_stutter():
    assert join_names("CrmAccount", "AccountId") == "CrmAccountId"
    assert join_names("Settlement", "SettlementRef") == "SettlementRef"
    assert join_names("Settlement", "Amount") == "SettlementAmount"
    assert join_names("Account", "Account") == "AccountAccount"
    assert [primitive(x) for x in ("bigint", "int", "decimal(10,2)", "date", "timestamp", "S", "N", "map<a,b>")] == [
        "Long", "Int", "Decimal", "Date", "Instant", "String", "Decimal", "String"]


@pytest.mark.skipif(not shutil.which("docker"), reason="needs Docker for the Taxi compiler")
def test_taxihub_dry_run_passes(taxi):
    # Arrange
    _, out = taxi
    tag = os.environ.get("ORBITAL_IMAGE") or "orbitalhq/orbital:latest"
    image = subprocess.run(["docker", "image", "inspect", tag], capture_output=True)
    if image.returncode != 0:
        pytest.skip(f"cannot inspect local Docker image {tag}")
    # Act
    run = subprocess.run([str(ROOT / "tools" / "taxihub_dryrun.sh"), str(out)], capture_output=True, text=True,
                         timeout=300)
    # Assert
    assert run.returncode == 0, run.stdout + run.stderr
    assert "errors=0" in run.stdout and "TAXIHUB DRY RUN: PASS" in run.stdout


def test_owl_follows_contexts_upload_rules_and_round_trips(snap_copy, tmp_path):
    # Arrange
    path = tmp_path / "x.ttl"
    # Act
    report = OwlWriter(snap_copy, "https://example.com/ontology/acme#", STRIP).write(path)
    back = read(path)
    # Assert
    assert report["ok"], report["problems"]
    assert report["figures"]["classes"] == 3
    assert {c["nodeId"] for c in back["classes"]} == {t["nodeId"] for t in snap_copy["tables"]}
    col_ids = {c["nodeId"] for t in snap_copy["tables"] for c in t["columns"]}
    assert col_ids <= {p["nodeId"] for p in back["properties"]}
    assert all(p["domain"] for p in back["properties"])
    joins = [p for p in back["properties"] if p["kind"] == "object"]
    assert len(joins) == 1 and joins[0]["range"].endswith("#CrmSalesRep")


def test_owl_check_catches_what_context_refuses(tmp_path):
    # Arrange
    bad = tmp_path / "bad.ttl"
    bad.write_text("@prefix owl: <http://www.w3.org/2002/07/owl#> .\n@prefix : <https://example.com/x#> .\n"
                   "<https://example.com/x> a owl:Ontology ; owl:imports <https://example.com/other> .\n"
                   ":p a owl:DatatypeProperty .\n")
    # Act
    report = check(bad)
    # Assert
    assert not report["ok"]
    assert {"no class declared", "uses owl:imports", "1 propert(ies) without a domain"} <= set(report["problems"])


def test_owl_terms_and_rules_become_classes_and_shapes(snap_copy, tmp_path):
    # Arrange: add a glossary term and a rule linked to the settlements table
    t = next(t for t in snap_copy["tables"] if t["name"] == "settlements")
    cur = {"state": "approved", "reviewed": True}
    snap_copy["terms"].append({"nodeId": "term-1", "type": "AWS::CONTEXT::GLOSSARY_TERM", "name": "Settlement",
                               "definition": "A payment attempt.", "synonyms": ["payment"], "expression": None,
                               "links": [{"edge": "AWS::CONTEXT::RELATED_TO", "to": t["nodeId"]}], "curation": cur})
    snap_copy["rules"].append({"nodeId": "rule-1", "type": "AWS::CONTEXT::RULE", "name": "Positive amounts",
                               "text": "amount is never negative", "properties": {},
                               "links": [{"edge": "AWS::CONTEXT::APPLIES_TO", "to": t["nodeId"]}], "curation": cur})
    snap_copy["edges"].append({"from": "term-1", "to": t["nodeId"], "type": "AWS::CONTEXT::RELATED_TO",
                               "properties": {}, "seenBy": ["traverse"], "curation": cur})
    path = tmp_path / "x.ttl"
    # Act
    report = OwlWriter(snap_copy, None, STRIP).write(path)
    back = read(path)
    text = path.read_text()
    # Assert
    assert report["ok"]
    assert "term-1" in {c["nodeId"] for c in back["classes"]}
    assert back["shapes"][0]["nodeId"] == "rule-1" and back["shapes"][0]["targets"][0].endswith("#Settlement2")
    assert "skos:altLabel \"payment\"" in text


def test_markdown_dictionary_and_coverage(snapshot, tmp_path):
    # Arrange / Act
    written = markdown.write(snapshot, tmp_path)
    dictionary = Path(written["dictionary"]).read_text()
    coverage = Path(written["coverage"]).read_text()
    # Assert
    for t in snapshot["tables"]:
        assert f"### {t['name']}" in dictionary
        for c in t["columns"]:
            assert f"`{c['name']}`" in dictionary
    assert "1 change rejected" in dictionary
    assert "## What it may have missed" in coverage and "agent units" in coverage
    assert "| Tables" in coverage and "100.0%" in coverage
