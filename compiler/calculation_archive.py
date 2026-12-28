"""Read-only replay of the first snapshot-calculation renderers.

The static template and UI resources are pinned separately from the variable
model. No script is run. Only an exact serialization of the independently
rebuilt model and context is accepted, including the historical key order.
"""

import hashlib
import json

_START = "6c756389487443f19bff55a2da1851797ce09dadc243beb8a798e337cbad93e1"
# Keep each reviewed script tail paired with its own catalogue. The three
# editions introduced navigation, linked calculations, then the definition
# list. Do not combine independent allowlists or accept a caller-supplied pin.
_RENDERERS = {
    (2_516_622, "dbbf1208b6086e6217dc34946a8f9862ee1d81eaa4c04673ad7cb5e7b7d09d51"):
        "0a14571511d728f796527c2a97e216bd838348795bbfe02d70dfecf814f3e68f",
    (2_517_738, "8e8e1fa999a130c88db680ac1eee781a1d0ff4d6bde7b0e17adcac007bd5a41a"):
        "62e6f9fbaf2317a1b17845f5c4cb4104d136203da949aae227847c767992dbf0",
    (2_517_954, "9863642f3213a3f9de309d64bdd3d09be05a5373a4f3a28a7fcc693c95503786"):
        "fe8d8e9b9ee31ab083da4f29977f34b0d2e562732ffcc8383a7b2a372e2fea04",
}


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def recognizes(html):
    return any(
        html.startswith(";</script>", -length) and _hash(html[-length:]) == digest
        for length, digest in _RENDERERS
    )


def matches(html, model, packet, language):
    before, _, rest = html.partition("const BUNDLE = ")
    if _hash(before) != _START:
        return False
    try:
        bundle, end = json.JSONDecoder().raw_decode(rest)
        ui = bundle["ui"]
        assets = {k: ui[k] for k in ("catalogs", "reader_policy", "subgraph_contract")}
        # Locate the actual end of the JSON. A valid suffix buried in another
        # template or extra script after the bundle must not be sufficient.
        tail = rest[end:]
        resources = _RENDERERS.get((len(tail), _hash(tail)))
        if not resources or _hash(json.dumps(assets, ensure_ascii=False)) != resources:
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
