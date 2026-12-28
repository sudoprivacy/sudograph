"""Read-only replay of the first snapshot-calculation renderers.

The static template and UI resources are pinned separately from the variable
model. No script is run. Only an exact serialization of the independently
rebuilt model and context is accepted, including the historical key order.
"""

import hashlib
import json

_START = "6c756389487443f19bff55a2da1851797ce09dadc243beb8a798e337cbad93e1"
_END_LENGTH = 2_517_954
_END = "9863642f3213a3f9de309d64bdd3d09be05a5373a4f3a28a7fcc693c95503786"
_UI = "fe8d8e9b9ee31ab083da4f29977f34b0d2e562732ffcc8383a7b2a372e2fea04"

# An early source registration used the original projection UI (c483851)
# with canonical model order and the calculation-aware context. That static
# shell alone cannot distinguish it from a native, non-canonical projection.
_SOURCE_END = "f012b4b5f5d4e220b15b842ed9e1d1e2510bcfbd0d325b6bb7c27bbc1c758292"
_SOURCE_UI = "0a14571511d728f796527c2a97e216bd838348795bbfe02d70dfecf814f3e68f"


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def recognizes(html):
    return _hash(html[-_END_LENGTH:]) == _END


def matches(html, model, packet, language, *, source_root=False):
    template, resources = (_SOURCE_END, _SOURCE_UI) if source_root else (_END, _UI)
    before, _, rest = html.partition("const BUNDLE = ")
    if _hash(before) != _START:
        return False
    try:
        bundle, end = json.JSONDecoder().raw_decode(rest)
        ui = bundle["ui"]
        assets = {k: ui[k] for k in ("catalogs", "reader_policy", "subgraph_contract")}
        if (_hash(rest[end:]) != template
                or _hash(json.dumps(assets, ensure_ascii=False)) != resources):
            return False
        catalogs = assets["catalogs"]
        expected = {
            "language": language,
            "messages": catalogs.get(language, catalogs["zh"]),
            "catalogs": catalogs,
            "reader_policy": assets["reader_policy"],
            "agent_context": {k: v for k, v in packet.items() if k not in ("text", "sudocode")},
            "subgraph_contract": assets["subgraph_contract"],
        }
        payload = json.dumps({**model, "ui": expected}, ensure_ascii=False)
        return rest[:end] == payload.replace("</", "<\\/")
    except (ValueError, KeyError, TypeError, RecursionError):
        return False
