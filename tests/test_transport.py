import json

import pytest

from context_export.transport import (CachedTransport, FixtureMiss, McpTransport, ReplayTransport, Transport,
                                      TransportError, call_key, plain)

from .conftest import API_CALLS, MCP_CALLS


class Fake(Transport):
    name = "fake"

    def __init__(self, answers=None, error=None):
        self.calls = []
        self.answers = answers or {}
        self.error = error

    def call(self, op, params):
        self.calls.append((op, params))
        if self.error:
            raise self.error
        return self.answers.get(op, {"items": [], "op": op})


def test_replay_answers_recorded_calls_and_misses_others():
    # Arrange
    replay = ReplayTransport(API_CALLS)
    # Act
    contexts = replay.call("ListAgentContexts", {"maxResults": 100})
    # Assert
    assert [c["name"] for c in contexts["items"]] == ["example"]
    with pytest.raises(FixtureMiss):
        replay.call("ListAgentContexts", {"maxResults": 7})


def test_cache_sends_new_calls_inward_once_then_answers_itself(tmp_path):
    # Arrange
    inner = Fake()
    cache = CachedTransport(inner, tmp_path / "c.jsonl")
    # Act
    first = cache.call("SearchAgentContext", {"query": "x"})
    second = cache.call("SearchAgentContext", {"query": "x"})
    reopened = CachedTransport(None, tmp_path / "c.jsonl").call("SearchAgentContext", {"query": "x"})
    # Assert
    assert first == second == reopened
    assert len(inner.calls) == 1
    assert (cache.hits, cache.misses) == (1, 1)


def test_cache_keeps_validation_errors_but_not_throttling(tmp_path):
    # Arrange
    path = tmp_path / "c.jsonl"
    bad = CachedTransport(Fake(error=TransportError("nope", "ValidationException")), path)
    slow = CachedTransport(Fake(error=TransportError("slow down", "ThrottlingException")), path)
    # Act
    for t, params in ((bad, {"a": 1}), (slow, {"b": 2})):
        with pytest.raises(TransportError):
            t.call("GetOntology", params)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    # Assert
    assert [r["params"] for r in rows] == [{"a": 1}]
    with pytest.raises(TransportError) as err:
        CachedTransport(None, path).call("GetOntology", {"a": 1})
    assert err.value.code == "ValidationException"


def test_refresh_moves_the_old_cache_aside(tmp_path):
    # Arrange
    path = tmp_path / "c.jsonl"
    CachedTransport(Fake(), path).call("ListAgentContexts", {})
    inner = Fake()
    # Act
    CachedTransport(inner, path, refresh=True).call("ListAgentContexts", {})
    # Assert
    assert len(inner.calls) == 1
    assert len(list(tmp_path.glob("c.*.old.jsonl"))) == 1


def test_transports_refuse_anything_but_reads():
    # Arrange: an MCP transport object without starting the proxy
    mcp = McpTransport.__new__(McpTransport)
    # Act / Assert
    for op in ("CreateChangeSet", "AcceptCurationProposal", "AgenticRetrieve", "ExecuteSql", "DeleteAgentContext"):
        with pytest.raises(TransportError):
            mcp.call(op, {})


def test_mcp_recording_lists_only_read_tools_in_one_page():
    # Arrange
    replay = ReplayTransport(MCP_CALLS)
    # Act
    tools = replay.list_tools()
    names = {t["name"] for t in tools["tools"]}
    # Assert
    assert tools["pages"] == 1
    assert {"context___SearchAgentContext", "context___TraverseAgentContext",
            "context___ListChangeSetOperations"} <= names
    assert not names & {"context___CreateChangeSet", "context___AcceptCurationProposal", "context___PutTrace"}


def test_plain_and_call_key_are_stable():
    import datetime as dt
    # Arrange
    raw = {"ResponseMetadata": {"x": 1}, "at": dt.datetime(2026, 12, 1, 21, 0), "b": [1], "a": {"z": 1}}
    # Act / Assert
    assert plain(raw) == {"at": "2026-12-01T21:00:00", "b": [1], "a": {"z": 1}}
    assert call_key("Op", {"b": 1, "a": 2}) == call_key("Op", {"a": 2, "b": 1})
