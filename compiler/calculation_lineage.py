"""Resolve calculation dependencies from the expressions the engine actually checks."""

from __future__ import annotations

from collections import Counter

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


def _requirements(overlay, edges):
    for key, items in _roots(overlay, overlay["definitions"]).items():
        for item in items:
            yield business.digest([key, item]), ("definition", None)
    jobs = overlay["document"].get("calculations", {})
    for key, inputs in edges.items():
        imported = key[1] in jobs[key[0]].get("imports", {})
        for item in inputs:
            kind = "import" if imported else item[0]
            yield business.digest([list(key), list(item)]), (kind, key)


def obligations(overlay):
    """Even an equal-valued rewrite must preserve prior dependencies."""
    return {key for key, _ in _requirements(overlay, graph(overlay))}


class HistoryInputs:
    """Private structural comparison. Keep no row data, labels or output values."""

    def __init__(self, overlay):
        self.edges = graph(overlay) if overlay else {}
        self.required = dict(_requirements(overlay, self.edges)) if overlay else {}

    def _sources(self, root):
        return {
            edge for key in _reachable(self.edges, root)
            for edge in self.edges[key] if edge[0] == "source"
        }

    def _change(self, previous, root):
        if root not in self.edges:
            return "removed"
        before, after = previous._sources(root), self._sources(root)
        if not before:
            return "gained" if after else "unbound"
        if not after:
            return "lost"
        if before <= after:
            return "retained"
        return "partial" if before & after else "disjoint"

    def losses_from(self, previous):
        """Compare each affected origin, not the model-wide pool of sources."""
        lost = previous.required.keys() - self.required.keys()
        if not lost:
            return None
        added = self.required.keys() - previous.required.keys()
        affected = {previous.required[k][1] for k in lost} - {None}
        return {
            "removed": dict(Counter(previous.required[k][0] for k in lost)),
            "added": dict(Counter(self.required[k][0] for k in added)),
            "affected_source_paths": dict(Counter(self._change(previous, k) for k in affected)),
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


def selection(overlay, view, *, keep_aliases=False):
    _, roots, reachable = next(selections(overlay, [view], keep_aliases=keep_aliases))
    return roots, reachable


def selections(overlay, views, *, keep_aliases=False):
    """Build edges once per request, with independent visibility for every view."""
    targets = []
    for view in views:
        key = view.removeprefix("business:") if isinstance(view, str) else None
        target = overlay["views"].get(key)
        if not target or not view.startswith("business:"):
            raise Refused("VIEW_UNKNOWN", "Unknown business view", "Select a compiled view", 409)
        targets.append((view, _roots(overlay, target["definitions"])))
    jobs = overlay["document"].get("calculations", {})
    edges = graph(overlay)
    for view, roots in targets:
        yield view, roots, _view_edges(roots, jobs, edges, keep_aliases)


def _view_edges(roots, jobs, edges, keep_aliases):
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
                not keep_aliases and item[0] == "node"
                and item[2] in jobs[item[1]].get("imports", {})
                and (item[1:] not in root_ids)
            ):
                item = next(iter(edges[item[1:]]))
            reachable[key].add(item)
            if item[0] == "node":
                pending.append(item[1:])
    return reachable


def inventory(overlay, view):
    return [{"job": j, "node": n} for j, n in sorted(selection(overlay, view)[1])]


def source_requirements(refs):
    """An omitted policy is optional. An empty configured JSON policy is an error."""
    if isinstance(refs, list) and not refs:
        raise ValueError("Supply at least one required source root or omit require_source_for")
    return scope(refs)


def _reachable(edges, root):
    pending, seen = [root], set()
    while pending:
        key = pending.pop()
        if key not in seen:
            seen.add(key)
            pending.extend(edge[1:] for edge in edges[key] if edge[0] == "node")
    return seen


def _source_links(edges, key):
    return sum(item[0] == "source" for item in edges[key])


def _check_required(roots, edges, required):
    selected = {ref for refs in roots.values() for ref in refs}
    if not set(required) <= selected:
        raise Refused(
            "CALCULATION_SCOPE",
            "Source requirements must name selected calculation roots",
            "Select exact job/node pairs from source_coverage.roots",
            409,
        )
    for root in required:
        if not any(_source_links(edges, k) for k in _reachable(edges, root)):
            raise Refused(
                "SOURCE_REQUIRED",
                "A required calculation has no path to a registered source",
                "Inspect preflight source coverage and bind the original inputs. "
                "A note on a constant does not supply a source path.",
                409,
            )
    return selected


def _leaf_kind(config):
    if config.get("conversion"):
        return "conversion"
    if "op" in config and isinstance(expr.parse(config["op"]), expr.Lit):
        return "cited_literal" if config.get("because") else "literal"
    return "expression"


def preflight(overlay, view, required):
    """Private structural coverage. This does not establish runtime row contribution."""
    roots, edges = selection(overlay, view)
    selected = _check_required(roots, edges, required)
    jobs = overlay["document"].get("calculations", {})
    leaves = {
        (job, node): _leaf_kind(jobs[job]["spec"]["nodes"][node])
        for (job, node), inputs in edges.items() if not inputs
    }

    def counts(keys):
        return {
            "nodes": len(keys),
            "source_edges": sum(_source_links(edges, k) for k in keys),
            "leaf_counts": dict(sorted(Counter(leaves[k] for k in keys if k in leaves).items())),
        }

    summaries = []
    for root in sorted(selected):
        totals = counts(_reachable(edges, root))
        summaries.append({
            "job": root[0], "node": root[1], **totals,
            "source_reachable": bool(totals["source_edges"]),
        })
    return {
        "calculation_nodes": [{"job": j, "node": n} for j, n in sorted(edges)],
        "source_coverage": {
            "mode": "structural",
            "roots": summaries,
            "totals": counts(edges),
            "unbound_leaves": [
                {"job": j, "node": n, "kind": leaves[j, n]} for j, n in sorted(leaves)
            ],
        },
    }


def project(model, view, allowed, *, require_source_for=()):
    """Project explicit approved results, stopping at each restricted boundary."""
    overlay = model["business"]
    roots, edges = selection(overlay, view)
    required = _check_required(roots, edges, require_source_for)
    if not roots and not allowed:
        return None
    visible = set(allowed)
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
