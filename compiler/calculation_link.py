"""Compose checked calculation dependencies without copying their output values.

An import names another job's scalar. Native formulas, source rows and review
hooks are namespaced into the dependent graph, so the ordinary evaluator and
lineage traversal still compute every value and propagate every open question.
"""

from __future__ import annotations

import copy
from dataclasses import replace

from . import business, expr
from .spec import Spec


def _aliases(job, imports, declared):
    if declared is None:
        return sorted(imports)
    aliases = declared.get(job, ())
    if len(aliases) != len(imports) or set(aliases) != imports.keys():
        raise ValueError("archive import declarations differ from calculation inputs")
    return aliases


def dependencies(jobs, *, declared=None):
    """Validate references and refuse cycles before compiling any products."""
    for name, job in jobs.items():
        imports = job.get("imports", {})
        business.mapping(imports, set(imports), set(), name + ".imports")
        for alias, ref in imports.items():
            business.text(alias, name + ".import name")
            business.mapping(ref, {"job", "node", "label"}, {"job", "node"}, name + ".import")
            if "label" in ref:
                business.text(ref["label"], name + ".import label")
            business.text(ref["job"], name + ".import job")
            business.text(ref["node"], name + ".import node")
            if alias in job["spec"]["nodes"]:
                raise ValueError("calculation import must not shadow a declared node")
            if ref["job"] not in jobs:
                raise ValueError(
                    f"calculation import {name}.{alias} names unknown job {ref['job']}"
                )
            upstream = jobs[ref["job"]]
            if ref["node"] not in set(upstream["spec"]["nodes"]) | set(upstream.get("imports", {})):
                raise ValueError(
                    f"calculation import {name}.{alias} names unknown node "
                    f"{ref['job']}.{ref['node']}"
                )

    closures, active = {}, set()

    def visit(name):
        if name in active:
            raise ValueError("cycle among calculation imports: " + name)
        if name not in closures:
            active.add(name)
            ordered = []
            imports = jobs[name].get("imports", {})
            for alias in _aliases(name, imports, declared):
                ref = imports[alias]
                for dep in visit(ref["job"]):
                    if dep not in ordered:
                        ordered.append(dep)
            active.remove(name)
            closures[name] = [*ordered, name]
        return closures[name]

    for name in sorted(jobs):
        visit(name)
    return closures


def compose(name, jobs, specs, closure, *, declared=None):
    """Keep definitions canonical; expand dependencies only in derived products."""
    if len(closure) == 1:
        return specs[name]
    if any(specs[j].bases or specs[j].dimensions or specs[j].bridges for j in closure):
        raise ValueError("calculation imports currently require unsliced jobs without named bases")

    maps = {}
    for job in closure:
        spec = specs[job]
        prefix = "" if job == name else "dependency_" + business.digest(job)[:16] + "_"
        maps[job] = {
            key: prefix + key
            for block in (
                spec.types,
                spec.nodes,
                spec.raw,
                spec.hooks,
                jobs[job].get("imports", {}),
            )
            for key in block
        }

    merged = Spec(name=specs[name].name, types={})
    for job in closure:
        spec, names = specs[job], maps[job]

        def expression(source, row_type=None, spec=spec, names=names):
            def rewrite(ast, scope=None):
                if isinstance(ast, expr.Ref):
                    props = spec.types.get(scope, {}).get("props", {})
                    return (
                        ast
                        if ast.name in props
                        else replace(ast, name=names.get(ast.name, ast.name))
                    )
                if isinstance(ast, expr.Select):
                    return replace(
                        ast,
                        type_name=names.get(ast.type_name, ast.type_name),
                        where=rewrite(ast.where, ast.type_name),
                    )
                if isinstance(ast, expr.Bin):
                    return replace(
                        ast, left=rewrite(ast.left, scope), right=rewrite(ast.right, scope)
                    )
                if isinstance(ast, (expr.Not, expr.Neg, expr.Floor, expr.IsNull)):
                    return replace(ast, operand=rewrite(ast.operand, scope))
                if isinstance(ast, expr.Case):
                    return replace(
                        ast,
                        branches=tuple(
                            (rewrite(a, scope), rewrite(b, scope)) for a, b in ast.branches
                        ),
                        otherwise=rewrite(ast.otherwise, scope),
                    )
                return ast  # Literal values and property paths retain their identities.

            return expr.to_sql(rewrite(expr.parse(source), row_type))

        def holder(value, row_type=None, names=names):
            value = copy.deepcopy(value)
            for key in value:
                if key == "op" or key.startswith("op@"):
                    value[key] = expression(value[key], row_type)
                elif key in {
                    "from",
                    "to",
                    "gap",
                    "because",
                    "residual_to",
                    "against",
                } and isinstance(value[key], str):
                    value[key] = names.get(value[key], value[key])
            return value

        for key, value in spec.types.items():
            definition = copy.deepcopy(value)
            definition["props"] = {p: holder(d, key) for p, d in value.get("props", {}).items()}
            merged.types[names[key]] = definition
            rows = copy.deepcopy(spec.instances[key])
            hook_props = [
                p
                for p, d in value.get("props", {}).items()
                if d.get("type") == "ref" and d.get("to") == "hook"
            ]
            for row in rows:
                for prop in hook_props:
                    row[prop] = names.get(row.get(prop), row.get(prop))
            merged.instances[names[key]] = rows
        for key, value in spec.raw.items():
            merged.raw[names[key]] = copy.deepcopy(value)
        for key, value in spec.hooks.items():
            hook = copy.deepcopy(value)
            hook["affects"] = [names.get(k, k) for k in hook.get("affects", [])]
            if "blocked_on" in hook:
                hook["blocked_on"] = names.get(hook["blocked_on"], hook["blocked_on"])
            if "/" in str(hook.get("owner", "")):
                owner, tail = hook["owner"].split("/", 1)
                hook["owner"] = names.get(owner, owner) + "/" + tail
            merged.hooks[names[key]] = hook
        for key, value in spec.nodes.items():
            node = holder(value)
            if job != name:
                node["label"] = job + " · " + node.get("label", key)
            merged.nodes[names[key]] = node
        imports = jobs[job].get("imports", {})
        for alias in _aliases(job, imports, declared):
            ref = imports[alias]
            merged.nodes[names[alias]] = {
                "label": ref.get("label", alias),
                "op": expr.to_sql(expr.Ref(maps[ref["job"]][ref["node"]])),
            }
        for key, value in spec.checks.items():
            if isinstance(value, dict):
                assertion = {**value, "expr": expression(value["expr"])}
            else:
                assertion = expression(value)
            merged.checks[("" if job == name else job + ": ") + key] = assertion
    # Namespacing must never silently replace an author-owned identity.
    for block in ("types", "raw", "hooks", "nodes"):
        expected = sum(
            len(getattr(specs[j], block))
            + (len(jobs[j].get("imports", {})) if block == "nodes" else 0)
            for j in closure
        )
        if len(getattr(merged, block)) != expected:
            raise ValueError("calculation dependency namespace collision")
    return merged
