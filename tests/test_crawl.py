import shutil

from context_export.budget import Budget, UNITS
from context_export.crawl import CrawlOptions, Crawler, flat, system_ontologies
from context_export.snapshot import build
from context_export.transport import CachedTransport, ReplayTransport

from .conftest import API_CALLS, CONTEXT, MCP_CALLS, crawl_fixture


def test_crawl_reaches_every_node_and_edge_of_the_recorded_graph(api_result):
    # Arrange
    result, _ = api_result
    # Act
    g = result["graph"]
    types = sorted({n["properties"].get("nodeType") for n in g.nodes.values()})
    # Assert
    assert len(g.nodes) == 25
    assert len(g.edges) == 23
    assert types == ["AWS::CONTEXT::COLUMN", "AWS::CONTEXT::JOB", "AWS::CONTEXT::LINEAGE_DATASET",
                     "AWS::CONTEXT::SCHEMA", "AWS::CONTEXT::TABLE"]
    assert result["stopped"] is None and result["frontier"] == [] and result["errors"] == []


def test_crawl_searches_every_node_type_the_ontology_allows(api_result):
    # Arrange
    result, _ = api_result
    allowed = set(system_ontologies()["data"]["nodeTypes"])
    # Act
    searched = {s["nodeType"] for s in result["searches"] if s["nodeType"]}
    # Assert
    assert allowed <= searched
    assert any(s["reason"].startswith("glue table") for s in result["searches"])


def test_crawl_reads_curation_record_and_sources(api_result):
    # Arrange
    result, _ = api_result
    # Act
    cur, src = result["curation"], result["sources"]
    # Assert
    assert sorted(p["status"] for p in cur["proposals"]) == ["APPROVED", "APPROVED", "REJECTED"]
    assert cur["changeSetsWithOperations"] == len(cur["changeSets"]) > 0
    assert list(src["glue"]) == ["example_payments"]
    assert sorted(d["TableName"] for d in src["dynamodb"].values()) == [
        "example-crm-accounts", "example-crm-sales-reps"]


def test_replayed_crawl_costs_nothing(api_result):
    # Arrange
    _, budget = api_result
    # Act
    report = budget.report()
    # Assert
    assert report["estimatedAgentUnits"] == 0
    assert report["cachedCalls"]["SearchAgentContext"] > 40


def test_live_cost_is_estimated_per_call():
    # Arrange: replay without a cache, so every call counts as live
    budget = Budget(None)
    # Act
    Crawler(ReplayTransport(API_CALLS), budget, CrawlOptions(agent_context=CONTEXT), log=lambda m: None).run()
    expected = sum(UNITS.get(op, 0) * n for op, n in budget.calls.items())
    # Assert
    assert abs(budget.spent - expected) < 1e-9
    assert 10 < budget.spent < 25  # about 17 units for this 25-node graph


def test_budget_stops_the_crawl_and_says_so():
    # Arrange
    budget = Budget(3.0)
    # Act
    result = Crawler(ReplayTransport(API_CALLS), budget, CrawlOptions(agent_context=CONTEXT), log=lambda m: None).run()
    snap = build(result, region="eu-west-1", transport="replay", budget_report=budget.report())
    # Assert
    assert result["stopped"].startswith("budget")
    assert budget.spent <= 3.0
    assert budget.refused >= 1
    assert snap["coverage"]["complete"] is False
    assert any("stopped early" in m for m in snap["coverage"]["mayHaveMissed"])


def test_an_interrupted_crawl_resumes_from_its_cache(tmp_path):
    # Arrange: the first run stops on its budget; the second reuses the cache
    cache = tmp_path / "cache.jsonl"
    first = Budget(3.0)
    Crawler(CachedTransport(ReplayTransport(API_CALLS), cache), first, CrawlOptions(agent_context=CONTEXT),
            log=lambda m: None).run()
    second = Budget(50.0)
    # Act
    result = Crawler(CachedTransport(ReplayTransport(API_CALLS), cache), second, CrawlOptions(agent_context=CONTEXT),
                     log=lambda m: None).run()
    # Assert
    assert result["stopped"] is None and len(result["graph"].nodes) == 25
    assert sum(second.cached.values()) > 0
    assert first.spent + second.spent < 17.5  # the second run paid only for what the first had not done


def test_max_nodes_bounds_the_walk():
    # Arrange
    budget = Budget(None)
    # Act
    result = Crawler(ReplayTransport(API_CALLS), budget, CrawlOptions(agent_context=CONTEXT, max_nodes=5,
                                                                      seed_types="none", include_sources=False),
                     log=lambda m: None).run()
    # Assert
    assert result["stopped"].startswith("--max-nodes")


def test_mcp_and_api_recordings_give_the_same_graph(api_result, tmp_path):
    # Arrange
    api, _ = api_result
    # Act
    mcp, _ = crawl_fixture(MCP_CALLS, seed_types="AWS::CONTEXT::TABLE")
    # Assert
    assert set(mcp["graph"].nodes) == set(api["graph"].nodes)
    assert set(mcp["graph"].edges) == set(api["graph"].edges)
    assert mcp["mcpTools"]["pages"] == 1
    assert mcp["errors"] == [] and mcp["stopped"] is None


def test_flat_unwraps_typed_values():
    assert flat({"a": {"stringValue": "x"}, "b": {"boolValue": False}, "c": 3}) == {"a": "x", "b": False, "c": 3}


def test_fixture_copy_is_not_mutated(tmp_path):
    # Arrange: a crawl must never write to a recording it replays
    copy = tmp_path / "calls.jsonl"
    shutil.copy(API_CALLS, copy)
    before = copy.read_bytes()
    # Act
    crawl_fixture(copy)
    # Assert
    assert copy.read_bytes() == before
