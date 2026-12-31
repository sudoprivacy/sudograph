"""Private, revision-bound follow-ups for independently scoped business views."""

from __future__ import annotations

from collections import Counter, defaultdict

from . import calculation_lineage, calculation_questions
from .model_contract import Refused

FORMAT = "sudograph-calculation-gaps/v1"
BATCH_FORMAT = "sudograph-calculation-gaps-batch/v1"
MAX_VIEWS = 32


def capability():
    return {
        "format": FORMAT,
        "operation": "calculation_gaps",
        "required": ["revision", "context_digest", "view"],
        "scope": "Private authoring workspace. Select one business:<key> view.",
        "batch": {
            "format": BATCH_FORMAT,
            "operation": "calculation_gaps_batch",
            "context_read_id": "calculation_gaps_batch",
            "required": ["revision", "context_digest", "views"],
            "views": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_VIEWS,
                "uniqueItems": True,
                "items": {"type": "string", "pattern": "^business:.+"},
            },
            "scope": (
                "Select explicit views from queries at one pin. The host must authorize the "
                "actor, project and each view before reading and before releasing results. "
                "One history check per call. Any failure rejects all."
            ),
            "result": (
                "Keep the shared revision, context_digest and history with reports in request "
                "order. Each report has its own view, summary and items. Counts can overlap."
            ),
        },
        "readiness": {
            "meaning": (
                "dispatch_ready counts hooks with owner, category and material recorded. "
                "Check recipients and wording before assigning. No dispatch or approval occurs."
            ),
            "blockers": {
                "unassigned": "Record the responsible person or role in owner.",
                "unclassified": "Choose the verified follow_up.kind.",
                "missing_material": "Specify follow_up.required_material with the category.",
            },
            "action_uses": (
                "Count matching next_action text within this view, ignoring case and whitespace "
                "differences. Review repeated instructions. Repetition alone never blocks."
            ),
        },
        "identity": ["job", "hook"],
        "follow_up": calculation_questions.capability(),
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


def requested_views(views):
    if not isinstance(views, list) or not 1 <= len(views) <= MAX_VIEWS:
        raise Refused(
            "READ_CONTRACT",
            f"Supply a list of 1 to {MAX_VIEWS} views",
            "Select explicit views from contract.calculation_gaps.queries",
        )
    names = tuple(views)
    if any(
        not isinstance(name, str)
        or not name.startswith("business:")
        or not name.removeprefix("business:").strip()
        for name in names
    ):
        raise Refused("VIEW_UNKNOWN", "Expected business:<key>", "Use contract.calculation_gaps")
    if len(set(names)) != len(names):
        raise Refused("READ_CONTRACT", "Duplicate business view", "Include each view once")
    return names


def _summarize(items):
    # Compare instructions without changing the original text or merging distinct hooks.
    keys = [" ".join(item["next_action"].casefold().split()) for item in items]
    uses = Counter(keys)
    blockers = Counter()
    ready = repeated_fallbacks = 0
    for item, key in zip(items, keys, strict=True):
        missing = []
        if not item["owner"]:
            missing.append("unassigned")
        if item["kind"] == "unspecified":
            missing.append("unclassified")
        fallback = not item["required_material"]
        if fallback:
            missing.append("missing_material")
        item["readiness"] = {
            "ready": not missing,
            "blockers": missing,
            "action_source": "resolve_when" if fallback else "required_material",
            "action_uses": uses[key],
        }
        blockers.update(missing)
        ready += not missing
        repeated_fallbacks += fallback and uses[key] > 1
    return {
        "open_hooks": len(items),
        "dispatch_ready": ready,
        "needs_details": len(items) - ready,
        "unassigned": blockers["unassigned"],
        "unclassified": blockers["unclassified"],
        "missing_material": blockers["missing_material"],
        "distinct_actions": len(uses),
        "reused_actions": sum(n > 1 for n in uses.values()),
        "items_with_reused_action": sum(n for n in uses.values() if n > 1),
        "items_with_reused_fallback": repeated_fallbacks,
        "by_kind": dict(sorted(Counter(item["kind"] for item in items).items())),
    }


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
    return checklists(model, [view])[0]


def checklists(model, views):
    overlay = model.get("business")
    if not overlay:
        raise Refused("VIEW_UNKNOWN", "Expected a business view", "Use contract.calculation_gaps")
    # Preserve aliases during traversal. A local question may target an import.
    return [
        _report(model, view, roots, edges)
        for view, roots, edges in calculation_lineage.selections(overlay, views, keep_aliases=True)
    ]


def _report(model, view, roots, edges):
    overlay = model["business"]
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
        "summary": _summarize(items),
        "items": items,
    }
