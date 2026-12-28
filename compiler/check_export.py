"""Verify a reader or compare a delivery to an independent registered revision."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import app, html_export
from .model_contract import Refused
from .publication import Publication
from .workspace import Workspace


def _verify(args):
    if args.workspace:
        store = Workspace(args.workspace)
        if not args.revision or not args.context_digest:
            raise ValueError("supply the original --revision and --context-digest")
        if any(v is not None for v in (
            args.view, args.sheet, args.calculation_nodes, args.require_source_for,
        )):
            if not args.view or not args.sheet:
                raise ValueError("a definition register requires both --view and --sheet")
            scope = (json.loads(Path(args.calculation_nodes).read_text(encoding="utf8"))
                     if args.calculation_nodes is not None else [])
            required = (json.loads(Path(args.require_source_for).read_text(encoding="utf8"))
                        if args.require_source_for is not None else ())
            target = Publication(args.workspace, args.revision, args.context_digest, args.view,
                                 calculation_nodes=scope, require_source_for=required)
            return target.verify(
                store, html=Path(args.artifact).read_bytes(), sheet=Path(args.sheet).read_bytes(),
            )
        return store.verify_export(
            args.artifact, revision=args.revision, context_digest=args.context_digest,
        )

    if any(v is not None for v in (args.revision, args.context_digest, args.view, args.sheet,
                                  args.calculation_nodes, args.require_source_for)):
        raise ValueError("publication parameters require --workspace")
    saved = html_export.model(args.artifact)
    checked = json.loads(Path(args.model).read_text(encoding="utf8")) if args.model else saved
    app.check_export(
        args.artifact, checked, language=saved["ui"]["language"], reader_only=args.reader_only,
    )
    return {"reader": "verified", "checked_model_supplied": bool(args.model)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", help="native or packed graph HTML, or a definition register")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--model", help="compare the reader with supplied model JSON")
    mode.add_argument("--reader-only", action="store_true", help="inspect the renderer only")
    mode.add_argument("--workspace", help="trusted operator path to the original model store")
    parser.add_argument("--revision")
    parser.add_argument("--context-digest")
    parser.add_argument("--view", help="business:<compiled view key>")
    parser.add_argument("--sheet", help="paired Excel XML spreadsheet")
    parser.add_argument("--calculation-nodes", help="Operator-approved job/node pairs in JSON")
    parser.add_argument("--require-source-for", help="JSON roots requiring a source path")
    args = parser.parse_args(argv)
    try:
        result = _verify(args)
        print(json.dumps({
            "artifact": str(Path(args.artifact).resolve()), **result,
            "workspace_revision_verified": bool(args.workspace),
            "source_authority_verified": False,
        }))
        return 0
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        print(f"Export refused: {exc}", file=sys.stderr)
        if (isinstance(exc, Refused) and isinstance(exc.recovery, dict)
                and "revision_index" in exc.recovery):
            print(json.dumps(exc.recovery, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
