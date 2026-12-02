"""Shared fixtures for offline replay of anonymized Context calls."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_export.budget import Budget
from context_export.crawl import CrawlOptions, Crawler
from context_export.snapshot import build
from context_export.transport import CachedTransport

FIXTURES = Path(__file__).parent / "fixtures"
API_CALLS = FIXTURES / "api" / "context-calls.jsonl"
MCP_CALLS = FIXTURES / "mcp" / "context-calls.jsonl"
CONTEXT = "example"


def crawl_fixture(path: Path, **opts) -> tuple[dict, Budget]:
    budget = Budget(opts.pop("max_units", None))
    transport = CachedTransport(None, path)
    result = Crawler(transport, budget, CrawlOptions(agent_context=CONTEXT, **opts), log=lambda m: None).run()
    return result, budget


@pytest.fixture(scope="session")
def api_result():
    return crawl_fixture(API_CALLS)


@pytest.fixture(scope="session")
def snapshot(api_result):
    result, budget = api_result
    return build(result, region="eu-west-1", transport="replay", budget_report=budget.report())


@pytest.fixture()
def snap_copy(snapshot):
    return json.loads(json.dumps(snapshot))
