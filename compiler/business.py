"""Checked source-review questions and business definitions over a pinned snapshot.

Overlays record meanings/questions and optional checked snapshot calculations.
The source reader remains the evidence; an origin is never business approval.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import quote, urlparse

from . import blind, review_views, source_schema
from . import change as change_mod
from .spec import read_document

FORMAT = "sudograph-business-overlay/v5"
BOUND_FORMAT = "sudograph-business-overlay/v4"
REGISTRY = "sudograph-business-registry/v2"
OLD_REGISTRY = "sudograph-business-registry/v1"
OVERLAY_REQUIRED = {"format", "namespace", "baseline", "definitions"}
OVERLAY_OPTIONAL = {"documents", "views", "translations", "calculations", "default_view"}
DEFINITION_REQUIRED = {
    "concept", "category", "label", "statement", "origin", "contributor", "targets", "version",
}
DEFINITION_OPTIONAL = {"evidence", "applies_to", "grain", "scope", "purpose", "verification",
                       "calculation_refs"}
ROLES = {"business", "source_review", "source_evidence", "implementation_note"}
CATEGORIES = {"meaning", "metric", "rule", "issue"}
ORIGINS = ("provided", "inferred")
CONTRIBUTORS = {"provided": ("source", "business_user"), "inferred": ("model",)}


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf8")
    ).hexdigest()


def mapping(value, allowed, required, where):
    if not isinstance(value, dict) or set(value) - set(allowed) or set(required) - set(value):
        raise ValueError(f"{where}: requires {sorted(required)}; allowed keys: {sorted(allowed)}")
    return value


def text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: provide non-empty text")
    return value


def source_nodes(model):
    return {
        n["id"]: n
        for src in model["sources"]
        for obj in src["objects"]
        for n in [obj, *obj["fields"]]
    }


def _source_record_text(model, field, offset, pages, where):
    if field.get("kind") != "schema_field" or type(offset) is not int or offset < 0:
        raise ValueError(
            f"{where}.evidence: source_record needs a source field and a nonnegative offset"
        )
    object_id = field["parent"]
    page_key = (object_id, offset // 100 * 100)
    if page_key not in pages:
        from .context import Reader  # noqa: PLC0415

        pages[page_key] = Reader({"source_schema": model, "projection": {
            "mode": "source_projection"}}).page(object_id, offset=page_key[1], limit=100)
    page = pages[page_key]
    index = offset - page["offset"]
    if index >= len(page["rows"]):
        raise ValueError(f"{where}.evidence: source_record offset is outside the pinned snapshot")
    return page["rows"][index][page["columns"].index(field["column"])]


def identity_key(namespace, concept):
    return digest([namespace, unicodedata.normalize("NFKC", concept).strip().casefold()])


def reservations(previous):
    """Read operator-owned reservations, including retired definitions."""
    if not previous:
        return {}
    if previous.get("format") not in {REGISTRY, OLD_REGISTRY}:
        raise ValueError("unsupported business identity registry")
    result = {}
    for identity, entry in previous.get("definitions", {}).items():
        anchor = entry.get("identity")
        if anchor is None:
            if previous["format"] == OLD_REGISTRY:
                continue
            raise ValueError("business registry is missing an identity reservation")
        mapping(anchor, {"namespace", "concept", "legacy_targets"},
                {"namespace", "concept"}, "identity reservation")
        namespace = text(anchor["namespace"], "identity namespace")
        concept = text(anchor["concept"], "identity concept")
        key = identity_key(namespace, concept)
        signature = key
        if "legacy_targets" in anchor:
            targets = anchor["legacy_targets"]
            if (not isinstance(targets, list) or any(not isinstance(t, str) for t in targets)
                    or targets != sorted(set(targets))):
                raise ValueError("invalid legacy identity reservation")
            signature = digest([namespace, unicodedata.normalize("NFKC", concept)
                                .strip().casefold(), targets])
        if identity != "sg-business/" + quote(namespace, safe="") + "/" + signature:
            raise ValueError("business identity differs from its compiler-owned reservation")
        if key in result and result[key][0] != identity:
            raise ValueError("duplicate concept identity reservations; explicit migration required")
        result[key] = (identity, anchor)
    return result


def _compile_document(doc, model, *, previous=None, _history=False):
    mapping(
        doc,
        OVERLAY_REQUIRED | OVERLAY_OPTIONAL,
        OVERLAY_REQUIRED,
        "business overlay",
    )
    legacy = _history and doc["format"] == "sudograph-business-overlay/v3"
    independent = doc["format"] == FORMAT
    if doc["format"] not in {FORMAT, BOUND_FORMAT} and not legacy:
        raise ValueError(f"business overlay: use format: {FORMAT}")
    namespace = text(doc["namespace"], "namespace")
    mapping(doc["baseline"], {"manifest", "sha256"}, {"manifest", "sha256"}, "baseline pin")
    source_schema.validate(model)
    nodes = source_nodes(model)
    documents = doc.get("documents", {})
    if not isinstance(documents, dict):
        raise ValueError("documents: use a mapping of supplied evidence")
    for key, document in documents.items():
        mapping(document, {"uri", "text", "sha256"}, {"uri", "text", "sha256"}, f"document {key}")
        if urlparse(text(document["uri"], f"document {key}.uri")).scheme != "https":
            raise ValueError(f"document {key}: cite an HTTPS source")
        raw = text(document["text"], f"document {key}.text")
        if hashlib.sha256(raw.encode("utf8")).hexdigest() != document["sha256"]:
            raise ValueError(f"document {key}: evidence text differs from its SHA-256")
    reserved = reservations(previous)
    if independent and previous and previous.get("format") == OLD_REGISTRY:
        raise ValueError("upgrade the registry using its existing v4 model before changing to v5")
    definitions, keys, seen, identities = {}, {}, set(), {}
    jobs = doc.get("calculations", {})
    if not isinstance(jobs, dict):
        raise ValueError("calculations: use a mapping of named jobs")
    evidence_pages = {}
    if not isinstance(doc["definitions"], dict) or not doc["definitions"]:
        raise ValueError("definitions: declare at least one canonical definition")
    for key, item in doc["definitions"].items():
        where = f"definition {key}"
        required = set(DEFINITION_REQUIRED)
        if not legacy:
            required.add("role")
        mapping(
            item, required | (DEFINITION_OPTIONAL - {"purpose", "verification"})
            | (set() if legacy else {"purpose", "verification"}),
            required, where,
        )
        role = "business" if legacy else item["role"]
        if role not in ROLES:
            raise ValueError(
                f"{where}.role: use business, source_review, source_evidence or "
                "implementation_note; data questions belong in phase-one source_review; "
                "business proposals need a purpose"
            )
        if not isinstance(item["category"], str) or item["category"] not in CATEGORIES:
            raise ValueError(f"{where}.category: use meaning, metric, rule or issue")
        for name in ("concept", "label", "statement"):
            text(item[name], f"{where}.{name}")
        if role == "source_review":
            if item["category"] != "issue":
                raise ValueError(
                    f"{where}: source_review requires category: issue, not a business policy"
                )
            text(item.get("verification"), f"{where}.verification")
        elif "verification" in item:
            raise ValueError(f"{where}: verification belongs to a phase-one source_review question")
        if item["origin"] not in ORIGINS:
            raise ValueError(
                f"{where}.origin: use provided with evidence, or inferred for model deduction"
            )
        contributors = CONTRIBUTORS[item["origin"]]
        if item["contributor"] not in contributors:
            raise ValueError(
                f"{where}.contributor: {item['origin']} requires one of {contributors}; "
                "keep source material, business-user input and model deduction distinct"
            )
        if role == "source_evidence" and (
            item["origin"] != "provided" or item["contributor"] != "source"
            or item["category"] != "meaning"
        ):
            raise ValueError(f"{where}: source_evidence requires a provided source observation")
        if not legacy and role == "business" and item["category"] in {"meaning", "metric"}:
            purpose = mapping(
                item.get("purpose"), {"stakeholder", "decision"},
                {"stakeholder", "decision"}, f"{where}.purpose",
            )
            for name in ("stakeholder", "decision"):
                text(purpose[name], f"{where}.purpose.{name}")
        elif "purpose" in item:
            raise ValueError(
                f"{where}: purpose belongs to business meanings/metrics; "
                "attach rules, questions and supporting notes through applies_to"
            )
        if role != "business" and item["category"] == "metric":
            raise ValueError(f"{where}: a metric must have a business purpose")
        if "calculation_refs" in item:
            references = item["calculation_refs"]
            if role != "business" or not isinstance(references, list) or not references:
                raise ValueError(
                    f"{where}.calculation_refs: use a nonempty list on a business definition"
                )
            seen_refs = set()
            for ref in references:
                mapping(ref, {"job", "node"}, {"job", "node"}, f"{where}.calculation_refs")
                job = text(ref["job"], f"{where}.calculation_refs.job")
                node = text(ref["node"], f"{where}.calculation_refs.node")
                declared = jobs.get(job)
                spec = declared.get("spec") if isinstance(declared, dict) else None
                if not isinstance(spec, dict) or not any(
                    isinstance(group, dict) and node in group
                    for group in (spec.get("nodes"), declared.get("imports"))
                ):
                    raise ValueError(
                        f"{where}.calculation_refs: unknown calculation node {job!r}/{node!r}"
                    )
                if (job, node) in seen_refs:
                    raise ValueError(f"{where}.calculation_refs: duplicate calculation node")
                seen_refs.add((job, node))
        if type(item["version"]) is not int or item["version"] < 1:
            raise ValueError(
                f"{where}.version: use a positive integer and increment it when edited"
            )
        targets = item["targets"]
        if (
            not isinstance(targets, list)
            or (not targets and (not independent or role != "business"))
            or any(not isinstance(v, str) for v in targets)
        ):
            raise ValueError(
                f"{where}.targets: reference source object/field IDs; "
                "v5 business concepts may use [] while awaiting a source binding"
            )
        if len(set(targets)) != len(targets) or set(targets) - nodes.keys():
            raise ValueError(
                f"{where}.targets: unknown or duplicate source ID; discover source_schema IDs"
            )
        if item["category"] == "metric":
            grain = item.get("grain", [] if independent and not targets else None)
            if (
                not isinstance(grain, list) or (not grain and bool(targets))
                or any(not isinstance(v, str) for v in grain)
                or len(set(grain)) != len(grain)
                or any(v not in targets or nodes[v].get("kind") != "schema_field" for v in grain)
            ):
                raise ValueError(
                    f"{where}.grain: metric definitions require source-field IDs in targets"
                )
            text(item.get("scope"), f"{where}.scope")
        elif "grain" in item or "scope" in item:
            raise ValueError(f"{where}: grain and scope belong to metric definitions")
        concept = unicodedata.normalize("NFKC", item["concept"]).strip().casefold()
        key_signature = identity_key(namespace, concept)
        signature = key_signature if independent else digest([namespace, concept, sorted(targets)])
        identity = "sg-business/" + quote(namespace, safe="") + "/" + signature
        anchor = {"namespace": namespace, "concept": concept}
        if not independent:
            anchor["legacy_targets"] = sorted(targets)
        elif key_signature in reserved:
            identity, anchor = reserved[key_signature]
        if signature in seen:
            raise ValueError(
                f"{where}: duplicate concept; reuse its definition in views"
            )
        seen.add(signature)
        identities[identity] = anchor
        evidence = item.get("evidence", [])
        if not isinstance(evidence, list) or (item["origin"] == "provided" and not evidence):
            raise ValueError(
                f"{where}.evidence: provided claims need a supplied document or source SQL quote"
            )
        if item["contributor"] == "business_user" and not any(
            isinstance(e, dict) and e.get("kind") == "document" for e in evidence
        ):
            raise ValueError(f"{where}: business-user input requires a supplied document quote")
        for citation in evidence:
            is_record = isinstance(citation, dict) and citation.get("kind") == "source_record"
            fields = {"kind", "ref", "quote"} | ({"offset"} if is_record else set())
            mapping(
                citation, fields, fields, f"{where}.evidence"
            )
            excerpt = text(citation["quote"], f"{where}.evidence.quote")
            ref = text(citation["ref"], f"{where}.evidence.ref")
            if citation["kind"] == "source_sql":
                obj = nodes.get(ref, {})
                original = obj.get("definition")
            elif citation["kind"] == "document":
                original = documents.get(ref, {}).get("text")
            elif is_record:
                original = _source_record_text(model, nodes.get(ref, {}), citation["offset"],
                                               evidence_pages, where)
            else:
                raise ValueError(f"{where}.evidence: use source_sql, source_record or document")
            if not isinstance(original, str) or excerpt not in original:
                raise ValueError(
                    f"{where}.evidence: quote is absent from its cited source; "
                    f"inspect {citation['kind']} reference {citation['ref']!r}. "
                    "Source field references belong in targets; an evidence quote "
                    "must occur verbatim in the referenced source text"
                )
        definitions[identity] = {
            "id": identity,
            "key": key,
            "kind": "business_definition",
            **item,
            "review_status": "unreviewed",
            **({"binding_status": "referenced" if targets else "unbound"} if independent else {}),
            **({"grain": grain} if independent and item["category"] == "metric" else {}),
        }
        keys[key] = identity
    for definition in definitions.values():
        refs = definition.get("applies_to", [])
        if (
            not isinstance(refs, list)
            or any(not isinstance(v, str) for v in refs)
            or len(set(refs)) != len(refs) or set(refs) - keys.keys()
            or definition["key"] in refs
        ):
            raise ValueError(
                f"definition {definition['key']}.applies_to: reference other canonical definitions"
            )
        if (definition["category"] == "rule" or (
            not legacy and definition["role"] == "business" and definition["category"] == "issue"
        )) and (
            not refs or any(
                (not legacy and definitions[keys[k]]["role"] != "business")
                or definitions[keys[k]]["category"] not in {"meaning", "metric"} for k in refs
            )
        ):
            raise ValueError(
                f"definition {definition['key']}: a rule or question must apply to a "
                "named business "
                "meaning or metric; source fields alone do not establish its business purpose"
            )
        if not legacy and definition["role"] == "source_review" and refs:
            raise ValueError(
                f"definition {definition['key']}: source_review references source targets only; "
                "phase one must not depend on phase-two business definitions"
            )
        if (
            not legacy and definition["role"] in {"source_evidence", "implementation_note"}
            and not refs
        ):
            raise ValueError(
                f"definition {definition['key']}: attach supporting evidence/notes through "
                "applies_to; do not place them in the business view"
            )
        if not legacy and definition["role"] == "business" and any(
            definitions[keys[k]]["role"] != "business" for k in refs
        ):
            raise ValueError(
                f"definition {definition['key']}: business dependencies must reference business "
                "subjects; attach evidence/notes to the subject in their own applies_to"
            )
        definition["applies_to"] = [keys[k] for k in refs]
    visiting, visited, dependency_path = set(), set(), []

    def dependencies(identity):
        if identity in visiting:
            cycle = [*dependency_path[dependency_path.index(identity):], identity]
            names = " -> ".join(definitions[key]["key"] for key in cycle)
            raise ValueError(
                f"business dependencies contain a cycle: {names}; "
                "correct applies_to in these definitions. Rules and questions "
                "apply to their business subject, not the reverse"
            )
        if identity in visited:
            return
        visiting.add(identity)
        dependency_path.append(identity)
        for target in definitions[identity]["applies_to"]:
            dependencies(target)
        visiting.remove(identity)
        dependency_path.pop()
        visited.add(identity)

    for identity in definitions:
        dependencies(identity)
    dependents = {identity: [] for identity in definitions}
    for identity, definition in definitions.items():
        for target in definition["applies_to"]:
            dependents[target].append(identity)
    views = {}
    review_ids = [i for i, n in definitions.items() if n.get("role") == "source_review"]
    authored_views = doc.get("views", {})
    if not isinstance(authored_views, dict):
        raise ValueError("views: use an optional mapping of custom review selections")
    automatic = not authored_views and not legacy
    selections = review_views.defaults(definitions) if automatic else authored_views
    used = set(review_ids)
    for key, item in selections.items():
        mapping(item, {"label", "definitions"} | (
            {"selection_kind", "subject"} if automatic else set()
        ), {"label", "definitions"}, f"view {key}")
        text(item["label"], f"view {key}.label")
        refs = item["definitions"]
        if not isinstance(refs, list) or not refs or any(not isinstance(v, str) for v in refs):
            raise ValueError(f"view {key}: use a non-empty list of canonical definition keys")
        if len(set(refs)) != len(refs) or set(refs) - keys.keys():
            raise ValueError(
                f"view {key}: duplicate or unknown definition; reference an existing key"
            )
        ids = [keys[k] for k in refs]
        if not legacy and any(definitions[i]["role"] != "business" for i in ids):
            raise ValueError(
                f"view {key}: source_review belongs in phase one; "
                "evidence/notes belong in details; "
                "reference business definitions with a stakeholder and decision purpose"
            )
        # A view reuses dependencies by identity. A rule cannot be shown with its
        # business purpose silently omitted, and no extra definition is copied.
        for identity in ids:
            ids.extend(v for v in definitions[identity]["applies_to"] if v not in ids)
        if automatic:
            ids.sort()
        if len(ids) > review_views.MAX_DEFINITIONS:
            raise ValueError(
                f"view {key}: {len(ids)} business definitions exceed the "
                f"{review_views.MAX_DEFINITIONS} definition canvas limit; "
                "declare smaller custom selections; dependencies cannot be silently omitted"
            )
        used.update(ids)
        # Supporting evidence is attached by reference, outside the business
        # canvas. Include nested notes without copying or changing identities.
        attached, supporting_ids = list(ids), set()
        for identity in attached:
            for dependent in dependents[identity]:
                if (
                    not legacy
                    and definitions[dependent]["role"] in {"source_evidence", "implementation_note"}
                    and dependent not in supporting_ids
                ):
                    supporting_ids.add(dependent)
                    attached.append(dependent)
        supporting = sorted(supporting_ids)
        used.update(supporting)
        targets = sorted(
            {target for identity in ids for target in definitions[identity]["targets"]}
        )
        edges = [
            {
                "id": "sg-relation/" + digest([identity, target, "business_evidence"]),
                "from": target,
                "to": identity,
                "rel": "business_evidence",
                "origin": definitions[identity]["origin"],
                "contributor": definitions[identity]["contributor"],
                "review_status": definitions[identity]["review_status"],
            }
            for identity in ids
            for target in definitions[identity]["targets"]
        ]
        edges.extend(
            {
                "id": "sg-relation/" + digest([identity, target, "business_applies_to"]),
                "from": identity,
                "to": target,
                "rel": "business_applies_to",
                "origin": definitions[identity]["origin"],
                "contributor": definitions[identity]["contributor"],
                "review_status": definitions[identity]["review_status"],
            }
            for identity in ids for target in definitions[identity]["applies_to"]
        )
        if automatic:
            edges.sort(key=lambda edge: edge["id"])
        views[key] = {
            "label": item["label"],
            "definitions": ids,
            "supporting": supporting,
            "targets": targets,
            "edges": edges,
            **({"selection_kind": item["selection_kind"], "subject": item["subject"]}
               if automatic else {}),
        }
    if used != set(definitions):
        raise ValueError(
            "definitions: unreferenced definitions; use a business view or attach "
            "supporting evidence to a visible business subject"
        )
    default_view = doc.get("default_view")
    if "default_view" in doc and text(default_view, "default_view") not in views:
        raise ValueError("default_view: select a checked business view")
    translations = doc.get("translations", {})
    if not isinstance(translations, dict) or set(translations) - {"en", "zh"}:
        raise ValueError("translations: use the supported en/zh catalogues")
    vocabulary = {item[name] for item in definitions.values() for name in ("label", "statement")}
    vocabulary.update(item["scope"] for item in definitions.values() if "scope" in item)
    vocabulary.update(
        item["verification"] for item in definitions.values() if "verification" in item
    )
    vocabulary.update(
        value for item in definitions.values() for value in item.get("purpose", {}).values()
    )
    vocabulary.update(v["label"] for v in views.values())
    for language, terms in translations.items():
        if (
            not isinstance(terms, dict)
            or set(terms) - vocabulary
            or any(not isinstance(v, str) for v in terms.values())
        ):
            raise ValueError(
                f"translations.{language}: translate overlay text only, "
                "without changing source labels"
            )
    return {
        "format": doc["format"],
        "document": doc,
        "definitions": definitions,
        "views": views,
        "navigation": {
            "algorithm": review_views.ALGORITHM,
            "mode": "derived" if automatic else "custom",
            "default": (
                "business:" + default_view if default_view else
                "business:" + next(k for k, v in views.items()
                                   if v.get("selection_kind") == "subject")
                if automatic and views else "schema:review" if review_ids else "schema"
            ),
        },
        **({"source_review": {
            "definitions": review_ids,
            "edges": [
                {
                    "id": "sg-relation/" + digest([identity, target, "source_review_target"]),
                    "from": target, "to": identity, "rel": "source_review_target",
                    "origin": definitions[identity]["origin"],
                    "contributor": definitions[identity]["contributor"],
                    "review_status": "unreviewed",
                }
                for identity in review_ids for target in definitions[identity]["targets"]
            ],
        }} if review_ids else {}),
        "source_digest": digest(model),
        **({"identities": identities} if independent else {}),
    }


def compile_document(doc, model, *, previous=None, _history=False, change=None):
    """Preserve untraced definition-only overlays. Never downgrade a traced model."""
    compiled = _compile_document(doc, model, previous=previous, _history=_history)
    if change is None and "calculations" not in doc and not (previous or {}).get("compilations"):
        return compiled
    record = change_mod.resolve(doc, change, previous)
    return {**compiled, "compilation": change_mod.proof(doc, record)}


def build(doc, baseline, *, previous=None, change=None):
    if (
        baseline.get("projection", {}).get("mode") != "source_projection"
        or not baseline["projection"].get("source_read_only")
        or baseline.get("business")
    ):
        raise ValueError("business overlay requires a separate read-only phase-one baseline")
    business = compile_document(doc, baseline["source_schema"], previous=previous, change=change)
    translations = {lang: dict(terms) for lang, terms in baseline.get("translations", {}).items()}
    for language, terms in doc.get("translations", {}).items():
        existing = translations.setdefault(language, {})
        if any(k in existing and existing[k] != v for k, v in terms.items()):
            raise ValueError("overlay translations must not change existing source labels")
        existing.update(terms)
    result = {
        **baseline,
        "projection": {**baseline["projection"], "mode": "business"},
        "translations": translations,
        "business": business,
        "challenge": blind.for_schema(baseline["source_schema"]),
    }
    if "calculations" in doc:
        from .calculation import attach  # noqa: PLC0415 -- shares the native engine

        result = attach(result)
    return result


def _validation_form(compiled):
    """Source-review references have no authored presentation order.

    JSON storage can sort document mapping keys and thus reorder the regenerated
    reference lists. Compare their complete contents without changing frozen
    products or treating duplicate/missing references as equivalent.
    """
    review = compiled.get("source_review")
    if not isinstance(review, dict) or any(
        not isinstance(review.get(key), list) for key in ("definitions", "edges")
    ):
        return compiled
    return {**compiled, "source_review": {
        **review,
        "definitions": sorted(review["definitions"], key=digest),
        "edges": sorted(review["edges"], key=digest),
    }}


def validate(model):
    business = model["business"]
    if model["projection"]["mode"] != "business":
        raise ValueError("business definitions cannot be added to a phase-one export")
    identities = business.get("identities", {})
    previous = {"format": REGISTRY, "definitions": {
        identity: {"identity": anchor} for identity, anchor in identities.items()
    }}
    if "calculations" in business["document"] or "compilation" in business:
        change_mod.check_product(business["document"], business.get("compilation"))
    expected = _compile_document(business["document"], model["source_schema"], previous=previous)
    actual = {key: value for key, value in business.items() if key != "compilation"}
    if _validation_form(actual) != _validation_form(expected):
        raise ValueError(
            "business identities, evidence or view references changed; "
            "rebuild through compiler.business"
        )
    if model.get("challenge") != blind.for_schema(model["source_schema"]):
        raise ValueError(
            "source evaluation questions changed or disappeared; rebuild with compiler"
        )
    from .calculation import validate as validate_calculations  # noqa: PLC0415

    validate_calculations(model)


def registry(model, previous, *, change=None):
    from .calculation_lineage import preserve  # noqa: PLC0415

    lineage = preserve(previous, model["business"])
    definitions = model["business"]["definitions"]
    reserved = reservations(previous)
    entries = dict(previous.get("definitions", {}))
    document = model["business"]["document"]
    for identity, item in definitions.items():
        anchor = model["business"].get("identities", {}).get(identity, {
            "namespace": document["namespace"],
            "concept": unicodedata.normalize("NFKC", item["concept"]).strip().casefold(),
            "legacy_targets": sorted(item["targets"]),
        })
        key = identity_key(anchor["namespace"], anchor["concept"])
        if key in reserved and reserved[key][0] != identity:
            raise ValueError(
                f"definition {item['key']}: concept already has an identity; "
                "compile with the canonical registry and use v5 for binding changes"
            )
        reserved[key] = (identity, anchor)
        content = digest({k: v for k, v in item.items()
                          if k not in {"key", "version", "binding_status"}})
        old = entries.get(identity)
        if old and (
            item["version"] < old["version"]
            or (item["version"] == old["version"] and content != old["content_digest"])
        ):
            raise ValueError(
                f"definition {item['key']}: content changed without a new version; "
                "keep the ID and increment version"
            )
        entries[identity] = {"version": item["version"], "content_digest": content,
                             "identity": anchor}
    if any("identity" not in entry for entry in entries.values()):
        raise ValueError("replay canonical model history to migrate retired registry entries")
    if "compilation" not in model["business"] and not previous.get("compilations"):
        return {"format": REGISTRY, "definitions": entries}
    record = change_mod.resolve(document, change, previous)
    if model["business"].get("compilation") != change_mod.proof(document, record):
        change_mod.refuse("Registry provenance differs from the compiled model")
    return {"format": REGISTRY, "definitions": entries,
            **({"lineage": lineage} if lineage else {}),
            "compilations": change_mod.retain(previous, document, change)}


def load(path, *, registry_path=None, change=None):
    # The baseline checker is the established file/contract authority; reuse it
    # instead of introducing a second implementation of frozen snapshot checks.
    from tools.check_baselines import bundle, check  # noqa: PLC0415
    from tools.check_baselines import digest as file_digest  # noqa: PLC0415

    path = Path(path)
    doc = read_document(str(path))
    mapping(
        doc,
        OVERLAY_REQUIRED | OVERLAY_OPTIONAL,
        {"format", "namespace", "baseline", "definitions"},
        "business overlay",
    )
    pin = mapping(doc["baseline"], {"manifest", "sha256"}, {"manifest", "sha256"}, "baseline pin")
    manifest = (path.resolve().parent / pin["manifest"]).resolve()
    if file_digest(manifest) != pin["sha256"]:
        raise ValueError(
            "baseline manifest differs from the supplied pin; review the new source baseline first"
        )
    check(manifest)
    data = json.loads(manifest.read_text(encoding="utf8"))
    ledger = Path(registry_path or path.with_suffix(".registry.json"))
    previous = json.loads(ledger.read_text(encoding="utf8")) if ledger.exists() else {}
    return build(doc, bundle(manifest.parent / data["artifact"]), previous=previous, change=change)


def write(path, data):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.resolve().parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    from . import app  # noqa: PLC0415 — renderer validates through this module

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--app", help="write the shared graph HTML")
    target.add_argument(
        "--check-app", help="verify a saved export against the pinned source and definitions"
    )
    parser.add_argument("--lang", choices=app.languages(), default="zh")
    parser.add_argument("--pack-html", action="store_true")
    parser.add_argument(
        "--registry",
        help="operator's canonical identity/version registry; defaults beside the overlay",
    )
    parser.add_argument(
        "--change", help="JSON file containing intent and input_refs for a new compilation; "
        "unchanged YAML can reuse its existing registry record",
    )
    args = parser.parse_args(argv)
    if args.pack_html and not args.app:
        parser.error("--pack-html requires --app")
    try:
        change = (json.loads(Path(args.change).read_text(encoding="utf8"))
                  if args.change else None)
        model = load(args.spec, registry_path=args.registry, change=change)
        path = Path(args.registry or str(Path(args.spec).with_suffix(".registry.json")))
        previous = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
        checked = registry(model, previous, change=change)
        if args.check_app:
            from .html_export import model as read_model  # noqa: PLC0415

            saved = read_model(args.check_app)
            validate(saved)
            if {k: v for k, v in saved.items() if k != "ui"} != {
                k: v for k, v in model.items() if k != "ui"
            }:
                raise ValueError(
                    "saved export differs from the pinned source or definitions; regenerate"
                )
            if saved.get("ui", {}).get("language") != args.lang:
                raise ValueError("saved export language differs from --lang")
            app.check_export(args.check_app, model, language=args.lang)
        if args.app:
            rendered = app.render(model, language=args.lang, packed=args.pack_html)
            # Retain the explanation before publishing its derived graph. A
            # registry write failure must not leave a new unrecorded export.
            write(path, (json.dumps(checked, indent=2) + "\n").encode("utf8"))
            write(args.app, rendered.encode("utf8"))
        elif change is not None and not args.check_app:
            write(path, (json.dumps(checked, indent=2) + "\n").encode("utf8"))
        print(
            json.dumps(
                {
                    "format": model["business"]["format"],
                    "definitions": len(model["business"]["definitions"]),
                    "views": list(model["business"]["views"]),
                    "review_status": "unreviewed",
                }
            )
        )
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Business overlay refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
