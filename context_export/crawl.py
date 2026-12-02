"""Read a Context graph out, breadth first, within an agent-unit budget.

Context documents no export, and no call lists every node. What it does offer:

- ``SearchAgentContext``: up to 25 hits per query (seen on 1 Dec 2026: later pages came back empty), with a filter on
  any node property. The crawler searches once per node type the context's ontologies allow (``nodeType = T``), plus a
  few broad queries, plus the name of every Glue table it can see. Those are the seeds.
- ``TraverseAgentContext``: a node's neighbours, both directions, with the edges between them. The crawler walks out
  from every seed until nothing new turns up, or the budget or ``--max-nodes`` stops it.
- The curation record: ``ListCurationProposals`` (every status) and ``ListChangeSets`` with
  ``ListChangeSetOperations``. Replaying the published change sets in order gives a second, independent view of the
  graph (every put, update and delete the graph has accepted), which the crawler uses to find nodes search and
  traversal missed, and to say how each node came to be: generated from a source, edited, approved by a curator.

Then the sources themselves: Glue ``GetTables`` for every database Context knows (columns, types, partition keys, the S3
location and format), and DynamoDB ``DescribeTable`` for key schemas.

Everything is read-only. Every call goes through the cache, so an interrupted crawl resumes at no extra cost.
"""
from __future__ import annotations

import json
import time
import urllib.parse
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Callable

from .budget import Budget, BudgetExceeded
from .transport import CachedTransport, Transport, TransportError

PROPOSAL_STATUSES = ["PENDING_REVIEW", "APPROVED", "REJECTED", "SUPERSEDED", "FAILED", "PUBLISHING", "ARCHIVED"]
CHANGE_SET_STATUSES = ["DRAFT", "PENDING", "AUTHORIZED", "SUPPRESSED", "PUBLISHED", "FAILED"]
BROAD_QUERIES = ["*", "data", "table", "business term", "rule", "metric", "definition"]
SEARCH_PAGE = 25
TRAVERSE_PAGE = 100
MAX_PAGES = 40


def system_ontologies() -> dict:
    text = resources.files("context_export").joinpath("data/system-ontologies.json").read_text()
    return json.loads(text)["ontologies"]


def flat(props: dict | None) -> dict:
    """Context's typed values ({"stringValue": "x"}) to plain ones."""
    out = {}
    for k, v in (props or {}).items():
        if isinstance(v, dict) and len(v) == 1:
            out[k] = next(iter(v.values()))
        else:
            out[k] = v
    return out


def type_word(node_type: str) -> str:
    return node_type.split("::")[-1].replace("_", " ").lower()


def edge_key(frm: str, to: str, etype: str | None) -> str:
    return f"{frm}|{etype or ''}|{to}"


@dataclass
class CrawlOptions:
    agent_context: str | None = None
    seed_types: str = "all"            # all | none | comma list of node types
    seed_queries: list[str] = field(default_factory=list)
    max_nodes: int | None = None
    include_changelog: bool = True
    include_sources: bool = True
    region: str = "eu-west-1"


@dataclass
class Graph:
    nodes: dict[str, dict] = field(default_factory=dict)
    edges: dict[str, dict] = field(default_factory=dict)

    def add_node(self, node_id: str, props: dict, seen_by: str) -> bool:
        new = node_id not in self.nodes
        n = self.nodes.setdefault(node_id, {"id": node_id, "properties": {}, "seenBy": []})
        n["properties"].update(props or {})
        if seen_by not in n["seenBy"]:
            n["seenBy"].append(seen_by)
        return new

    def add_edge(self, frm: str, to: str, props: dict, seen_by: str) -> None:
        etype = (props or {}).get("edgeType")
        key = edge_key(frm, to, etype)
        e = self.edges.setdefault(key, {"from": frm, "to": to, "type": etype, "properties": {}, "seenBy": []})
        e["properties"].update(props or {})
        if seen_by not in e["seenBy"]:
            e["seenBy"].append(seen_by)


class Crawler:
    def __init__(self, transport: Transport, budget: Budget, opts: CrawlOptions,
                 log: Callable[[str], None] = print):
        self.t = transport
        self.budget = budget
        self.opts = opts
        self.log = log
        self.graph = Graph()
        self.searches: list[dict] = []
        self.traversals = 0
        self.errors: list[dict] = []
        self.stopped: str | None = None
        self.frontier: list[str] = []
        self.started = time.time()

    # ------------------------------------------------------------------------------------------------- calls --
    def call(self, op: str, params: dict) -> dict:
        cached = isinstance(self.t, CachedTransport) and self.t.was_cached(op, params)
        if not cached:
            self.budget.check(op)
        res = self.t.call(op, params)
        if cached:
            self.budget.note_cached(op)
        else:
            self.budget.charge(op)
        return res

    def paged(self, op: str, params: dict, key: str = "items", token_name: str = "nextToken") -> tuple[list, int, bool]:
        """All pages of a list call. Returns (items, pages, more_left). Stops on an empty page even if a token
        comes back (search does that)."""
        items, token, pages = [], None, 0
        while True:
            p = dict(params, **({token_name: token} if token else {}))
            res = self.call(op, p)
            pages += 1
            got = res.get(key, []) or []
            items.extend(got)
            token = res.get(token_name)
            if not token or not got:
                return items, pages, False
            if pages >= MAX_PAGES:
                return items, pages, True

    def soft(self, what: str, fn: Callable[[], Any], default: Any = None) -> Any:
        """Run a call; record (not raise) an AWS error. A budget stop is re-raised."""
        try:
            return fn()
        except BudgetExceeded:
            raise
        except TransportError as exc:
            self.errors.append({"what": what, "code": exc.code, "message": str(exc)[:300]})
            return default

    # --------------------------------------------------------------------------------------- agent context --
    def resolve_context(self) -> dict:
        items, _, _ = self.paged("ListAgentContexts", {"maxResults": 100})
        want = self.opts.agent_context
        if want:
            match = [a for a in items if want in (a.get("id"), a.get("name"), a.get("arn"))]
        else:
            match = items if len(items) == 1 else []
        if not match:
            names = ", ".join(f"{a.get('name')} ({a.get('id')})" for a in items) or "none"
            raise SystemExit(f"Pick an agent context with --agent-context. In this account and region: {names}")
        ac = match[0]
        detail = self.soft("GetAgentContext", lambda: self.call("GetAgentContext", {"agentContextId": ac["id"]}), {})
        return {**ac, **(detail or {})}

    def ontology_ids(self, ac: dict) -> list[str]:
        ids = []
        for m in ac.get("connectionMappings") or []:
            for o in m.get("ontologyMappings") or []:
                if o.get("ontologyId") not in ids:
                    ids.append(o["ontologyId"])
        return ids or ["data"]

    def seed_node_types(self, ac: dict) -> tuple[list[str], list[dict]]:
        mode = self.opts.seed_types
        if mode == "none":
            return [], []
        if mode != "all":
            return [t.strip() for t in mode.split(",") if t.strip()], []
        system = system_ontologies()
        types: list[str] = []
        custom: list[dict] = []
        for oid in self.ontology_ids(ac):
            short = oid.rsplit("/", 1)[-1]
            if short in system:
                types += [t for t in system[short]["nodeTypes"] if t not in types]
                continue
            got = self.soft(f"GetOntology {short}", lambda: self.call("GetOntology", {"ontologyId": oid}), {})
            tmpl = {}
            try:
                tmpl = json.loads((got or {}).get("template") or "{}").get("Ontology", {})
            except json.JSONDecodeError:
                pass
            names = [n.get("typeName") for n in tmpl.get("NodeTypeDefs", []) if n.get("typeName")]
            custom.append({"ontologyId": oid, "name": (got or {}).get("name"), "version": (got or {}).get("version"),
                           "nodeTypes": names,
                           "edgeTypes": [e.get("typeName") for e in tmpl.get("EdgeTypeDefs", [])]})
            types += [t for t in names if t not in types]
        # Types any context can hold even when its ontology mapping says otherwise.
        for t in system["data"]["nodeTypes"]:
            if t not in types:
                types.append(t)
        return types, custom

    # ----------------------------------------------------------------------------------------------- seeds --
    def search(self, acid: str, query: str, search_type: str = "AUTO", node_type: str | None = None,
               reason: str = "") -> list[str]:
        params: dict = {"agentContextId": acid, "query": query, "searchType": search_type, "maxResults": SEARCH_PAGE}
        if node_type:
            params["filter"] = {"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}}
        items, pages, more = self.paged("SearchAgentContext", params)
        ids = []
        for it in items:
            props = flat(it.get("properties"))
            if it.get("entityType") == "EDGE" and it.get("edgeId"):
                self.graph.add_edge(it["edgeId"]["from"], it["edgeId"]["to"], props, "search")
                ids += [it["edgeId"]["from"], it["edgeId"]["to"]]
            elif it.get("nodeId"):
                self.graph.add_node(it["nodeId"], props, "search")
                ids.append(it["nodeId"])
        self.searches.append({"query": query, "searchType": search_type, "nodeType": node_type, "reason": reason,
                              "hits": len(items), "pages": pages,
                              "atCap": len(items) >= SEARCH_PAGE or more})
        return ids

    # ----------------------------------------------------------------------------------------------- walk --
    def traverse(self, acid: str, node_id: str) -> list[str]:
        params = {"agentContextId": acid, "nodeId": node_id,
                  "traversalStrategy": {"direction": "BOTH", "maxDepth": 1}, "maxResults": TRAVERSE_PAGE}
        items, _, _ = self.paged("TraverseAgentContext", params)
        self.traversals += 1
        out = []
        for it in items:
            nid = it.get("nodeId")
            if nid:
                self.graph.add_node(nid, flat(it.get("properties")), "traverse")
                out.append(nid)
            for pe in it.get("pathEdges") or []:
                eid = pe.get("edgeId") or {}
                if eid.get("from") and eid.get("to"):
                    self.graph.add_edge(eid["from"], eid["to"], flat(pe.get("properties")), "traverse")
                    out += [eid["from"], eid["to"]]
        return out

    def walk(self, acid: str, seeds: list[str]) -> None:
        queue: list[str] = []
        queued: set[str] = set()
        for s in seeds:
            if s not in queued:
                queued.add(s)
                queue.append(s)
        i = 0
        while i < len(queue):
            if self.opts.max_nodes and len(self.graph.nodes) >= self.opts.max_nodes:
                self.stopped = self.stopped or f"--max-nodes {self.opts.max_nodes} reached"
                break
            nid = queue[i]
            i += 1
            try:
                found = self.soft(f"traverse {nid[:80]}", lambda: self.traverse(acid, nid), [])
            except BudgetExceeded as exc:
                self.stopped = f"budget: {exc}"
                i -= 1
                break
            for n in found:
                if n not in queued:
                    queued.add(n)
                    queue.append(n)
            if i % 50 == 0:
                self.log(f"  walked {i} nodes, {len(self.graph.nodes)} known, {len(queue) - i} queued, "
                         f"~{self.budget.spent:.2f} agent units")
        self.frontier = queue[i:]
        self.walked = i

    # ------------------------------------------------------------------------------------------- curation --
    def curation(self, acid: str) -> dict:
        proposals: list[dict] = []
        for st in PROPOSAL_STATUSES:
            got = self.soft(f"ListCurationProposals {st}", lambda: self.paged(
                "ListCurationProposals", {"agentContextId": acid, "status": st, "maxResults": 100})[0], [])
            proposals += got or []
        change_sets: list[dict] = []
        for st in CHANGE_SET_STATUSES:
            got = self.soft(f"ListChangeSets {st}", lambda: self.paged(
                "ListChangeSets", {"agentContextId": acid, "status": st, "maxResults": 100})[0], [])
            change_sets += got or []
        ops_read = 0
        for cs in change_sets:
            ops = self.soft(f"ListChangeSetOperations {cs['id']}", lambda: self.paged(
                "ListChangeSetOperations", {"agentContextId": acid, "changeSetId": cs["id"], "maxResults": 100})[0])
            cs["operations"] = ops
            if ops is not None:
                ops_read += 1
        return {"proposals": proposals, "changeSets": change_sets, "changeSetsWithOperations": ops_read}

    # -------------------------------------------------------------------------------------------- sources --
    def sources(self) -> dict:
        """Glue databases and DynamoDB tables named by the graph's nodes, read from the sources themselves."""
        dbs: dict[tuple, dict] = {}
        ddb: dict[str, dict] = {}
        for n in self.graph.nodes.values():
            p = n["properties"]
            if p.get("vendor") == "GLUE" and p.get("nodeType") in ("AWS::CONTEXT::TABLE", "AWS::CONTEXT::SCHEMA"):
                db = p.get("databaseName") or p.get("schemaName") or p.get("name")
                if db:
                    dbs.setdefault((p.get("catalogId"), db), {})
            if p.get("vendor") == "DYNAMODB" and p.get("nodeType") == "AWS::CONTEXT::TABLE":
                arn = p.get("tableArn") or urllib.parse.unquote(n["id"].split(":", 1)[1])
                ddb[arn] = {}
        glue = {}
        for (catalog, db) in sorted(dbs, key=lambda k: (k[0] or "", k[1])):
            params = {"DatabaseName": db, **({"CatalogId": catalog} if catalog else {})}
            tables = self.soft(f"glue GetTables {db}", lambda: self.paged("glue:GetTables", params, "TableList", "NextToken")[0])
            if tables is not None:
                glue[db] = {"catalogId": catalog, "tables": tables}
        dynamo = {}
        for arn in sorted(ddb):
            got = self.soft(f"dynamodb DescribeTable {arn.rsplit('/', 1)[-1]}",
                            lambda: self.call("dynamodb:DescribeTable", {"TableName": arn}))
            if got:
                dynamo[arn] = got.get("Table", got)
        return {"glue": glue, "dynamodb": dynamo}

    # -------------------------------------------------------------------------------------------- the run --
    def run(self) -> dict:
        ac = self.resolve_context()
        acid = ac["id"]
        self.log(f"agent context {ac.get('name')} ({ac.get('status')})")
        tools = None
        try:
            tools = self.t.list_tools()
        except TransportError as exc:
            self.errors.append({"what": "tools/list", "code": exc.code, "message": str(exc)[:300]})
        types, custom = self.seed_node_types(ac)
        seeds: list[str] = []
        sources: dict = {"glue": {}, "dynamodb": {}}
        curation: dict = {"proposals": [], "changeSets": [], "changeSetsWithOperations": 0}
        try:
            self.log(f"seeding: {len(types)} node types, {len(BROAD_QUERIES) + len(self.opts.seed_queries)} queries")
            for t in types:
                seeds += self.soft(f"search type {t}", lambda: self.search(
                    acid, type_word(t), node_type=t, reason="node type"), []) or []
            for q in BROAD_QUERIES + list(self.opts.seed_queries):
                seeds += self.soft(f"search {q}", lambda: self.search(acid, q, reason="broad"), []) or []
            if self.opts.include_sources:
                sources = self.sources()
                for db, g in sources["glue"].items():
                    for tb in g["tables"]:
                        seeds += self.soft(f"search table {tb['Name']}", lambda: self.search(
                            acid, tb["Name"], "KEYWORD", "AWS::CONTEXT::TABLE", reason=f"glue table {db}"), []) or []
            self.log(f"seeded {len(set(seeds))} nodes; walking the graph")
            self.walk(acid, seeds)
            self.log(f"walked {getattr(self, 'walked', 0)} nodes; reading the curation record")
            curation = self.curation(acid)
            if self.opts.include_sources:
                more = self.sources()  # tables found by the walk that seeding missed
                for k in ("glue", "dynamodb"):
                    for name, v in more[k].items():
                        sources[k].setdefault(name, v)
        except BudgetExceeded as exc:
            self.stopped = self.stopped or f"budget: {exc}"
            self.log(f"stopped: {self.stopped}")
        return {
            "agentContext": ac,
            "customOntologies": custom,
            "seedNodeTypes": types,
            "mcpTools": tools,
            "graph": self.graph,
            "searches": self.searches,
            "traversals": self.traversals,
            "frontier": self.frontier,
            "stopped": self.stopped,
            "errors": self.errors,
            "curation": curation,
            "sources": sources,
            "seconds": round(time.time() - self.started, 1),
        }


class SourcesRouter(Transport):
    """Routes ``glue:*`` and ``dynamodb:*`` ops to boto3, everything else to the Context transport."""

    def __init__(self, context: Transport, session=None):
        self.context = context
        self.session = session
        self.name = context.name
        self._clients: dict = {}

    def _client(self, service: str):
        if service not in self._clients:
            if self.session is None:
                import boto3
                self.session = boto3.Session()
            self._clients[service] = self.session.client(service)
        return self._clients[service]

    def call(self, op: str, params: dict) -> dict:
        if ":" not in op:
            return self.context.call(op, params)
        service, name = op.split(":", 1)
        if (service, name) not in {("glue", "GetTables"), ("glue", "GetDatabase"), ("dynamodb", "DescribeTable")}:
            raise TransportError(f"{op} is not an allowed read")
        from botocore.exceptions import ClientError

        from .transport import _snake, plain
        try:
            return plain(getattr(self._client(service), _snake(name))(**params))
        except ClientError as exc:
            err = exc.response.get("Error", {})
            raise TransportError(f"{op}: {err.get('Code')}: {err.get('Message')}", err.get("Code")) from None

    def list_tools(self):
        return self.context.list_tools()

    def close(self) -> None:
        self.context.close()
