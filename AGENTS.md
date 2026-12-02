# aws-context-export

Python 3.11+ CLI (`context-export`) that reads an AWS Context graph through Context's read calls (boto3 `context`
client, or AWS's MCP proxy) and writes JSON, Taxi, OWL (Turtle) and Markdown.

- Layout: `context_export/` (crawl, snapshot, redact, transport, coverage, budget, cli), `context_export/writers/`
  (taxi, owl, markdown), `tests/` with recorded call fixtures in `tests/fixtures/{api,mcp}/context-calls.jsonl`.
- Tests: `.venv/bin/python -m pytest -q` (offline; replays the fixtures; the TaxiHub dry-run test skips without Docker).
- Dependencies are pinned in `pyproject.toml`; add none without being asked.
- Never put real AWS account ids, resource ids, pagination tokens, role names, emails or hostnames in fixtures or docs:
  use AWS's placeholder account `111122223333` and obviously fake ids.
- Final summary: files changed, test command and counts, assumptions, anything not verified.
