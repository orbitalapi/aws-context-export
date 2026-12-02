"""Turn a crawl into the versioned snapshot every writer reads.

The snapshot is plain JSON:

- ``nodes`` and ``edges``: everything the crawl reached, each with Context's id, type, properties, how it was seen
  (search, traverse, changelog) and its curation state;
- ``tables`` (with ``columns``), ``joins``, ``terms``, ``rules`` and ``sources``: the same graph arranged for people
  and generators, joined with what Glue and DynamoDB declare;
- ``curation``: proposals and change sets; ``proposed``: changes waiting for review or rejected, not in the graph;
- ``coverage`` and ``costs``.

Curation states, per node and edge:

- ``approved``: a curator accepted a proposal that touched it;
- ``edited``: changed directly (a person or an agent) and applied with no review;
- ``generated``: built by Context from a source or by inference, never reviewed;
- ``unknown``: no change set mentions it (the record may have expired);
- ``proposed`` / ``rejected``: only in a pending or rejected proposal, so not in the graph.

Context's own ``curationStatus`` property (CURATED, DEPRECATED) is kept as ``nodeCurationStatus`` when present.
"""
from __future__ import annotations

import datetime as dt
import urllib.parse
from typing import Any

from . import SNAPSHOT_FORMAT, SNAPSHOT_VERSION, __version__
from .coverage import coverage
from .crawl import Graph, edge_key, flat

TABLE = "AWS::CONTEXT::TABLE"
COLUMN = "AWS::CONTEXT::COLUMN"
SCHEMA = "AWS::CONTEXT::SCHEMA"
ONTOLOGY_CLASS = "AWS::CONTEXT::ONTOLOGY_CLASS"
SUBCLASS_EDGES = {"rdfs:subClassOf", "http://www.w3.org/2000/01/rdf-schema#subClassOf"}
TERM_TYPES = {ONTOLOGY_CLASS, "AWS::CONTEXT::GLOSSARY", "AWS::CONTEXT::GLOSSARY_TERM", "AWS::CONTEXT::CONCEPT",
              "AWS::CONTEXT::METRIC", "AWS::CONTEXT::SEMANTIC_METRIC", "AWS::CONTEXT::DIMENSION",
              "AWS::CONTEXT::SEMANTIC_VIEW", "AWS::CONTEXT::TAG", "AWS::CONTEXT::TAG_VALUE"}
RULE_TYPES = {"AWS::CONTEXT::RULE", "AWS::CONTEXT::VALID_SQL", "AWS::CONTEXT::RETRIEVAL_INSTRUCTION",
              "AWS::CONTEXT::QUESTION", "AWS::CONTEXT::SKILL", "AWS::CONTEXT::PROCEDURE", "AWS::CONTEXT::VIOLATION"}
JOIN_EDGES = {"AWS::CONTEXT::DECLARED_JOINS_TO", "AWS::CONTEXT::JOINS_TO"}
REVIEWED = {"approved", "edited"}


def node_type(n: dict) -> str:
    return n["properties"].get("nodeType") or "UNKNOWN"


def node_name(n: dict) -> str:
    p = n["properties"]
    return (p.get("name") or p.get("classLabel") or p.get("columnName") or p.get("tableName")
            or n["id"].rsplit(":", 1)[-1])


def ontology_iri(node_id: str) -> str | None:
    if node_id.startswith("iri:"):
        return urllib.parse.unquote(node_id[4:])
    if node_id.startswith("ontology-schema:"):
        return node_id.removeprefix("ontology-schema:")
    return None


def ontology_endpoint(node_id: str, schema_nodes: set[str]) -> str:
    """Resolve the change log's encoded IRI to its observed traversal node."""
    iri = ontology_iri(node_id)
    if iri:
        candidate = "ontology-schema:" + iri
        if candidate in schema_nodes:
            return candidate
    return node_id


def entity_key(entity: dict) -> str | None:
    if entity.get("nodeId"):
        return "node:" + entity["nodeId"]
    e = entity.get("edgeId") or {}
    if e.get("from") and e.get("to"):
        return f"edge:{e['from']}|{e['to']}"
    return None


# ------------------------------------------------------------------------------------------ change log --
def replay_changelog(curation: dict) -> tuple[Graph, dict[str, list], list[dict]]:
    """Apply the published change sets in order; return the graph they describe, the changes per entity, and the
    operations still waiting (or refused) in unpublished change sets."""
    proposals = {p["changeSetId"]: p for p in curation.get("proposals", [])}
    g = Graph()
    deleted: set[str] = set()
    changes: dict[str, list] = {}
    pending: list[dict] = []
    for cs in sorted(curation.get("changeSets", []), key=lambda c: (str(c.get("createdAt")), c["id"])):
        prop = proposals.get(cs["id"])
        rec = {"changeSetId": cs["id"], "generatedBy": cs.get("generatedBy"), "changeSetStatus": cs.get("status"),
               "proposalId": prop.get("id") if prop else None, "proposalStatus": prop.get("status") if prop else None,
               "at": str(cs.get("updatedAt") or cs.get("createdAt"))}
        for op in cs.get("operations") or []:
            kind, body = next(iter(op.items()))
            ent = body.get("entity") or {}
            key = entity_key(ent)
            if not key:
                continue
            changes.setdefault(key, []).append({**rec, "operation": kind})
            if cs.get("status") != "PUBLISHED":
                pending.append({**rec, "operation": kind, "entity": ent,
                                "properties": flat(body.get("properties"))})
                continue
            props = flat(body.get("properties"))
            if ent.get("nodeId"):
                nid = ent["nodeId"]
                if kind == "delete":
                    g.nodes.pop(nid, None)
                    deleted.add(key)
                    continue
                if kind == "put" and nid in g.nodes:
                    g.nodes[nid]["properties"] = {}
                g.add_node(nid, props, "changelog")
                deleted.discard(key)
            else:
                e = ent["edgeId"]
                if kind == "delete":
                    for k in [k for k, v in g.edges.items() if v["from"] == e["from"] and v["to"] == e["to"]]:
                        g.edges.pop(k)
                    continue
                g.add_edge(e["from"], e["to"], props, "changelog")
    return g, changes, pending


def curation_state(key: str, in_graph: bool, changes: dict[str, list], props: dict) -> dict:
    ch = changes.get(key, [])
    statuses = {c.get("proposalStatus") for c in ch}
    if in_graph:
        if "APPROVED" in statuses:
            state = "approved"
        elif any(c["generatedBy"] == "DIRECT_MODIFICATION" and c["changeSetStatus"] == "PUBLISHED" for c in ch):
            state = "edited"
        elif ch:
            state = "generated"
        else:
            state = "unknown"
    else:
        state = "rejected" if statuses == {"REJECTED"} else "proposed"
    out: dict[str, Any] = {"state": state, "reviewed": state in REVIEWED or props.get("curationStatus") == "CURATED"}
    if props.get("curationStatus"):
        out["nodeCurationStatus"] = props["curationStatus"]
    if "PENDING_REVIEW" in statuses:
        out["pendingProposals"] = sorted({c["proposalId"] for c in ch if c.get("proposalStatus") == "PENDING_REVIEW"})
    if "REJECTED" in statuses:
        out["rejectedProposals"] = sorted({c["proposalId"] for c in ch if c.get("proposalStatus") == "REJECTED"})
    out["changes"] = [{k: c.get(k) for k in ("changeSetId", "generatedBy", "changeSetStatus", "proposalId",
                                              "proposalStatus", "operation", "at")} for c in ch]
    return out


# --------------------------------------------------------------------------------------------- sources --
def glue_format(t: dict) -> str | None:
    params = {**(t.get("Parameters") or {}), **((t.get("StorageDescriptor") or {}).get("Parameters") or {})}
    if params.get("classification"):
        return params["classification"].lower()
    sd = t.get("StorageDescriptor") or {}
    blob = " ".join([sd.get("InputFormat") or "", (sd.get("SerdeInfo") or {}).get("SerializationLibrary") or ""]).lower()
    for word, fmt in (("parquet", "parquet"), ("orc", "orc"), ("json", "json"), ("avro", "avro"),
                      ("opencsv", "csv"), ("lazysimple", "csv"), ("text", "csv")):
        if word in blob:
            return fmt
    return None


def dynamo_arn(node: dict) -> str | None:
    p = node["properties"]
    if p.get("tableArn"):
        return p["tableArn"]
    if node["id"].startswith("dynamoDbTable:"):
        return urllib.parse.unquote(node["id"].split(":", 1)[1])
    return None


def source_kind(p: dict, glue_table: dict | None) -> str:
    vendor = (p.get("vendor") or "").upper()
    if vendor == "DYNAMODB":
        return "dynamodb"
    if vendor == "S3_TABLES":
        return "s3-tables"
    if vendor in ("REDSHIFT", "RDS", "AURORA", "POSTGRES", "ORACLE", "MYSQL", "SNOWFLAKE", "DATABRICKS"):
        return "jdbc"
    loc = ((glue_table or {}).get("StorageDescriptor") or {}).get("Location") or ""
    if loc.startswith("s3://"):
        return "s3"
    return "glue"


def merge_ontology_edges(snapshot: dict) -> list[dict]:
    """Join IRI aliases from the change log to traversal edges, keeping their provenance."""
    schema_nodes = {n["id"] for n in snapshot["nodes"] if n["id"].startswith("ontology-schema:")}
    by_key = {}
    aliases = {}
    for edge in snapshot["edges"]:
        frm = ontology_endpoint(edge["from"], schema_nodes)
        to = ontology_endpoint(edge["to"], schema_nodes)
        key = (frm, to, edge["type"])
        if (frm, to) != (edge["from"], edge["to"]):
            aliases[edge_key(edge["from"], edge["to"], edge["type"])] = edge_key(*key)
        if key not in by_key:
            by_key[key] = {**edge, "from": frm, "to": to}
            continue
        kept = by_key[key]
        kept["seenBy"] = sorted(set(kept["seenBy"]) | set(edge["seenBy"]))
        kept["properties"] = {**edge["properties"], **kept["properties"]}
        history = kept["curation"]["changes"].copy()
        history.extend(c for c in edge["curation"]["changes"] if c not in history)
        entity = edge_key(*key)
        kept["curation"] = curation_state(entity, True, {entity: history}, kept["properties"])

    # A log entry for an edge also seen by traversal is no longer a gap in crawl coverage.
    crawled = {edge_key(*key) for key, edge in by_key.items() if set(edge["seenBy"]) - {"changelog"}}
    log_only = snapshot["crawl"]["onlyInChangelog"]["edges"]
    snapshot["crawl"]["onlyInChangelog"]["edges"] = list(dict.fromkeys(
        aliases.get(key, key) for key in log_only if aliases.get(key, key) not in crawled))
    return sorted(by_key.values(), key=lambda e: (e["type"] or "", e["from"], e["to"]))


def refresh_vocabulary(snapshot: dict) -> None:
    """Derive the vocabulary, links and totals from the graph, including on snapshot replay."""
    nodes = snapshot["nodes"]
    edges = merge_ontology_edges(snapshot)
    snapshot["edges"] = edges
    custom_types = {t for o in snapshot.get("customOntologies", []) for t in o.get("nodeTypes", [])}
    links: dict[str, list] = {}
    for e in edges:
        links.setdefault(e["from"], []).append({"edge": e["type"], "to": e["to"]})
        links.setdefault(e["to"], []).append({"edge": e["type"], "from": e["from"]})
    terms, rules = [], []
    for n in nodes:
        p = n["properties"]
        if n["type"] in TERM_TYPES or (n["type"] in custom_types and n["type"] not in RULE_TYPES):
            terms.append({"nodeId": n["id"], "type": n["type"], "name": p.get("classLabel") or n["name"],
                          "definition": p.get("definition") or n["description"],
                          "synonyms": p.get("synonyms") or [], "expression": p.get("expression"),
                          "links": links.get(n["id"], []), "curation": n["curation"]})
        elif n["type"] in RULE_TYPES:
            text = (p.get("statement") or p.get("rule") or p.get("sql") or p.get("query") or p.get("instruction")
                    or p.get("question") or p.get("definition") or n["description"])
            rules.append({"nodeId": n["id"], "type": n["type"], "name": n["name"], "text": text,
                          "properties": p, "links": links.get(n["id"], []), "curation": n["curation"]})

    snapshot["terms"], snapshot["rules"] = terms, rules
    snapshot["counts"].update(terms=len(terms), rules=len(rules), edges=len(edges))
    snapshot["coverage"] = coverage(snapshot)


# -------------------------------------------------------------------------------------------- the build --
def build(result: dict, *, region: str, transport: str, budget_report: dict,
          include_changelog: bool = True) -> dict:
    graph: Graph = result["graph"]
    log_graph, changes, pending = replay_changelog(result["curation"])
    crawled_ids = set(graph.nodes)
    crawled_edges = set(graph.edges)
    only_in_log_nodes = [k for k in log_graph.nodes if k not in crawled_ids]
    only_in_log_edges = [k for k in log_graph.edges if k not in crawled_edges]
    for nid, n in log_graph.nodes.items():
        if nid in graph.nodes:
            cur = graph.nodes[nid]
            for k, v in n["properties"].items():
                cur["properties"].setdefault(k, v)
            cur["seenBy"].append("changelog")
        elif include_changelog:
            graph.nodes[nid] = n
    schema_nodes = {nid for nid in graph.nodes if nid.startswith("ontology-schema:")}
    for k, e in log_graph.edges.items():
        if k in graph.edges:
            graph.edges[k]["seenBy"].append("changelog")
        elif include_changelog or edge_key(ontology_endpoint(e["from"], schema_nodes),
                                           ontology_endpoint(e["to"], schema_nodes), e["type"]) in crawled_edges:
            graph.edges[k] = e
    # An edge from the change log may lack its type while the crawl knows it; drop the untyped duplicate.
    typed = {(e["from"], e["to"]) for e in graph.edges.values() if e.get("type")}
    for k in [k for k, e in graph.edges.items() if not e.get("type") and (e["from"], e["to"]) in typed]:
        graph.edges.pop(k)

    nodes = []
    for nid, n in graph.nodes.items():
        p = n["properties"]
        nodes.append({"id": nid, "type": node_type(n), "name": node_name(n), "description": p.get("description"),
                      "properties": p, "seenBy": sorted(set(n["seenBy"])),
                      "curation": curation_state("node:" + nid, True, changes, p)})
    nodes.sort(key=lambda x: (x["type"], x["name"], x["id"]))
    by_id = {n["id"]: n for n in nodes}
    edges = []
    for e in graph.edges.values():
        edges.append({"from": e["from"], "to": e["to"], "type": e.get("type"), "properties": e["properties"],
                      "seenBy": sorted(set(e["seenBy"])),
                      "curation": curation_state(f"edge:{e['from']}|{e['to']}", True, changes, e["properties"])})
    edges.sort(key=lambda x: (x["type"] or "", x["from"], x["to"]))

    # ---- tables and columns
    glue = result["sources"].get("glue", {})
    glue_tables = {(db, t["Name"]): t for db, g in glue.items() for t in g["tables"]}
    dynamo = result["sources"].get("dynamodb", {})
    has_column: dict[str, list[str]] = {}
    for e in edges:
        if e["type"] == "AWS::CONTEXT::HAS_COLUMN":
            has_column.setdefault(e["from"], []).append(e["to"])
    schema_of: dict[str, str] = {}
    for e in edges:
        if e["type"] == "AWS::CONTEXT::HAS_TABLE":
            schema_of[e["to"]] = e["from"]
    tables = []
    claimed: set[str] = set()
    for n in nodes:
        if n["type"] != TABLE:
            continue
        p = n["properties"]
        col_ids = list(dict.fromkeys(has_column.get(n["id"], []) + [
            c["id"] for c in nodes if c["type"] == COLUMN and c["properties"].get("tableNodeId") == n["id"]]))
        claimed.update(col_ids)
        db = p.get("databaseName") or p.get("schemaName")
        tname = p.get("tableName") or n["name"]
        gt = glue_tables.get((db, tname))
        arn = dynamo_arn(n) if (p.get("vendor") or "").upper() == "DYNAMODB" else None
        dd = dynamo.get(arn) if arn else None
        gcols = {}
        if gt:
            sd = gt.get("StorageDescriptor") or {}
            for i, c in enumerate(sd.get("Columns") or []):
                gcols[c["Name"]] = {"type": c.get("Type"), "comment": c.get("Comment"), "position": i,
                                    "partitionKey": False}
            for i, c in enumerate(gt.get("PartitionKeys") or []):
                gcols[c["Name"]] = {"type": c.get("Type"), "comment": c.get("Comment"),
                                    "position": len(gcols), "partitionKey": True}
        key: list[str] = []
        attr_types = {}
        if dd:
            key = [k["AttributeName"] for k in sorted(dd.get("KeySchema") or [], key=lambda k: k["KeyType"] != "HASH")]
            attr_types = {a["AttributeName"]: a["AttributeType"] for a in dd.get("AttributeDefinitions") or []}
        columns = []
        for cid in col_ids:
            c = by_id.get(cid)
            if not c:
                continue
            cp = c["properties"]
            cname = cp.get("columnName") or c["name"]
            g = gcols.pop(cname, None)
            columns.append({
                "name": cname, "nodeId": cid, "inContext": True,
                "dataType": cp.get("dataType") or (g or {}).get("type") or attr_types.get(cname),
                "sourceType": (g or {}).get("type") or attr_types.get(cname),
                "description": cp.get("description") or (g or {}).get("comment"),
                "isPrimaryKey": bool(cp.get("isPrimaryKey")) or cname in key,
                "isPartitionKey": bool(cp.get("isPartitionKey")) or bool((g or {}).get("partitionKey")),
                "nullable": cp.get("isNullable"),
                "position": cp.get("ordinalPosition", (g or {}).get("position")),
                "curation": c["curation"],
            })
        for cname, g in gcols.items():  # in Glue, not in Context's graph
            columns.append({"name": cname, "nodeId": None, "inContext": False, "dataType": g["type"],
                            "sourceType": g["type"], "description": g.get("comment"), "isPrimaryKey": False,
                            "isPartitionKey": g["partitionKey"], "nullable": None, "position": g["position"],
                            "curation": {"state": "not-in-context", "reviewed": False, "changes": []}})
        for k in key:  # DynamoDB key attributes Context never made a node for
            if not any(c["name"] == k for c in columns):
                columns.append({"name": k, "nodeId": None, "inContext": False, "dataType": attr_types.get(k),
                                "sourceType": attr_types.get(k), "description": None, "isPrimaryKey": True,
                                "isPartitionKey": False, "nullable": False, "position": -1,
                                "curation": {"state": "not-in-context", "reviewed": False, "changes": []}})
        columns.sort(key=lambda c: (c["position"] if isinstance(c["position"], int) and c["position"] >= 0
                                    else (-1 if c["isPrimaryKey"] else 10_000), c["name"]))
        if not key:
            key = [c["name"] for c in columns if c["isPrimaryKey"]]
        sd = (gt or {}).get("StorageDescriptor") or {}
        schema_node = by_id.get(schema_of.get(n["id"], ""))
        tables.append({
            "nodeId": n["id"], "name": tname, "vendor": p.get("vendor"), "source": source_kind(p, gt),
            "database": db, "schemaName": p.get("schemaName"), "catalogId": p.get("catalogId"), "description": n["description"] or (gt or {}).get(
                "Description"), "schemaNodeId": schema_node["id"] if schema_node else None,
            "schemaDescription": schema_node["description"] if schema_node else None,
            "location": sd.get("Location"), "format": glue_format(gt) if gt else None,
            "tableArn": p.get("tableArn") or arn, "key": key, "tableKind": p.get("tableKind"),
            "inGlue": gt is not None, "describedByDynamoDb": dd is not None,
            "curation": n["curation"], "columns": columns,
        })
    tables.sort(key=lambda t: (t["source"], t["database"] or "", t["name"]))

    # Glue tables in the databases Context knows, with no Context node.
    known = {(t["database"], t["name"]) for t in tables}
    missing_tables = sorted([{"database": db, "name": name} for (db, name) in glue_tables if (db, name) not in known],
                            key=lambda x: (x["database"], x["name"]))

    # ---- joins
    col_index = {c["nodeId"]: (t["name"], c["name"]) for t in tables for c in t["columns"] if c["nodeId"]}
    tbl_index = {t["nodeId"]: t["name"] for t in tables}
    joins = []
    for e in edges:
        if e["type"] in JOIN_EDGES:
            f, to = col_index.get(e["from"]), col_index.get(e["to"])
            joins.append({"type": e["type"], "from": e["from"], "to": e["to"],
                          "fromTable": f[0] if f else tbl_index.get(e["from"]), "fromColumn": f[1] if f else None,
                          "toTable": to[0] if to else tbl_index.get(e["to"]), "toColumn": to[1] if to else None,
                          "curation": e["curation"]})

    # ---- sources
    sources = []
    for db, g in sorted(glue.items()):
        locs = sorted({(t.get("StorageDescriptor") or {}).get("Location") for t in g["tables"]} - {None})
        sources.append({"kind": "glue-database", "name": db, "tables": len(g["tables"]), "locations": locs})
    for arn, d in sorted(dynamo.items()):
        sources.append({"kind": "dynamodb-table", "name": d.get("TableName") or arn.rsplit("/", 1)[-1],
                        "arn": arn, "key": [k["AttributeName"] for k in d.get("KeySchema") or []],
                        "itemCount": d.get("ItemCount")})
    for t in tables:
        if t["source"] == "jdbc":
            sources.append({"kind": "jdbc-table", "vendor": t["vendor"], "database": t["database"], "name": t["name"]})

    ac = result["agentContext"]
    snapshot = {
        "format": SNAPSHOT_FORMAT,
        "version": SNAPSHOT_VERSION,
        "exportedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "tool": {"name": "aws-context-export", "version": __version__},
        "transport": transport,
        "region": region,
        "agentContext": {k: ac.get(k) for k in ("id", "arn", "name", "description", "status", "createdAt",
                                                 "updatedAt", "connectionMappings")},
        "customOntologies": result.get("customOntologies", []),
        "mcpTools": result.get("mcpTools"),
        "counts": {},
        "nodes": nodes,
        "edges": edges,
        "tables": tables,
        "joins": joins,
        "sources": sources,
        "curation": {
            "proposals": [{k: p.get(k) for k in ("id", "changeSetId", "title", "generatedBy", "status",
                                                  "createdAt", "updatedAt", "accessControl")}
                          for p in result["curation"].get("proposals", [])],
            "changeSets": [{**{k: c.get(k) for k in ("id", "status", "generatedBy", "createdAt", "updatedAt",
                                                     "accessControl")},
                            "operations": len(c.get("operations") or [])}
                           for c in result["curation"].get("changeSets", [])],
        },
        "proposed": pending,
        "crawl": {
            "searches": result["searches"], "traversals": result["traversals"],
            "seedNodeTypes": result.get("seedNodeTypes", []), "frontier": result["frontier"],
            "stopped": result["stopped"], "errors": result["errors"], "seconds": result.get("seconds"),
            "onlyInChangelog": {"nodes": only_in_log_nodes, "edges": only_in_log_edges},
            "changelogMerged": include_changelog, "glueTablesWithoutContextNode": missing_tables,
        },
        "costs": budget_report,
    }
    snapshot["counts"] = {"nodes": len(nodes), "tables": len(tables),
                          "columns": sum(len(t["columns"]) for t in tables), "joins": len(joins),
                          "proposals": len(snapshot["curation"]["proposals"]),
                          "changeSets": len(snapshot["curation"]["changeSets"]), "proposedChanges": len(pending)}
    refresh_vocabulary(snapshot)
    return snapshot
