"""Derive a portable definition register from one host-selected business view."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from html import escape
from urllib.parse import quote
from xml.etree import ElementTree as ET

from . import business
from .model_contract import Refused

FORMAT = "sudograph-definition-register/v1"


def _sha(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _rows(overlay, view):
    # Only business-facing text and references within the checked closure may
    # leave the workspace. Never walk through a raw bundle deleting known secrets.
    selected = overlay["views"].get(view.removeprefix("business:"))
    if not selected:
        raise Refused("VIEW_UNKNOWN", "Unknown business view", "Select a compiled view", 409)
    definitions = overlay["definitions"]
    allowed = set(selected["definitions"])
    supported = {
        target for key in selected["supporting"]
        for target in definitions[key]["applies_to"]
        if definitions[key]["role"] == "source_evidence"
    }
    yield ("Definition", "Statement", "Version", "Category", "Scope", "Origin", "Review",
           "Source binding", "Evidence", "Applies to", "ID")
    for key in selected["definitions"]:
        node = definitions[key]
        if node["role"] != "business" or not allowed.issuperset(node["applies_to"]):
            raise ValueError("incomplete business view")
        yield (
            node["label"], node["statement"], str(node["version"]), node["category"],
            node.get("scope", ""), node["origin"], node["review_status"],
            "referenced (withheld)" if node["targets"] else "unbound",
            "withheld" if node.get("evidence") or key in supported else "none supplied",
            ", ".join(node["applies_to"]), key,
        )


def _html(receipt, rows):
    labels = {row[-1]: row[0] for row in rows[1:]}
    cards = []
    for row in rows[1:]:
        *fields, dependencies, identity = row
        refs = [
            f'<a href="#{quote(key)}">{escape(labels[key])}</a>'
            for key in dependencies.split(", ") if key
        ]
        details = "".join(
            f"<dt>{escape(name)}</dt><dd>{escape(value)}</dd>"
            for name, value in zip(rows[0][2:-2], fields[2:], strict=True) if value
        )
        if refs:
            details += f'<dt>Applies to</dt><dd>{", ".join(refs)}</dd>'
        cards.append(
            f'<article id="{escape(identity)}"><h2>{escape(row[0])}</h2>'
            f'<p>{escape(row[1])}</p><dl>{details}</dl>'
            f'<code>{escape(identity)}</code></article>'
        )
    provenance = "".join(
        f"<dt>{name}</dt><dd><code>{escape(value)}</code></dd>" for name, value in receipt.items()
    )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Business definition register</title>'
        '<style>body{font:16px/1.5 system-ui;max-width:52rem;margin:auto;padding:1rem;'
        'overflow-wrap:anywhere;color:#172b38}article{border-top:1px solid #cbd5df;'
        'padding:1rem 0}article:target{border-top:3px solid #08756b}a{color:#07665d}'
        'dl{display:grid;grid-template-columns:30% 1fr;gap:.25rem}dt,code{color:#456076}'
        'dd{margin:0}h2,p,dd{white-space:pre-wrap}code{font-size:.85rem}</style>'
        '<h1>Business definition register</h1>'
        '<p>Selected definitions only. Source records and supporting material are withheld.</p>'
        + "".join(cards) + f'<h2>Publication</h2><dl>{provenance}</dl></html>'
    )


def _sheet(rows):
    # Excel XML Spreadsheet. Every cell is explicitly text, even when a label
    # starts with "=". No formulas, external relationships or hidden worksheets.
    ns = "urn:schemas-microsoft-com:office:spreadsheet"
    book = ET.Element("Workbook", {"xmlns": ns, "xmlns:ss": ns})
    table = ET.SubElement(ET.SubElement(book, "Worksheet", {"ss:Name": "Definitions"}), "Table")
    for values in rows:
        row = ET.SubElement(table, "Row")
        for value in values:
            if (
                len(value.encode("utf-16-le")) > 2 * 32767
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", value)
            ):
                raise ValueError("definition text cannot be represented in a spreadsheet cell")
            cell = ET.SubElement(row, "Cell")
            ET.SubElement(cell, "Data", {"ss:Type": "String"}).text = value
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(book, encoding="unicode")


@dataclass(frozen=True)
class Publication:
    """Operator configuration. Neither the alias nor its grant opens the underlying store."""

    workspace: str
    revision: str
    context_digest: str
    view: str

    def __post_init__(self):
        if not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
                   for value in (self.revision, self.context_digest)):
            raise ValueError("publication requires a revision and context digest")
        if not (
            isinstance(self.view, str) and self.view.startswith("business:")
            and self.view.removeprefix("business:").strip()
        ):
            raise ValueError("publication requires a named business view")
        if not isinstance(self.workspace, str) or not self.workspace:
            raise ValueError("publication requires a registered workspace")

    def verify(self, store, *, html, sheet):
        """Verify both uploaded byte streams against independent registered inputs."""
        expected = self.render(store)
        for key, supplied in (("html", html), ("sheet", sheet)):
            if supplied != expected[key].encode("utf8"):
                raise Refused(
                    "PUBLICATION_MISMATCH", f"{key} differs from the registered publication",
                    "Regenerate the pair from the selected revision and business view", 409,
                )
        return expected["receipt"]

    def render(self, store):
        products = store.checked_products(
            revision=self.revision, context_digest=self.context_digest,
        )
        model = products["model"]
        if not model.get("business"):
            raise Refused("VIEW_UNKNOWN", "No business views", "Select a business revision", 409)
        rows = list(_rows(model["business"], self.view))
        receipt = {
            "format": FORMAT, "revision": self.revision, "context_digest": self.context_digest,
            "view": self.view, "selection_digest": business.digest(rows),
        }
        data = [("Publication", "Value"), *receipt.items(), (), *rows]
        html, sheet = _html(receipt, rows), _sheet(data)
        return {"receipt": {**receipt, "html_sha256": _sha(html), "sheet_sha256": _sha(sheet)},
                "html": html, "sheet": sheet}
