"""Resolve calculation dependencies from the expressions the engine actually checks."""

from __future__ import annotations

from . import business, expr
from .dependencies import vertices
from .model_contract import Refused
from .spec import Spec

FORMAT = "sudograph-calculation-lineage/v1"


def _identity(ref):
    return ref["job"], ref["node"]


def scope(refs):
    if not isinstance(refs, (tuple, list)) or any(
        not isinstance(ref, dict)
        or set(ref) != {"job", "node"}
        or any(not isinstance(v, str) or not v.strip() for v in ref.values())
        for ref in refs
    ):
        raise ValueError("calculation scope must list exact job/node pairs")
    result = tuple(sorted(map(_identity, refs)))
    if len(set(result)) != len(result):
        raise ValueError("duplicate calculation scope")
    return result


def _inputs(job, node):
    """Walk computed properties and predicates using the native row scopes."""
    config = job["spec"]
    spec = Spec(
        name=config["ontology"],
        types=config["types"],
        nodes={**config["nodes"], **job.get("imports", {})},
    )
    pending = [("node", node)]
    seen, inputs = set(), set()
    while pending:
        vertex = pending.pop()
        if vertex in seen:
            continue
        seen.add(vertex)
        if vertex[0] == "node":
            holder, row = spec.nodes[vertex[1]], None
        else:
            _, row, prop = vertex
            holder = spec.types[row]["props"][prop]
        for key, formula in holder.items():
            if key != "op" and not key.startswith("op@"):
                continue
            for target in vertices(spec, expr.parse(formula), row, include_sources=True):
                if target[0] == "prop":
                    pending.append(target)
                elif target[0] == "node":
                    inputs.add(target)
                else:
                    binding = job["bindings"][target[1]]
                    inputs.add(
                        (
                            "source",
                            binding["object"],
                            binding["fields"][target[2]] if target[0] == "field" else "",
                        )
                    )
    return inputs


def graph(overlay):
    """Keep original identities across imports instead of synthetic linked names."""
    edges = {}
    for name, job in overlay["document"].get("calculations", {}).items():
        for alias, ref in job.get("imports", {}).items():
            edges[name, alias] = {("node", *_identity(ref))}
        for key in job["spec"]["nodes"]:
            inputs = _inputs(job, key)
            edges[name, key] = {
                ("node", name, item[1]) if item[0] == "node" else item for item in inputs
            }
    return edges


def _roots(overlay, identities):
    return {
        key: sorted(map(_identity, overlay["definitions"][key]["calculation_refs"]))
        for key in identities
        if overlay["definitions"][key].get("calculation_refs")
    }


def obligations(overlay):
    """Even an equal-valued rewrite must preserve prior dependencies."""
    roots = _roots(overlay, overlay["definitions"])
    edges = graph(overlay)
    return {business.digest([key, item]) for key, items in roots.items() for item in items} | {
        business.digest([list(key), list(item)]) for key, inputs in edges.items() for item in inputs
    }


def preserve(previous, overlay):
    current = obligations(overlay) if overlay else set()
    if not set(previous.get("lineage", ())) <= current:
        raise Refused(
            "LINEAGE_LOST",
            "The edit would drop recorded calculation lineage",
            "Retain the original inputs, imports and definition references. "
            "Add a distinctly named calculation for a different interpretation.",
            409,
        )
    return sorted(current)


def selection(overlay, view):
    target = overlay["views"].get(view.removeprefix("business:"))
    if not view.startswith("business:") or not target:
        raise Refused("VIEW_UNKNOWN", "Unknown business view", "Select a compiled view", 409)
    roots = _roots(overlay, target["definitions"])
    jobs = overlay["document"].get("calculations", {})
    edges = graph(overlay)
    root_ids = {ref for refs in roots.values() for ref in refs}
    reachable = {}
    pending = [ref for refs in roots.values() for ref in refs]
    while pending:
        key = pending.pop()
        if key in reachable:
            continue
        if jobs[key[0]]["spec"].get("bases"):
            raise Refused(
                "BASIS_REQUIRED",
                "Named readings require an explicit basis",
                "Select a single-basis calculation before publication",
            )
        reachable[key] = set()
        for edge in edges[key]:
            item = edge
            # An alias is a link to an original node, not another calculation.
            while (
                item[0] == "node"
                and item[2] in jobs[item[1]].get("imports", {})
                and (item[1:] not in root_ids)
            ):
                item = next(iter(edges[item[1:]]))
            reachable[key].add(item)
            if item[0] == "node":
                pending.append(item[1:])
    return roots, reachable


def inventory(overlay, view):
    return [{"job": j, "node": n} for j, n in sorted(selection(overlay, view)[1])]


def project(model, view, allowed):
    """Project explicit approved results, stopping at each restricted boundary."""
    overlay = model["business"]
    roots, edges = selection(overlay, view)
    if not roots and not allowed:
        return None
    visible = set(allowed)
    required = {item for refs in roots.values() for item in refs}
    if not required <= visible <= edges.keys():
        raise Refused(
            "CALCULATION_SCOPE",
            "Calculation scope must cover the selected roots only "
            "and optionally their upstream nodes",
            "Review preflight.calculation_nodes and register exact approved pairs",
            409,
        )
    pending, included = list(required), set()
    while pending:
        key = pending.pop()
        if key not in included:
            included.add(key)
            pending.extend(
                item[1:] for item in edges[key] if item[0] == "node" and item[1:] in visible
            )
    if visible != included:
        raise Refused(
            "CALCULATION_SCOPE",
            "Disconnected calculation scope",
            "Remove nodes behind a restricted branch",
            409,
        )
    ids = {k: "calc-" + business.digest(k) for k in allowed}
    withheld = {}
    nodes = []
    for key in sorted(visible):
        job, name = key
        info = overlay["document"]["calculations"][job]
        definition = info["spec"]["nodes"].get(name, info.get("imports", {}).get(name))
        execution = model["execution"]["jobs"][job]
        value = execution["values"]["|"][name]
        native = next(n for n in execution["views"]["|"]["nodes"] if n["id"] == name)
        if value is not None and type(value) not in (int, float, bool):
            raise Refused(
                "CALCULATION_VALUE",
                "Only numeric or logical results can be shared",
                "Select a numeric calculation, not source text",
            )
        links = []
        for item in sorted(edges[key]):
            if item[0] == "node" and item[1:] in visible:
                links.append(ids[item[1:]])
            else:
                # Opaque and scoped to this pair. Never derive these from protected values.
                links.append(withheld.setdefault(item, f"restricted-{len(withheld) + 1}"))
        nodes.append(
            {
                "id": ids[key],
                "job": job,
                "node": name,
                "label": definition.get("label", name),
                "value": value,
                "inputs": links,
                "completeness": native["completeness"],
                "provisional": bool(native.get("provisional_because")),
                "status": "assumption" if not links else "calculated",
            }
        )
    return {
        "format": FORMAT,
        "scope": "selected calculations, source records withheld",
        "roots": {k: [ids[item] for item in items] for k, items in roots.items()},
        "nodes": nodes,
        "boundaries": [
            {
                "id": v,
                "status": "restricted",
                "kind": "source" if k[0] == "source" else "calculation",
            }
            for k, v in withheld.items()
        ],
    }
