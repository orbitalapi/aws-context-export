"""How much of the graph the crawl reached, and what it may have missed.

There is no full export to compare against, so every figure here is against a denominator the exporter can see:

- tables: Glue tables in the databases Context knows (Glue ``GetTables``), plus every table node found;
- columns: Glue's columns for Glue tables; for DynamoDB only the key attributes are declared, so Context's own column
  nodes are the only list (said so, not counted as complete);
- nodes and edges: the crawl against the replayed change log (everything Context's change sets put in the graph);
- terms and rules: one filtered search per node type; a search that came back full (25 hits) may have hidden more.
"""
from __future__ import annotations

from .crawl import system_ontologies


def pct(a: int, b: int) -> float | None:
    return round(100.0 * a / b, 1) if b else None


def coverage(s: dict) -> dict:
    crawl = s["crawl"]
    tables = s["tables"]
    glue_tables = [t for t in tables if t["inGlue"]]
    missing_tables = crawl["glueTablesWithoutContextNode"]
    tables_denominator = len(tables) + len(missing_tables)

    glue_cols = sum(len(t["columns"]) for t in glue_tables)
    glue_cols_in_context = sum(1 for t in glue_tables for c in t["columns"] if c["inContext"])
    other_cols = sum(len(t["columns"]) for t in tables if not t["inGlue"])
    other_cols_in_context = sum(1 for t in tables if not t["inGlue"] for c in t["columns"] if c["inContext"])

    seen_by = {"search": 0, "traverse": 0, "changelog": 0, "changelogOnly": 0, "crawlOnly": 0}
    for n in s["nodes"]:
        sb = set(n["seenBy"])
        for k in ("search", "traverse", "changelog"):
            seen_by[k] += k in sb
        seen_by["changelogOnly"] += sb == {"changelog"}
        seen_by["crawlOnly"] += "changelog" not in sb
    crawled = sum(1 for n in s["nodes"] if set(n["seenBy"]) & {"search", "traverse"})

    by_type: dict[str, int] = {}
    for n in s["nodes"]:
        by_type[n["type"]] = by_type.get(n["type"], 0) + 1
    searched = {x["nodeType"]: x for x in crawl["searches"] if x.get("nodeType")}
    capped = [x for x in crawl["searches"] if x["atCap"]]
    capped_types = sorted({x["nodeType"] for x in capped if x.get("nodeType")})
    allowed = set(crawl.get("seedNodeTypes") or [])
    never_found = sorted(t for t in allowed if t not in by_type)

    state_counts: dict[str, int] = {}
    for n in s["nodes"]:
        st = n["curation"]["state"]
        state_counts[st] = state_counts.get(st, 0) + 1

    term_types = sorted({t["type"] for t in s["terms"]})
    rule_types = sorted({r["type"] for r in s["rules"]})
    system = system_ontologies()
    term_like = [t for t in system["data"]["nodeTypes"] if t.split("::")[-1] in (
        "GLOSSARY_TERM", "CONCEPT", "METRIC", "SEMANTIC_METRIC")]
    rule_like = [t for t in system["business-process"]["nodeTypes"] if t.split("::")[-1] in (
        "RULE", "VALID_SQL", "RETRIEVAL_INSTRUCTION", "QUESTION")]

    may_miss = []
    if crawl.get("stopped"):
        may_miss.append(f"The crawl stopped early ({crawl['stopped']}); {len(crawl['frontier'])} nodes were queued "
                        "but not walked. Run again with the same cache and a higher --max-units to finish.")
    if missing_tables:
        may_miss.append(f"{len(missing_tables)} Glue table(s) in databases Context knows have no Context node: "
                        + ", ".join(f"{m['database']}.{m['name']}" for m in missing_tables[:10]))
    if capped_types:
        may_miss.append("Searches for these node types came back full (25 hits), so more may exist that only "
                        "traversal could reach: " + ", ".join(t.split("::")[-1] for t in capped_types))
    if seen_by["changelogOnly"]:
        may_miss.append(f"{seen_by['changelogOnly']} node(s) are in the change log but search and traversal never "
                        "returned them (deleted since, access-restricted, or not linked to anything we reached).")
    if any(not t["inGlue"] and t["source"] == "dynamodb" for t in tables):
        may_miss.append("DynamoDB declares only key attributes, so the DynamoDB column lists are Context's own: "
                        "attributes Context never saw are not here.")
    if crawl["errors"]:
        may_miss.append(f"{len(crawl['errors'])} read(s) failed; see crawl.errors in the JSON.")
    may_miss.append("Never visible through Context's read tools: document graphs inside knowledge bases (only their "
                    "nodes, not the documents), entities restricted by document ACLs to other people, agent traces, "
                    "change sets older than the list API returns, ontology inductions not yet published, and how "
                    "Context's agentic retrieval actually plans a query.")

    return {
        "tables": {"reached": len(tables), "knownFromGlue": len(glue_tables) + len(missing_tables),
                   "missingFromContext": missing_tables, "share": pct(len(tables), tables_denominator)},
        "columns": {
            "glue": {"inContext": glue_cols_in_context, "declaredByGlue": glue_cols,
                     "share": pct(glue_cols_in_context, glue_cols)},
            "other": {"inContext": other_cols_in_context, "listed": other_cols,
                      "note": "DynamoDB and other key-value tables declare only keys; no full column list exists"},
        },
        "nodes": {"total": len(s["nodes"]), "reachedByCrawl": crawled, "seenBy": seen_by, "byType": by_type,
                  "inChangelog": seen_by["changelog"],
                  "crawlShareOfChangelog": pct(seen_by["changelog"] - seen_by["changelogOnly"], seen_by["changelog"])},
        "edges": {"total": len(s["edges"]),
                  "changelogOnly": sum(1 for e in s["edges"] if set(e["seenBy"]) == {"changelog"})},
        "terms": {"found": len(s["terms"]), "types": term_types,
                  "searchedTypes": [t for t in term_like if t in searched]},
        "rules": {"found": len(s["rules"]), "types": rule_types,
                  "searchedTypes": [t for t in rule_like if t in searched]},
        "curation": {"byState": state_counts,
                     "reviewed": sum(1 for n in s["nodes"] if n["curation"]["reviewed"]),
                     "proposals": len(s["curation"]["proposals"]), "pendingChanges": len(s["proposed"])},
        "searches": {"total": len(crawl["searches"]), "atCap": len(capped), "cappedNodeTypes": capped_types},
        "nodeTypesAllowedButNotFound": never_found,
        "complete": not crawl.get("stopped") and not crawl["frontier"],
        "mayHaveMissed": may_miss,
    }
