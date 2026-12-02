"""Snapshot -> OWL in Turtle, in the shape AWS Context accepts as a brought ontology, and back.

What AWS's "Prepare your ontology file" page asks for (read 1 Dec 2026), and how this writer meets it:

- declare classes with ``owl:Class``: one per table, plus one per business term, concept or metric;
- give each property a domain: each column is an ``owl:DatatypeProperty`` with ``rdfs:domain`` its table's class and
  ``rdfs:range`` an XSD type; each join is an ``owl:ObjectProperty`` with domain and range;
- everything in one file, no ``owl:imports``; a namespace you own (``--owl-namespace``);
- unique local names per class; names for what they mean (``rdfs:label`` keeps the source's own name);
- definitions in ``rdfs:comment`` / ``skos:definition``, other names in ``skos:altLabel``;
- business rules as SHACL shapes on the class they apply to (``sh:targetClass``), explained in ``rdfs:comment``;
- an identifying property per class where the source declares a key;
- within the limits: 2 MB, 2,048 classes, 128 properties per class, 7,952 properties, 200,000 triples, IRIs up to
  1,024 characters (``check()`` reports each).

Provenance rides on annotation properties in ``urn:aws-context-export:`` (node id, node type, curation state, source),
so re-reading the file (``read()``) recovers which Context node each class and property came from.
"""
from __future__ import annotations

import re
from pathlib import Path

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS, OWL, RDF, RDFS, SKOS, XSD

from ..snapshot import ONTOLOGY_CLASS, SUBCLASS_EDGES, ontology_iri
from .taxi import join_names

SH = Namespace("http://www.w3.org/ns/shacl#")
SCHEMA = Namespace("https://schema.org/")
CX = Namespace("urn:aws-context-export:")
LIMITS = {"bytes": 2_000_000, "classes": 2048, "propertiesPerClass": 128, "properties": 7952, "triples": 200_000,
          "iriLength": 1024}
KB_LIMITS = {"bytes": 400_000, "classes": 128, "propertiesPerClass": 49, "properties": 2000}
XSD_TYPES = [
    (re.compile(r"^(bigint|long)"), XSD.long),
    (re.compile(r"^(small|tiny)?int|^integer|^serial"), XSD.integer),
    (re.compile(r"^(numeric|decimal|real|double|float|money|number)"), XSD.decimal),
    (re.compile(r"^(timestamp|datetime)"), XSD.dateTime),
    (re.compile(r"^date"), XSD.date),
    (re.compile(r"^bool"), XSD.boolean),
]
DYNAMO = {"S": XSD.string, "N": XSD.decimal, "B": XSD.base64Binary, "BOOL": XSD.boolean}


def xsd(dtype: str | None) -> URIRef:
    d = (dtype or "").strip()
    if d.upper() in DYNAMO:
        return DYNAMO[d.upper()]
    for pattern, t in XSD_TYPES:
        if pattern.search(d.lower()):
            return t
    return XSD.string


def pascal(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text or "")
    out = "".join(w[:1].upper() + w[1:] for w in words)
    return ("C" + out) if not out or out[0].isdigit() else out


def camel(text: str) -> str:
    p = pascal(text)
    return p[:1].lower() + p[1:]


def singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


class OwlWriter:
    def __init__(self, snapshot: dict, namespace: str | None = None, strip_prefix: list[str] | None = None):
        self.s = snapshot
        name = re.sub(r"[^a-z0-9]+", "-", (snapshot["agentContext"].get("name") or "context").lower()).strip("-")
        self.ns = Namespace(namespace or f"https://example.com/ontology/{name}#")
        self.strip = sorted(strip_prefix or [], key=len, reverse=True)

    def base(self, table: str) -> str:
        for p in self.strip:
            if table.startswith(p) and len(table) > len(p):
                return table[len(p):]
        return table

    def provenance(self, g: Graph, subj, node_id, node_type, curation: dict | None, **extra) -> None:
        if node_id:
            g.add((subj, CX.nodeId, Literal(node_id)))
        if node_type:
            g.add((subj, CX.nodeType, Literal(node_type)))
        if curation:
            g.add((subj, CX.curation, Literal(curation.get("state", "unknown"))))
            g.add((subj, CX.reviewed, Literal(bool(curation.get("reviewed")))))
        for k, v in extra.items():
            if v not in (None, "", []):
                g.add((subj, CX[k], Literal(v if not isinstance(v, list) else ", ".join(map(str, v)))))

    def build(self) -> Graph:
        g = Graph()
        ns = self.ns
        for prefix, n in (("", ns), ("owl", OWL), ("rdfs", RDFS), ("xsd", XSD), ("skos", SKOS), ("sh", SH),
                          ("dcterms", DCTERMS), ("cx", CX)):
            g.bind(prefix, n)
        ac = self.s["agentContext"]
        onto = URIRef(str(ns).rstrip("#/"))
        g.add((onto, RDF.type, OWL.Ontology))
        g.add((onto, RDFS.label, Literal(f"{ac.get('name')} (exported from AWS Context)")))
        g.add((onto, RDFS.comment, Literal(
            f"Tables, columns, joins, business terms and rules from the AWS Context agent context '{ac.get('name')}', "
            f"exported {self.s['exportedAt']} by aws-context-export. Provenance (Context node ids, curation state) is "
            "on cx: annotation properties.")))
        g.add((onto, OWL.versionInfo, Literal(self.s["exportedAt"])))
        for ap in ("nodeId", "nodeType", "curation", "reviewed", "source", "location", "sourceName", "dataType",
                   "identifier", "expression", "inContext", "fromNode", "toNode", "mappedTo"):
            g.add((CX[ap], RDF.type, OWL.AnnotationProperty))

        imported = {n["id"]: URIRef(n["properties"]["iri"]) for n in self.s["nodes"]
                    if n["type"] == ONTOLOGY_CLASS and n["properties"].get("iri")}
        used = {str(iri).removeprefix(str(ns)) for iri in imported.values() if str(iri).startswith(str(ns))}

        def unique(local: str) -> str:
            out, i = local, 2
            while out in used:
                out, i = f"{local}{i}", i + 1
            used.add(out)
            return out

        self.class_of: dict[str, URIRef] = {}
        self.prop_of: dict[str, URIRef] = {}
        # business terms, concepts, metrics -> classes
        for term in self.s["terms"]:
            c = imported.get(term["nodeId"]) or ns[unique(pascal(term["name"]))]
            self.class_of[term["nodeId"]] = c
            g.add((c, RDF.type, OWL.Class))
            g.add((c, RDFS.label, Literal(term["name"])))
            if term.get("definition"):
                g.add((c, SKOS.definition, Literal(term["definition"])))
                g.add((c, RDFS.comment, Literal(term["definition"])))
            for syn in term.get("synonyms") or []:
                g.add((c, SKOS.altLabel, Literal(str(syn))))
            self.provenance(g, c, term["nodeId"], term["type"], term["curation"], expression=term.get("expression"))
        # tables -> classes; columns -> datatype properties
        for t in self.s["tables"]:
            c = ns[unique(pascal(singular(self.base(t["name"]))))]
            self.class_of[t["nodeId"]] = c
            g.add((c, RDF.type, OWL.Class))
            g.add((c, RDFS.label, Literal(t["name"])))
            desc = t.get("description") or t.get("schemaDescription")
            if desc:
                g.add((c, RDFS.comment, Literal(desc)))
            self.provenance(g, c, t["nodeId"], "AWS::CONTEXT::TABLE", t["curation"], source=t["source"],
                            location=t.get("location") or t.get("tableArn"),
                            sourceName=f"{t['database']}.{t['name']}" if t.get("database") else t["name"])
            for col in t["columns"]:
                p = ns[unique(camel(join_names(pascal(singular(self.base(t["name"]))), pascal(col["name"]))))]
                if col.get("nodeId"):
                    self.prop_of[col["nodeId"]] = p
                g.add((p, RDF.type, OWL.DatatypeProperty))
                g.add((p, RDFS.label, Literal(col["name"])))
                g.add((p, RDFS.domain, c))
                g.add((p, RDFS.range, xsd(col.get("dataType") or col.get("sourceType"))))
                if col.get("description"):
                    g.add((p, RDFS.comment, Literal(col["description"])))
                self.provenance(g, p, col.get("nodeId"), "AWS::CONTEXT::COLUMN" if col.get("nodeId") else None,
                                col.get("curation"), dataType=col.get("dataType"), inContext=col.get("inContext"),
                                identifier=True if col["name"] in t["key"] else None)
        # joins -> object properties
        col_table = {c["nodeId"]: t["nodeId"] for t in self.s["tables"] for c in t["columns"] if c.get("nodeId")}
        names = {t["nodeId"]: t["name"] for t in self.s["tables"]}
        for j in self.s["joins"]:
            ft = col_table.get(j["from"], j["from"])
            tt = col_table.get(j["to"], j["to"])
            if ft not in self.class_of or tt not in self.class_of:
                continue
            via = j.get("fromColumn") or "joins"
            local = camel(re.sub(r"_?id$", "", via, flags=re.I) or via)
            p = ns[unique(camel(singular(self.base(names[ft]))) + pascal(local))]
            g.add((p, RDF.type, OWL.ObjectProperty))
            g.add((p, RDFS.label, Literal(f"{via} joins to {names[tt]}" + (f".{j['toColumn']}" if j.get("toColumn")
                                                                            else ""))))
            g.add((p, RDFS.domain, self.class_of[ft]))
            g.add((p, RDFS.range, self.class_of[tt]))
            g.add((p, RDFS.comment, Literal(
                f"{names[ft]}.{via} holds the key of {names[tt]}" + (f" ({j['toColumn']})." if j.get("toColumn") else
                                                                    ".") + f" AWS Context edge {j['type']}.")))
            self.provenance(g, p, None, j["type"], j["curation"], fromNode=j["from"], toNode=j["to"])
        # Term hierarchy and grounding use distinct RDF predicates.
        class_relations = {edge_type: RDFS.subClassOf for edge_type in SUBCLASS_EDGES}
        class_relations.update({"AWS::CONTEXT::SAME_AS": OWL.equivalentClass, "AWS::CONTEXT::BROADER": RDFS.subClassOf})
        for e in self.s["edges"]:
            a, b = e["from"], e["to"]
            if e["type"] == "MAPPED_TO":
                source = self.class_of.get(a) or self.prop_of.get(a)
                iri = ontology_iri(b)
                target = self.class_of.get(b) or self.prop_of.get(b) or (URIRef(iri) if iri else Literal(b))
                if source is not None:
                    g.add((source, CX.mappedTo, target))
            elif a in self.class_of and b in self.class_of and e["type"] not in ("AWS::CONTEXT::DECLARED_JOINS_TO",):
                rel = class_relations.get(e["type"], SKOS.related)
                g.add((self.class_of[a], rel, self.class_of[b]))
            elif a in self.prop_of and b in self.class_of:
                g.add((self.prop_of[a], SKOS.related, self.class_of[b]))
        # rules -> SHACL shapes on their class
        for r in self.s["rules"]:
            shape = ns[unique(pascal(r["name"]) + "Rule")]
            g.add((shape, RDF.type, SH.NodeShape))
            g.add((shape, RDFS.label, Literal(r["name"])))
            if r.get("text"):
                g.add((shape, RDFS.comment, Literal(r["text"])))
                g.add((shape, SH.message, Literal(r["text"])))
            for link in r["links"]:
                other = link.get("to") or link.get("from")
                if other in self.class_of:
                    g.add((shape, SH.targetClass, self.class_of[other]))
            if r["type"].endswith("VALID_SQL") and r.get("text"):
                g.add((shape, CX.expression, Literal(r["text"])))
            self.provenance(g, shape, r["nodeId"], r["type"], r["curation"])
        return g

    def write(self, path: Path) -> dict:
        g = self.build()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        g.serialize(destination=str(path), format="turtle")
        report = check(path)
        return {"path": str(path), **report}


def check(path: Path) -> dict:
    """Check a Turtle file against Context's documented rules and limits."""
    path = Path(path)
    data = path.read_bytes()
    g = Graph()
    g.parse(data=data.decode("utf-8"), format="turtle")
    classes = set(g.subjects(RDF.type, OWL.Class)) | set(g.subjects(RDF.type, RDFS.Class))
    props = set(g.subjects(RDF.type, OWL.DatatypeProperty)) | set(g.subjects(RDF.type, OWL.ObjectProperty))
    problems, warnings = [], []
    if not classes:
        problems.append("no class declared")
    if list(g.triples((None, OWL.imports, None))):
        problems.append("uses owl:imports")
    no_domain = [p for p in props if not (set(g.objects(p, RDFS.domain)) | set(g.objects(p, SCHEMA.domainIncludes)))]
    if no_domain:
        problems.append(f"{len(no_domain)} propert(ies) without a domain")
    per_class: dict = {}
    for p in props:
        for c in g.objects(p, RDFS.domain):
            per_class[c] = per_class.get(c, 0) + 1
    worst = max(per_class.values(), default=0)
    long_iris = [str(x) for x in set(g.all_nodes()) if isinstance(x, URIRef) and len(str(x)) > LIMITS["iriLength"]]
    figures = {"bytes": len(data), "classes": len(classes), "properties": len(props), "triples": len(g),
               "maxPropertiesPerClass": worst}
    for k, lim in (("bytes", "bytes"), ("classes", "classes"), ("properties", "properties"), ("triples", "triples"),
                   ("maxPropertiesPerClass", "propertiesPerClass")):
        if figures[k] > LIMITS[lim]:
            problems.append(f"{k} {figures[k]} > limit {LIMITS[lim]}")
    if long_iris:
        problems.append(f"{len(long_iris)} IRI(s) longer than {LIMITS['iriLength']} characters")
    for k, lim in (("bytes", "bytes"), ("classes", "classes"), ("properties", "properties"),
                   ("maxPropertiesPerClass", "propertiesPerClass")):
        if figures[k] > KB_LIMITS[lim]:
            warnings.append(f"over the knowledge-base mapping limit for {k} ({figures[k]} > {KB_LIMITS[lim]}): "
                            "Context accepts it with a MAPPING_LIMITS_EXCEEDED warning")
    return {"figures": figures, "problems": problems, "warnings": warnings, "ok": not problems}


def read(path: Path) -> dict:
    """Re-read an exported Turtle file: classes and properties with the Context node ids they carry."""
    g = Graph()
    g.parse(str(path), format="turtle")
    out = {"classes": [], "properties": [], "shapes": []}
    for c in sorted(set(g.subjects(RDF.type, OWL.Class)), key=str):
        out["classes"].append({"iri": str(c), "label": str(g.value(c, RDFS.label) or ""),
                               "nodeId": str(g.value(c, CX.nodeId) or "") or None,
                               "nodeType": str(g.value(c, CX.nodeType) or "") or None,
                               "curation": str(g.value(c, CX.curation) or "") or None})
    for kind in (OWL.DatatypeProperty, OWL.ObjectProperty):
        for p in sorted(set(g.subjects(RDF.type, kind)), key=str):
            out["properties"].append({"iri": str(p), "kind": "datatype" if kind == OWL.DatatypeProperty else "object",
                                      "label": str(g.value(p, RDFS.label) or ""),
                                      "domain": str(g.value(p, RDFS.domain) or ""),
                                      "range": str(g.value(p, RDFS.range) or ""),
                                      "nodeId": str(g.value(p, CX.nodeId) or "") or None})
    for s in sorted(set(g.subjects(RDF.type, SH.NodeShape)), key=str):
        out["shapes"].append({"iri": str(s), "nodeId": str(g.value(s, CX.nodeId) or "") or None,
                              "targets": sorted(str(x) for x in g.objects(s, SH.targetClass))})
    return out

