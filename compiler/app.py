"""Build the self-contained graph app.

The renderer holds no logic — that rule is easy to state and easy to lose the
moment the app needs a figure the compiler did not send. So the compiler sends
*everything*: every reading, every slice, and the diff across every declared
bridge, computed here and inlined into one HTML file.

The app then only picks. It cannot compute a figure, because it never has the
spec; it cannot disagree with the compiler, because it never evaluates anything.
The cost is a larger file, which is the right trade: a renderer that recomputes
is a second implementation of the ontology, and the two will disagree on the day
it matters most.

One file, no server, no network: a reviewer opens it from disk, or mails it.
"""

from __future__ import annotations

import itertools
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import blind, browse, catalog, html_export, source_schema, subgraph_select
from . import compile as compile_mod
from . import diff as diff_mod
from . import measure as measure_mod
from .runtime_files import renderer_directory
from .spec import Spec

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_APP = renderer_directory()
TEMPLATE = os.path.join(_APP, "index.html")

#: Every reading times every slice is compiled up front. A spec with several
#: dimensions of many values each would multiply into something nobody opens, so
#: the explosion is refused with the number rather than discovered as a hang.
MAX_VIEWS = 200


def coordinates(s: Spec) -> dict[str, list[str | None]]:
    """The values each dimension actually takes, plus None for "not sliced".

    Read from the instances rather than declared, because a declared value with
    no rows behind it is a slice that renders empty and teaches nothing.
    """
    out: dict[str, list[str | None]] = {}
    for dim in s.dimensions:
        seen: set[str] = set()
        for tname, rows in s.instances.items():
            col = s.axis_of(tname, dim)
            if not col:
                continue
            seen |= {r[col] for r in rows if r.get(col) is not None}
        out[dim] = [None, *sorted(seen)]
    return out


def _key(basis: str | None, at: dict[str, str]) -> str:
    coords = ",".join(f"{k}={v}" for k, v in sorted(at.items()))
    return f"{basis or ''}|{coords}"


def bundle(s: Spec, *, fold_over: int = 20, top_n: int = 5,
           records: bool = False) -> dict[str, Any]:
    from .source_payload import without_source_rows  # noqa: PLC0415 -- presentation boundary

    axes = coordinates(s)
    bases: list[str | None] = list(s.bases) or [None]
    combos = [
        dict(z for z in zip(axes, picked, strict=True) if z[1] is not None)
        for picked in itertools.product(*axes.values())
    ] or [{}]

    total = len(bases) * len(combos)
    if total > MAX_VIEWS:
        raise ValueError(
            f"{len(bases)} reading(s) x {len(combos)} slice(s) = {total} views, over the "
            f"{MAX_VIEWS} limit — narrow the dimensions, or render one slice at a time"
        )

    views: dict[str, Any] = {}
    for basis in bases:
        for at in combos:
            c = compile_mod.compile_spec(
                s, basis=basis, at=at, fold_over=fold_over, top_n=top_n
            )
            view = (without_source_rows(c.view)
                    if s.mode == 'source_projection' and not records else c.view)
            views[_key(basis, at)] = view
            view['measurement'] = measure_mod.correctness(s, basis=basis, at=at).as_dict()

    # Bridges are the deliverable, so they are computed here too. With exactly
    # two readings the single pairing is implied; past that only the declared
    # ones are deliverables.
    pairs = (
        [(n, b["from"], b["to"]) for n, b in s.bridges.items()]
        if s.bridges
        else ([("", s.bases[0], s.bases[1])] if len(s.bases) == 2 else [])
    )
    diffs: dict[str, Any] = {}
    for name, before, after in pairs:
        for at in combos:
            d = diff_mod.diff(s, before, after, at=at, fold_over=fold_over, top_n=top_n)
            diffs[f"{name or f'{before}->{after}'}|{_key(None, at)[1:]}"] = d.as_dict()

    source_model = source_schema.build(s, records=records)
    exported = (source_schema.record_adapters(s, source_model) if source_model and records
                else browse.snapshot(s) if records else {})
    result = {
        "projection": {"mode": s.mode, "generated_at": datetime.now(UTC).isoformat(),
                       "source_read_only": True, "delivery": "snapshot"},
        "translations": s.translations,
        "coverage": catalog.enforce(s),
        "records": exported,
        "source_schema": source_model,
        "ontology": s.name,
        "axes": axes,
        "bases": bases,
        "bridges": [
            {"name": n, "from": b["from"], "to": b["to"], "label": b.get("label", n)}
            for n, b in s.bridges.items()
        ]
        or (
            [{"name": "", "from": bases[0], "to": bases[1],
              "label": f"{bases[0]} → {bases[1]}"}]
            if pairs
            else []
        ),
        "views": views,
        "diffs": diffs,
    }
    if source_model:
        result['challenge'] = blind.for_schema(source_model)
    return result


#: Inlined rather than linked. An audit deliverable is opened from disk at a
#: client site, and a CDN reference turns "open this file" into "open this file,
#: on a machine with internet, on a day the CDN is up". Both are MIT.
VENDOR = [
    os.path.join(_APP, "vendor", "elk.bundled.js"),
    os.path.join(_APP, "vendor", "cytoscape.min.js"),
    os.path.join(_APP, "vendor", "layout-base.js"),
    os.path.join(_APP, "vendor", "cose-base.js"),
    os.path.join(_APP, "vendor", "cytoscape-fcose.js"),
    os.path.join(_APP, "vendor", "driver.js"),
]


def languages() -> list[str]:
    with open(os.path.join(_APP, 'messages.json'), encoding='utf-8') as fh:
        return ['zh', *json.load(fh)]


def reader_policy() -> dict[str, str]:
    """Operator-owned reader settings, included in full export verification."""
    with open(os.path.join(_APP, 'reader-policy.json'), encoding='utf8') as fh:
        policy = json.load(fh)
    if (not isinstance(policy, dict) or set(policy) != {'tutorial'}
            or policy['tutorial'] not in {'manual', 'off'}):
        raise ValueError('reader-policy.json: tutorial must be manual or off; '
                         'auto-start was removed')
    return policy


def render(b: dict[str, Any], template_path: str = TEMPLATE, *, language: str = 'zh',
           packed: bool = False, review: dict | None = None) -> str:
    if review is not None and (
        set(review) != {'endpoint', 'resource'}
        or not isinstance(review['endpoint'], str)
        or not re.fullmatch(r'(?:/review/[A-Za-z0-9_-]{1,128})?/v1', review['endpoint'])
        or not isinstance(review['resource'], str) or not review['resource']
        or not b.get('projection', {}).get('model_revision')
    ):
        raise ValueError('review transport requires a committed model and a registered resource')
    if b.get('business'):
        from . import business  # noqa: PLC0415 — overlay shares the native renderer
        business.validate(b)
    if b.get('source_schema'):
        source_schema.validate(b['source_schema'])
    elif b.get('projection', {}).get('mode') == 'source_projection':
        raise ValueError('source_projection requires a compiler-generated source schema; '
                         'rebuild with compiler.cli')
    if 'challenge' in b:
        blind.public_only(b['challenge'])
    with open(os.path.join(_APP, 'messages.json'), encoding='utf-8') as fh:
        catalogs = json.load(fh)
    keys = set(catalogs['en'])
    for lang, messages in catalogs.items():
        if set(messages) != keys:
            raise ValueError(f"UI locale {lang} has missing or extra translation keys")
    if language not in ('auto', 'zh') and language not in catalogs:
        raise ValueError(f"unknown UI language {language!r}; available: {languages()}")
    catalogs['zh'] = {k: k for k in sorted(keys)}
    messages = catalogs.get(language, catalogs['zh'])
    context_preview = None
    if b.get('source_schema'):
        from .context import Reader  # noqa: PLC0415 — one model-to-agent compiler

        projection = b.get('projection', {})
        packet = Reader(b, revision=projection.get('model_revision'),
                        pointers=projection.get('knowledge_pointers'),
                        transport=projection.get('context_transport', 'http')).pack()
        context_preview = {key: value for key, value in packet.items()
                           if key not in {'text', 'sudocode'}}
    inputs = {}
    if b.get('execution'):
        from .calculation_lineage import graph  # noqa: PLC0415

        for (job, node), edges in graph(b["business"]).items():
            inputs.setdefault(job, {})[node] = sorted(edges)
    b = {**b, 'ui': {'language': language, 'messages': messages, 'catalogs': catalogs,
                    'reader_policy': reader_policy(),
                    'agent_context': context_preview,
                    **({'calculation_inputs': inputs} if inputs else {}),
                    **({'review_transport': review} if review is not None else {}),
                    'subgraph_contract': subgraph_select.contract()}}
    with open(template_path, encoding="utf-8") as fh:
        html = fh.read()
    for marker, filename in [('/*__LAYOUT__*/', 'layout.js'), ('/*__CANVAS__*/', 'canvas.js'),
                             ('/*__RECORDS__*/', 'records.js'),
                             ('/*__SCHEMA__*/', 'schema.js'),
                             ('/*__SUBGRAPH__*/', 'subgraph.js'),
                             ('/*__CATALOGUE__*/', 'catalogue.js'),
                             ('/*__BUSINESS__*/', 'business.js'),
                             ('/*__COMMENTS__*/', 'comments.js'),
                             ('/*__AGENT_CONTEXT__*/', 'agent-context.js'),
                             ('/*__NAVIGATION__*/', 'navigation.js')]:
        with open(os.path.join(_APP, filename), encoding='utf-8') as fh:
            html = html.replace(marker, fh.read())
    # Keep the original template byte-identical for definition-only readers.
    extensions = {
        "CALCULATIONS": Path(_APP, "calculations.js").read_text(encoding="utf8") if inputs else "",
        "CALC_VIEW": "currentCalculation() || ",
        "CALC_INPUTS": "calculationInputs(n);",
        "CALC_LINKS": "calculationLinks(n);",
        "UNLINKED": " && !n.calculation_refs?.length",
    }
    for name, code in extensions.items():
        html = html.replace(f"/*__{name}__*/", code if inputs else "")
    records = any(e["kind"] == "source_record"
                  for d in b.get("business", {}).get("definitions", {}).values()
                  for e in d.get("evidence", []))
    html = html.replace("/*__RECORD_LINK__*/", """
    if(evidence.kind==='source_record') {
      const field=schemaNodes.get(evidence.ref),b=document.createElement('button');
      b.textContent=t('查看源记录');
      b.onclick=()=>showSourceRecords(field.parent,evidence.offset,field.column);
      details.appendChild(b);
    }else """ if records else "")
    html = html.replace('/*__GUIDE__*/', Path(_APP, 'guide.js').read_text(encoding='utf8'))
    html = html.replace('/*__GUIDE_STYLE__*/',
                        Path(_APP, 'vendor', 'driver.css').read_text(encoding='utf8'))
    used = set(re.findall(r"\bt\(['\"]([^'\"]+)['\"]", html))
    used.update(re.findall(r'data-ui="([^"]+)"', html))
    if used - keys:
        raise ValueError(f'UI translation missing: {sorted(used - keys)}')
    for placeholder in ("__BUNDLE__", "/*__VENDOR__*/"):
        if placeholder not in html:
            raise ValueError(f"{template_path} has no {placeholder} placeholder to fill")

    libs = []
    for path in VENDOR:
        if not os.path.exists(path):
            raise ValueError(f"vendored library missing: {path}")
        with open(path, encoding="utf-8") as fh:
            libs.append(fh.read())
    html = html.replace("/*__VENDOR__*/", "\n;\n".join(libs))
    # `</script>` inside the JSON would end the tag early; escaping the slash is
    # the standard way and leaves the value identical after JSON.parse.
    payload = json.dumps(b, ensure_ascii=False).replace("</", "<\\/")
    native = html.replace("__BUNDLE__", payload)
    return html_export.pack(native, language=language) if packed else native


def check_export(
    path: str | Path, model: dict[str, Any], *, language: str, reader_only: bool = False,
) -> None:
    """Compare the entire deliverable with the shared renderer, not just its data.

    Reuse the checked snapshot instead of rescanning: a new extraction timestamp
    is not evidence of a hand edit. Text-mode newline conversion is the only
    permitted difference between platforms. Packed wrappers are checked too.
    """
    if model.get("projection", {}).get("model_revision") and reader_only is not True:
        raise ValueError(
            "workspace publication requires Workspace.verify_export with the original revision "
            "and context digest. Use reader_only=True for renderer inspection only"
        )
    saved = Path(path).read_text(encoding="utf8")
    expected = render(model, language=language, packed=html_export.MARKER in saved)
    if saved != expected.replace("\r\n", "\n"):
        raise ValueError(
            "saved HTML differs from the shared compiler/renderer output; "
            "change checked inputs or app sources and regenerate, never patch the export"
        )
