"""context-export: read an AWS Context graph and write it in portable forms.

    context-export --agent-context my-context --format json,taxi,owl,md --out out/
    context-export --from-snapshot out/snapshot.json --format taxi        # re-generate, no AWS calls
    context-export --replay tests/fixtures/api/context-calls.jsonl --format md # offline, from a recording
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

from . import __version__
from .budget import Budget
from .crawl import CrawlOptions, Crawler, SourcesRouter
from .redact import redact, redact_text
from .snapshot import build, refresh_vocabulary
from .transport import ApiTransport, CachedTransport, McpTransport, read_jsonl

FORMATS = ("json", "taxi", "owl", "md")


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="context-export", description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"aws-context-export {__version__}")
    src = p.add_argument_group("where the graph comes from")
    src.add_argument("--profile", default=os.environ.get("AWS_PROFILE"), help="AWS profile (default: $AWS_PROFILE)")
    src.add_argument("--region", default=os.environ.get("AWS_REGION") or "eu-west-1")
    src.add_argument("--agent-context", help="agent context id, name or ARN (default: the only one in the region)")
    src.add_argument("--transport", choices=("api", "mcp"), default="api",
                     help="api: the signed Context API through boto3 (default); mcp: Context's MCP server through "
                          "mcp-proxy-for-aws")
    src.add_argument("--replay", type=Path, help="answer every call from this recording; no AWS calls")
    src.add_argument("--from-snapshot", type=Path, help="skip the crawl: write formats from a snapshot JSON")
    crawl = p.add_argument_group("the crawl")
    crawl.add_argument("--max-units", type=float, default=50.0,
                       help="stop before the crawl's estimated agent units pass this (default 50, about $2)")
    crawl.add_argument("--max-nodes", type=int, help="stop walking after this many nodes")
    crawl.add_argument("--seed-types", default="all",
                       help="node types to search for as seeds: all (every type the context's ontologies allow), "
                            "none, or a comma list such as AWS::CONTEXT::TABLE,AWS::CONTEXT::GLOSSARY_TERM")
    crawl.add_argument("--seed-query", action="append", default=[], help="an extra search to seed from (repeatable)")
    crawl.add_argument("--cache", type=Path, help="cache file (default .context-export-cache/<profile>-<region>.jsonl)")
    crawl.add_argument("--refresh", action="store_true", help="ignore the cache and start a new one")
    crawl.add_argument("--no-changelog", action="store_true",
                       help="don't add nodes that only the change log knows (they are still counted in coverage)")
    crawl.add_argument("--no-sources", action="store_true", help="skip Glue GetTables and DynamoDB DescribeTable")
    out = p.add_argument_group("output")
    out.add_argument("--format", default="json,md", help=f"comma list of {', '.join(FORMATS)} (default json,md)")
    out.add_argument("--out", type=Path, help="output folder (default out/<date>-<context name>)")
    out.add_argument("--redact", action="store_true",
                     help="replace account ids, role names and emails in every output (for sharing)")
    out.add_argument("--record-fixtures", type=Path,
                     help="also write a redacted copy of this run's recorded calls here (for tests)")
    out.add_argument("--strip-prefix", action="append", default=[],
                     help="drop this prefix from table names when naming types and classes (repeatable)")
    out.add_argument("--taxi-org", default="com.example", help="Taxi package organisation (default com.example)")
    out.add_argument("--taxi-name", help="Taxi package base name (default: the agent context's name)")
    out.add_argument("--taxi-version", default="0.1.0")
    out.add_argument("--taxi-namespace", help="Taxi namespace (default <org>.<name>)")
    out.add_argument("--connection-name", default="aws", help="Orbital connection name for S3 and DynamoDB")
    out.add_argument("--writable", action="append", default=[],
                     help="emit an upsert for this table in the Taxi bindings (repeatable; needs a declared key)")
    out.add_argument("--owl-namespace", help="namespace for OWL terms (default https://example.com/ontology/<name>#)")
    out.add_argument("--quiet", action="store_true")
    a = p.parse_args(argv)
    a.formats = [f.strip() for f in a.format.split(",") if f.strip()]
    bad = [f for f in a.formats if f not in FORMATS]
    if bad:
        p.error(f"unknown format(s): {', '.join(bad)}")
    return a


def crawl(a: argparse.Namespace, log) -> dict:
    budget = Budget(a.max_units)
    if a.replay:
        transport = CachedTransport(None, a.replay)
        label = "replay"
    else:
        cache = a.cache or Path(".context-export-cache") / f"{a.profile or 'default'}-{a.region}.jsonl"
        inner = McpTransport(a.profile, a.region) if a.transport == "mcp" else ApiTransport(a.profile, a.region)
        session = getattr(inner, "session", None)
        if session is None:
            import boto3
            session = boto3.Session(profile_name=a.profile, region_name=a.region) if a.profile else boto3.Session(
                region_name=a.region)
        transport = CachedTransport(SourcesRouter(inner, session), cache, refresh=a.refresh)
        label = a.transport
        log(f"cache: {cache}")
    opts = CrawlOptions(agent_context=a.agent_context, seed_types=a.seed_types, seed_queries=a.seed_query,
                        max_nodes=a.max_nodes, include_changelog=not a.no_changelog,
                        include_sources=not a.no_sources, region=a.region)
    with transport:
        result = Crawler(transport, budget, opts, log=log).run()
    snap = build(result, region=a.region, transport=label, budget_report=budget.report(),
                 include_changelog=not a.no_changelog)
    if a.record_fixtures and not a.replay:
        a.record_fixtures.mkdir(parents=True, exist_ok=True)
        rows = read_jsonl(transport.path)
        text = "\n".join(json.dumps(r, sort_keys=True) for r in rows)
        (a.record_fixtures / "context-calls.jsonl").write_text(redact_text(text) + "\n")
        log(f"recorded {len(rows)} calls (redacted) to {a.record_fixtures / 'context-calls.jsonl'}")
    return snap


def main(argv: list[str] | None = None) -> int:
    a = parse(sys.argv[1:] if argv is None else argv)
    log = (lambda m: None) if a.quiet else (lambda m: print(m, file=sys.stderr, flush=True))
    if a.from_snapshot:
        snap = json.loads(a.from_snapshot.read_text())
        refresh_vocabulary(snap)
    else:
        snap = crawl(a, log)
    if a.redact:
        snap = redact(snap)
    name = re.sub(r"[^a-z0-9]+", "-", (snap["agentContext"].get("name") or "context").lower()).strip("-")
    out = a.out or Path("out") / f"{dt.date.today().isoformat()}-{name}"
    out.mkdir(parents=True, exist_ok=True)
    written: dict = {}
    if "json" in a.formats:
        (out / "snapshot.json").write_text(json.dumps(snap, indent=1, sort_keys=False, default=str) + "\n")
        written["json"] = str(out / "snapshot.json")
    if "taxi" in a.formats:
        from .writers.taxi import TaxiWriter
        written["taxi"] = TaxiWriter(snap, out / "taxi", org=a.taxi_org, name=a.taxi_name, version=a.taxi_version,
                                     namespace=a.taxi_namespace, strip_prefix=a.strip_prefix,
                                     connection=a.connection_name, writable=a.writable).write()
    if "owl" in a.formats:
        from .writers.owl import OwlWriter
        written["owl"] = OwlWriter(snap, a.owl_namespace, a.strip_prefix).write(out / f"{name}.ttl")
    from .writers import markdown
    md = markdown.write(snap, out, dictionary="md" in a.formats)  # the coverage report is always written
    written["coverage"] = md["coverage"]
    if "md" in a.formats:
        written["md"] = md["dictionary"]
    (out / "export-summary.json").write_text(json.dumps({"written": written, "counts": snap["counts"],
                                                         "coverage": {k: snap["coverage"][k] for k in (
                                                             "tables", "columns", "complete")},
                                                         "costs": snap["costs"]}, indent=1, default=str) + "\n")
    c = snap["coverage"]
    print(f"Exported {snap['agentContext'].get('name')}: {snap['counts']['nodes']} nodes, {snap['counts']['edges']} "
          f"edges, {snap['counts']['tables']} tables, {snap['counts']['columns']} columns, "
          f"{snap['counts']['terms']} terms, {snap['counts']['rules']} rules.")
    print(f"Coverage: tables {c['tables']['share']}%, Glue columns "
          f"{c['columns']['glue']['share'] if c['columns']['glue']['share'] is not None else '-'}%, change-log nodes "
          f"reached {c['nodes']['crawlShareOfChangelog'] if c['nodes']['crawlShareOfChangelog'] is not None else '-'}%;"
          f" crawl {'complete' if c['complete'] else 'INCOMPLETE'}.")
    print(f"Cost: ~{snap['costs']['estimatedAgentUnits']} agent units (~${snap['costs']['estimatedUsd']:.2f}).")
    if "owl" in written:
        o = written["owl"]
        print(f"OWL: {o['figures']['classes']} classes, {o['figures']['properties']} properties, "
              f"{o['figures']['triples']} triples; Context's upload rules: {'pass' if o['ok'] else 'FAIL ' + '; '.join(o['problems'])}.")
    if "taxi" in written and written["taxi"]["warnings"]:
        print("Taxi warnings: " + "; ".join(written["taxi"]["warnings"][:10]))
    print(f"Written to {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
