"""Snapshot -> a readable data dictionary, and the coverage report."""
from __future__ import annotations

import re
from pathlib import Path

from ..snapshot import ontology_iri


def cell(text) -> str:
    return str(text if text not in (None, "") else "").replace("|", "\\|").replace("\n", " ")


def anchor(text: str) -> str:
    return re.sub(r"[^a-z0-9 _-]", "", text.lower()).replace(" ", "-")


def state(cur: dict) -> str:
    out = cur.get("state", "unknown")
    extra = []
    if cur.get("pendingProposals"):
        extra.append(f"{len(cur['pendingProposals'])} change waiting for review")
    if cur.get("rejectedProposals"):
        extra.append(f"{len(cur['rejectedProposals'])} change rejected")
    return out + (f" ({', '.join(extra)})" if extra else "")


def short(t: str | None) -> str:
    return (t or "").split("::")[-1]


def coverage_md(s: dict) -> str:
    c = s["coverage"]
    costs = s["costs"]
    ac = s["agentContext"]
    t, col, n = c["tables"], c["columns"], c["nodes"]
    lines = [
        f"# Coverage: {ac.get('name')}", "",
        f"Exported {s['exportedAt']} over the {s['transport']} transport. AWS Context has no export, so this is "
        "what a crawl through its read tools reached, checked against what the sources and Context's own change log "
        "declare.", "",
        "## What the crawl reached", "",
        "| Measure | Reached | Out of | Share |", "| --- | --- | --- | --- |",
        f"| Tables (against Glue's tables in the databases Context knows, plus every table node) | {t['reached']} | "
        f"{t['reached'] + len(t['missingFromContext'])} | {t['share']}% |",
        f"| Glue columns with a Context node | {col['glue']['inContext']} | {col['glue']['declaredByGlue']} | "
        f"{col['glue']['share'] if col['glue']['share'] is not None else '-'}% |",
        f"| Other columns (DynamoDB etc.: Context's own list, no source list to check) | {col['other']['inContext']} "
        f"| {col['other']['listed']} | - |",
        f"| Nodes in Context's change log that search or traversal reached | "
        f"{n['inChangelog'] - n['seenBy']['changelogOnly']} | {n['inChangelog']} | "
        f"{n['crawlShareOfChangelog'] if n['crawlShareOfChangelog'] is not None else '-'}% |",
        f"| Terms (glossary terms, concepts, metrics) | {c['terms']['found']} | unknown | - |",
        f"| Rules (rules, valid SQL, retrieval instructions, questions) | {c['rules']['found']} | unknown | - |",
        "",
        f"- Nodes: {n['total']} ({', '.join(f'{v} {short(k).lower()}' for k, v in sorted(n['byType'].items()))}); "
        f"edges: {c['edges']['total']}.",
        f"- Seen by search {n['seenBy']['search']}, by traversal {n['seenBy']['traverse']}, in the change log "
        f"{n['seenBy']['changelog']}; only in the change log {n['seenBy']['changelogOnly']}, only by the crawl "
        f"{n['seenBy']['crawlOnly']}.",
        "- Curation: " + ", ".join(f"{v} {k}" for k, v in sorted(c["curation"]["byState"].items())) +
        f"; {c['curation']['reviewed']} reviewed by a person; {c['curation']['proposals']} proposals; "
        f"{c['curation']['pendingChanges']} changes waiting or refused (not in the graph).",
        f"- Searches: {c['searches']['total']}, {c['searches']['atCap']} came back full.",
        f"- Crawl {'complete: nothing left in the queue' if c['complete'] else 'stopped early'}.", "",
        "## What it may have missed", "",
    ]
    lines += [f"- {m}" for m in c["mayHaveMissed"]]
    if c["nodeTypesAllowedButNotFound"]:
        lines += ["", "Node types the context's ontologies allow but the crawl found none of (searched for each): "
                  + ", ".join(short(x) for x in c["nodeTypesAllowedButNotFound"]) + "."]
    lines += ["", "## Cost of this crawl", "",
              f"- Estimated agent units: **{costs['estimatedAgentUnits']}** (about ${costs['estimatedUsd']:.2f} at "
              "$0.04 a unit). " + (f"Budget: {costs['maxUnits']} units." if costs.get("maxUnits") is not None else
                                  "No budget set."),
              "- Live calls: " + (", ".join(f"{k} {v}" for k, v in costs["liveCalls"].items()) or "none") + ".",
              "- Answered from the cache (free): " + (", ".join(f"{k} {v}" for k, v in costs["cachedCalls"].items())
                                                       or "none") + ".",
              f"- Basis: {costs['basis']}", ""]
    if s["crawl"]["errors"]:
        lines += ["## Reads that failed", ""] + [f"- {e['what']}: {e.get('code')}" for e in s["crawl"]["errors"][:30]]
    return "\n".join(lines) + "\n"


def dictionary_md(s: dict) -> str:
    ac = s["agentContext"]
    c = s["coverage"]
    lines = [f"# Data dictionary: {ac.get('name')}", "",
             f"Exported from AWS Context on {s['exportedAt'][:10]}. {ac.get('description') or ''}".strip(), "",
             f"{len(s['tables'])} tables, {s['counts']['columns']} columns, {len(s['joins'])} joins, "
             f"{len(s['terms'])} business terms, {len(s['rules'])} rules. Crawl "
             f"{'complete' if c['complete'] else 'incomplete'}; see coverage.md for what it may have missed.", "",
             "Curation: **approved** = a curator accepted it; **edited** = changed directly, no review; "
             "**generated** = built by Context, never reviewed; **not-in-context** = in the source, not in Context.",
             ""]
    by_source: dict[str, list] = {}
    for t in s["tables"]:
        by_source.setdefault(t["source"], []).append(t)
    names = {t["nodeId"]: t["name"] for t in s["tables"]}
    col_names = {cc["nodeId"]: f"{t['name']}.{cc['name']}" for t in s["tables"] for cc in t["columns"] if cc["nodeId"]}
    lines.append("## Contents\n")
    for src, ts in sorted(by_source.items()):
        lines.append(f"- {src}: " + ", ".join(f"[{t['name']}](#{anchor(t['name'])})"
                                              for t in ts))
    lines.append("")
    for src, ts in sorted(by_source.items()):
        lines += [f"## Source: {src}", ""]
        for t in ts:
            lines += [f"### {t['name']}", ""]
            if t.get("description"):
                lines += [t["description"], ""]
            facts = [f"Context node `{t['nodeId']}`", f"curation: {t['curation']['state']}"]
            if t.get("database"):
                facts.append(f"database `{t['database']}`")
            if t.get("location"):
                facts.append(f"data at `{t['location']}`" + (f" ({t['format']})" if t.get("format") else ""))
            if t["key"]:
                facts.append("key " + ", ".join(f"`{k}`" for k in t["key"]))
            lines += ["- " + "; ".join(facts) + ".", ""]
            lines += ["| Column | Type | Key | Description | Curation |", "| --- | --- | --- | --- | --- |"]
            for col in t["columns"]:
                key = "PK" if col["isPrimaryKey"] else ("partition" if col["isPartitionKey"] else "")
                lines.append(f"| `{cell(col['name'])}` | {cell(col.get('dataType'))} | {key} | "
                             f"{cell(col.get('description'))} | {cell(state(col['curation']))} |")
            lines.append("")
            js = [j for j in s["joins"] if j["fromTable"] == t["name"] or j["toTable"] == t["name"]]
            for j in js:
                lines.append(f"- Join: `{col_names.get(j['from'], names.get(j['from'], j['from']))}` -> "
                             f"`{col_names.get(j['to'], names.get(j['to'], j['to']))}` ({short(j['type'])}, "
                             f"{j['curation']['state']}).")
            rs = [r for r in s["rules"] if any(t["nodeId"] in (link.get("to"), link.get("from")) for link in r["links"])]
            for r in rs:
                lines.append(f"- Rule ({short(r['type']).lower()}): {r['text']}")
            if js or rs:
                lines.append("")
    grounded = [e for e in s["edges"] if e["type"] == "MAPPED_TO"]
    if grounded:
        lines += ["## Grounding links", "", "| Table or column | Vocabulary term | Curation |", "| --- | --- | --- |"]
        for edge in grounded:
            source = col_names.get(edge["from"]) or names.get(edge["from"]) or edge["from"]
            target = ontology_iri(edge["to"]) or edge["to"]
            lines.append(f"| `{cell(source)}` | `{cell(target)}` | {cell(state(edge['curation']))} |")
        lines.append("")
    if s["terms"]:
        lines += ["## Business terms", "", "| Term | Kind | Definition | Linked to | Curation |",
                  "| --- | --- | --- | --- | --- |"]
        for term in s["terms"]:
            linked = [col_names.get(link.get("to") or link.get("from")) or names.get(link.get("to") or link.get("from"))
                      for link in term["links"] if link["edge"] != "MAPPED_TO"]
            lines.append(f"| {cell(term['name'])} | {short(term['type']).lower()} | {cell(term.get('definition'))} | "
                         f"{cell(', '.join(x for x in linked if x))} | {term['curation']['state']} |")
        lines.append("")
    if s["rules"]:
        lines += ["## Rules", ""]
        for r in s["rules"]:
            lines.append(f"- **{cell(r['name'])}** ({short(r['type']).lower()}, {r['curation']['state']}): "
                         f"{cell(r['text'])}")
        lines.append("")
    if s["proposed"]:
        lines += ["## Changes waiting for review or refused (not in the graph)", "",
                  "| Change set | Proposal | Entity | What |", "| --- | --- | --- | --- |"]
        for p in s["proposed"]:
            ent = p["entity"].get("nodeId") or f"{p['entity'].get('edgeId', {}).get('from')} -> " \
                                                f"{p['entity'].get('edgeId', {}).get('to')}"
            what = ", ".join(f"{k}={v}" for k, v in p["properties"].items() if k in ("description", "edgeType",
                                                                                     "name", "dataType"))
            lines.append(f"| {p['changeSetId']} | {p.get('proposalStatus') or p['changeSetStatus']} | `{cell(ent)}` | "
                         f"{cell(what)} |")
        lines.append("")
    if s["curation"]["proposals"]:
        lines += ["## Curation proposals", "", "| Proposal | Status | By | Title |", "| --- | --- | --- | --- |"]
        for p in s["curation"]["proposals"]:
            lines.append(f"| {p['id']} | {p['status']} | {cell(p.get('generatedBy'))} | {cell(p.get('title'))} |")
        lines.append("")
    other = [n for n in s["nodes"] if n["type"] not in ("AWS::CONTEXT::TABLE", "AWS::CONTEXT::COLUMN")
             and n["id"] not in {x["nodeId"] for x in s["terms"] + s["rules"]}]
    if other:
        lines += ["## Other nodes", "", "| Type | Name | Description |", "| --- | --- | --- |"]
        for n in other:
            lines.append(f"| {short(n['type']).lower()} | {cell(n['name'])} | {cell(n.get('description'))} |")
        lines.append("")
    return "\n".join(lines) + "\n"


def write(s: dict, out: Path, dictionary: bool = True) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    written = {"coverage": str(out / "coverage.md")}
    (out / "coverage.md").write_text(coverage_md(s))
    if dictionary:
        (out / "data-dictionary.md").write_text(dictionary_md(s))
        written["dictionary"] = str(out / "data-dictionary.md")
    return written
