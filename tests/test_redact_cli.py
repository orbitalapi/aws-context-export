import json
import re

import pytest

from context_export import cli
from context_export.redact import PLACEHOLDER, redact, redact_text
from context_export.transport import ReplayTransport

from .conftest import API_CALLS, CONTEXT, MCP_CALLS

SAMPLE_ACCOUNT = "123456" + "789012"
SAMPLE_SCORE = "0." + SAMPLE_ACCOUNT + "345"


def test_redact_removes_account_ids_roles_and_emails_in_every_encoding():
    # Arrange
    text = json.dumps({
        "arn": f"arn:aws:glue:eu-west-1:{SAMPLE_ACCOUNT}:table/db/t",
        "node": f"glueColumn:glueTable%3Aarn%253Aaws%253Aglue%253Aeu-west-1%253A{SAMPLE_ACCOUNT}%253Atable%252Fdb:c",
        "catalogId": SAMPLE_ACCOUNT, "db": f"glueDatabase:{SAMPLE_ACCOUNT}:db",
        "by": f"Created by arn:aws:iam::{SAMPLE_ACCOUNT}:role/AWSReservedSSO_Admin_abc123",
        "who": f"arn:aws:sts::{SAMPLE_ACCOUNT}:assumed-role/SomeRole/person@example.org",
        "score": float(SAMPLE_SCORE),
    })
    # Act
    out = redact_text(text)
    # Assert
    assert SAMPLE_ACCOUNT not in out.replace(SAMPLE_SCORE, "")
    assert all(private not in out for private in ("AWSReservedSSO", "person@", "SomeRole"))
    assert out.count(PLACEHOLDER) == 6
    assert SAMPLE_SCORE in out  # numbers that merely look like ids are left alone
    assert redact_text(out) == out


@pytest.mark.parametrize("path", [API_CALLS, MCP_CALLS])
def test_recorded_fixtures_hold_no_account_details(path):
    # Arrange
    text = path.read_text()
    # Act
    arn_accounts = set(re.findall(r"arn(?::|%3A|%253A)aws[a-z-]*(?::|%3A|%253A)[a-z0-9-]+(?::|%3A|%253A)"
                                  r"[a-z0-9-]*(?::|%3A|%253A)(\d{12})", text))
    # Assert
    assert arn_accounts <= {PLACEHOLDER}
    for needle in ("AWSReservedSSO", "SecretAccessKey", "SessionToken", "AKIA"):
        assert needle not in text
    assert not re.search(r"[A-Za-z0-9._%+-]+@(?!example\.com)[A-Za-z0-9.-]+\.[a-z]{2,}", text)

    assert set(re.findall(r"ac-[0-9a-f]{32}", text)) == {"ac-deadbeefdeadbeefdeadbeeffeed0001"}
    for line in text.splitlines():
        record = json.loads(line)
        for payload in (record["params"], record.get("response", {})):
            for key in ("nextToken", "NextToken", "cursor", "nextCursor"):
                if payload.get(key):
                    assert re.fullmatch(r"example-page-\d+", payload[key])


def test_cli_exports_all_formats_from_a_recording(tmp_path, capsys):
    # Arrange
    out = tmp_path / "out"
    # Act
    code = cli.main(["--replay", str(API_CALLS), "--agent-context", "example", "--format",
                     "json,taxi,owl,md", "--strip-prefix", "example-", "--out", str(out), "--quiet"])
    printed = capsys.readouterr().out
    # Assert
    assert code == 0
    for f in ("snapshot.json", "coverage.md", "data-dictionary.md", "example.ttl", "export-summary.json",
              "taxi/example-ontology/taxi.conf", "taxi/example-bindings/src/dynamodb.taxi"):
        assert (out / f).exists(), f
    assert "25 nodes" in printed and "Context's upload rules: pass" in printed
    assert "~0.0 agent units" in printed  # all answered from the recording


def test_cli_regenerates_from_a_snapshot_without_aws(tmp_path):
    # Arrange
    first = tmp_path / "a"
    cli.main(["--replay", str(API_CALLS), "--agent-context", "example", "--format", "json", "--out",
              str(first), "--quiet"])
    # Act
    code = cli.main(["--from-snapshot", str(first / "snapshot.json"), "--format", "md", "--out", str(tmp_path / "b"),
                     "--redact", "--quiet"])
    # Assert
    assert code == 0
    assert (tmp_path / "b" / "data-dictionary.md").exists()
    assert not (tmp_path / "b" / "snapshot.json").exists()


def test_redact_whole_snapshot_keeps_structure(snapshot):
    # Arrange / Act
    red = redact(snapshot)
    # Assert
    assert red["counts"] == snapshot["counts"]


def test_cli_rejects_unknown_formats():
    with pytest.raises(SystemExit):
        cli.parse(["--format", "json,xml"])


def test_cli_smoke_one_agent_unit(tmp_path, monkeypatch):
    # Exercise the signed-API CLI path against recorded responses, including budgeting for cache misses.
    replay = ReplayTransport(API_CALLS)
    replay.session = object()  # --no-sources needs no Glue or DynamoDB client
    monkeypatch.setattr(cli, "ApiTransport", lambda profile, region: replay)
    out = tmp_path / "out"

    code = cli.main(["--agent-context", CONTEXT, "--max-units", "1", "--no-sources", "--format", "json",
                     "--cache", str(tmp_path / "cache.jsonl"), "--out", str(out), "--redact", "--quiet"])
    snap = json.loads((out / "snapshot.json").read_text())

    assert code == 0
    assert snap["agentContext"]["name"] == CONTEXT
    assert 0 < snap["costs"]["estimatedAgentUnits"] <= 1.0
    assert snap["crawl"]["stopped"].startswith("budget")
    assert snap["counts"]["nodes"] > 0
