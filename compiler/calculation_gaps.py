"""Private, revision-bound follow-ups for one checked business view."""

from __future__ import annotations

from collections import Counter, defaultdict

from . import calculation_lineage
from .model_contract import Refused

FORMAT = "sudograph-calculation-gaps/v1"


def capability():
    return {
        "format": FORMAT,
        "operation": "calculation_gaps",
        "required": ["revision", "context_digest", "view"],
        "scope": "Private authoring workspace. Select one business:<key> view.",
        "identity": ["job", "hook"],
        "example": "contract.write.document_schema.examples[1]",
        "guide": "contract.calculation_gaps",
        "context_read": {
            "id": "calculation_gaps",
            "required": ["revision", "context_digest", "view"],
        },
        "effects": "Null means unknown. Residual is result minus control.",
        "source_pointers": "Read field or object by id with the same revision and digest.",
        "meaning": (
            "Declared open questions, not approval or a sum of affected results. "
            "A source path does not prove a result is complete."
        ),
    }


def queries(model, revision, context_digest):
    overlay = model.get("business", {})
    return [
        {
            "operation": "calculation_gaps",
            "revision": revision,
            "context_digest": context_digest,
            "view": "business:" + key,
        }
        for key, view in sorted(overlay.get("views", {}).items())
        if any(overlay["definitions"][d].get("calculation_refs") for d in view["definitions"])
    ]


def _closure(starts, links):
    pending, seen = list(starts), set()
    while pending:
        key = pending.pop()
        if key not in seen:
            seen.add(key)
            pending.extend(links.get(key, ()))
    return seen


def _sources(direct, parents, edges, jobs):
    # A source for a sibling of the estimate is not evidence for the estimate.
    refs = set()
    for key in _closure(direct, parents):
        refs.update((obj, field) for kind, obj, field in edges[key] if kind == "source")
        job = jobs[key[0]]
        reason = job["spec"]["nodes"].get(key[1], {}).get("because")
        for binding in job["bindings"].values():
            if reason and binding["raw"] == reason:
                refs.add((binding["object"], ""))
    return [{"object": obj, **({"field": field} if field else {})} for obj, field in sorted(refs)]


def _effect(key, native, direct, results, *, hook, visible):
    job, node = key
    effect = {
        "job": job,
        "node": node,
        "relation": "direct" if key in direct else "transitive",
        "selected_result": key in results,
        "value": native["value"],
        "completeness": native["completeness"],
    }
    if key in direct and native.get("residual_to") == hook:
        against = native["plug_against"]
        # The difference and the result together disclose the comparison value.
        effect["residual"] = (
            {"value": native["residual"], "against": {"job": job, "node": against}}
            if (job, against) in visible
            else {"withheld": True}
        )
    return effect


def checklist(model, view):
    overlay = model.get("business")
    if not overlay or not isinstance(view, str):
        raise Refused("VIEW_UNKNOWN", "Expected a business view", "Use contract.calculation_gaps")
    # Preserve aliases during traversal: a local question may target an import.
    roots, edges = calculation_lineage.selection(overlay, view, keep_aliases=True)
    results = {key for keys in roots.values() for key in keys}
    jobs = overlay["document"].get("calculations", {})
    parents, children = defaultdict(set), defaultdict(set)
    for key, inputs in edges.items():
        for edge in inputs:
            if edge[0] == "node":
                parents[key].add(edge[1:])
                children[edge[1:]].add(key)

    visible_jobs = sorted({job for job, _ in edges})
    native = {
        (job, node["id"]): node
        for job in visible_jobs
        for node in model["execution"]["jobs"][job]["views"]["|"]["nodes"]
        if node["kind"] == "derived" and (job, node["id"]) in edges
    }
    items = []
    for job in visible_jobs:
        for hook, question in sorted(jobs[job]["spec"].get("hooks", {}).items()):
            direct = {(job, name) for name in question["affects"]} & edges.keys()
            if not direct:
                continue
            affected = _closure(direct, children)
            detail = question.get("follow_up", {})
            items.append(
                {
                    "job": job,
                    "hook": hook,
                    "label": question.get("label", hook),
                    "kind": detail.get("kind", "unspecified"),
                    "owner": question.get("owner"),
                    "required_material": detail.get("required_material"),
                    "next_action": detail.get("required_material") or question["resolve_when"],
                    "resolve_when": question["resolve_when"],
                    "source_pointers": _sources(direct, parents, edges, jobs),
                    "effects": [
                        _effect(key, native[key], direct, results, hook=hook, visible=edges)
                        for key in sorted(affected)
                        if key in direct
                        or key in results
                        or key[1] in jobs[key[0]]["spec"]["nodes"]
                    ],
                }
            )
    return {
        "format": FORMAT,
        "view": view,
        "summary": {
            "open_hooks": len(items),
            "unassigned": sum(not item["owner"] for item in items),
            "by_kind": dict(sorted(Counter(item["kind"] for item in items).items())),
        },
        "items": items,
    }
