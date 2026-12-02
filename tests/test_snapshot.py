from context_export import SNAPSHOT_FORMAT, SNAPSHOT_VERSION
from context_export.snapshot import curation_state, replay_changelog


def table(s, name):
    return next(t for t in s["tables"] if t["name"] == name)


def column(t, name):
    return next(c for c in t["columns"] if c["name"] == name)


def test_snapshot_is_versioned_and_counted(snapshot):
    # Arrange / Act
    counts = snapshot["counts"]
    # Assert
    assert (snapshot["format"], snapshot["version"]) == (SNAPSHOT_FORMAT, SNAPSHOT_VERSION)
    assert counts["nodes"] == 25 and counts["edges"] == 23
    assert counts["tables"] == 3 and counts["columns"] == 19 and counts["joins"] == 1
    assert counts["proposals"] == 3


def test_every_node_edge_and_column_carries_its_id_and_curation(snapshot):
    # Arrange / Act
    things = snapshot["nodes"] + snapshot["edges"] + [c for t in snapshot["tables"] for c in t["columns"]]
    # Assert
    assert all(x["curation"]["state"] for x in things)
    assert all(n["id"] for n in snapshot["nodes"])
    assert all(c["nodeId"] for t in snapshot["tables"] for c in t["columns"])


def test_tables_are_joined_with_what_the_sources_declare(snapshot):
    # Arrange
    settlements = table(snapshot, "settlements")
    accounts = table(snapshot, "example-crm-accounts")
    # Act / Assert
    assert settlements["source"] == "s3" and settlements["format"] == "csv"
    assert settlements["location"].startswith("s3://")
    assert [c["name"] for c in settlements["columns"]][:2] == ["settlement_ref", "invoice_number"]
    assert column(settlements, "amount")["dataType"] == "decimal(10,2)"
    assert accounts["source"] == "dynamodb" and accounts["key"] == ["account_id"]
    assert accounts["columns"][0]["name"] == "account_id" and accounts["columns"][0]["isPrimaryKey"]


def test_curators_decisions_are_visible(snapshot):
    # Arrange
    accounts = table(snapshot, "example-crm-accounts")
    payer = column(table(snapshot, "settlements"), "payer_country")
    # Act
    states = snapshot["coverage"]["curation"]["byState"]
    # Assert: the accepted CRM attributes are approved, the rejected alpha-2 description never reached the graph
    assert column(accounts, "account_name")["curation"]["state"] == "approved"
    assert column(accounts, "account_id")["curation"]["state"] == "generated"
    assert payer["curation"]["rejectedProposals"] and "alpha-3" in payer["description"]
    assert any("alpha-2" in p["properties"].get("description", "") for p in snapshot["proposed"])
    assert states == {"approved": 12, "generated": 13}


def test_join_approved_by_a_curator_is_exported(snapshot):
    # Arrange / Act
    j = snapshot["joins"][0]
    # Assert
    assert (j["fromTable"], j["fromColumn"]) == ("example-crm-accounts", "owner_rep_id")
    assert (j["toTable"], j["toColumn"]) == ("example-crm-sales-reps", "rep_id")
    assert j["curation"]["state"] == "approved"


def test_coverage_is_honest_about_its_denominators(snapshot):
    # Arrange / Act
    c = snapshot["coverage"]
    # Assert
    assert c["complete"] is True
    assert c["tables"]["share"] == 100.0 and c["columns"]["glue"]["share"] == 100.0
    assert c["nodes"]["crawlShareOfChangelog"] == 100.0
    assert "no full column list" in c["columns"]["other"]["note"]
    assert any("Never visible" in m for m in c["mayHaveMissed"])
    assert "AWS::CONTEXT::GLOSSARY_TERM" in c["nodeTypesAllowedButNotFound"]


def test_changelog_replay_applies_put_update_delete_in_order():
    # Arrange
    cur = {"proposals": [{"id": "cp-1", "changeSetId": "cs-2", "status": "APPROVED"}], "changeSets": [
        {"id": "cs-1", "status": "PUBLISHED", "generatedBy": "DATA_SOURCE_INGESTION", "createdAt": "1",
         "operations": [{"put": {"entity": {"nodeId": "a"}, "properties": {"name": {"stringValue": "A"}}}},
                        {"put": {"entity": {"nodeId": "b"}, "properties": {"name": {"stringValue": "B"}}}}]},
        {"id": "cs-2", "status": "PUBLISHED", "generatedBy": "DIRECT_MODIFICATION", "createdAt": "2",
         "operations": [{"update": {"entity": {"nodeId": "a"}, "properties": {"description": {"stringValue": "d"}}}},
                        {"delete": {"entity": {"nodeId": "b"}}}]},
        {"id": "cs-3", "status": "PENDING", "generatedBy": "DIRECT_MODIFICATION", "createdAt": "3",
         "operations": [{"put": {"entity": {"nodeId": "c"}, "properties": {}}}]}]}
    # Act
    g, changes, pending = replay_changelog(cur)
    # Assert
    assert set(g.nodes) == {"a"}
    assert g.nodes["a"]["properties"] == {"name": "A", "description": "d"}
    assert curation_state("node:a", True, changes, {})["state"] == "approved"
    assert [p["entity"]["nodeId"] for p in pending] == ["c"]
    assert curation_state("node:c", False, changes, {})["state"] == "proposed"
