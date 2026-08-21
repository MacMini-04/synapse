"""Command-line entry point for read-only document catalog pilots."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from . import DocumentCatalog, HashMode, emit_wiki_scaffold


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="synapse-catalog")
    subcommands = parser.add_subparsers(dest="command", required=True)
    inventory = subcommands.add_parser(
        "inventory-local",
        help="Inventory a local directory without moving or renaming source files.",
    )
    inventory.add_argument("source")
    inventory.add_argument("--catalog", required=True)
    inventory.add_argument("--wiki-id", required=True)
    inventory.add_argument(
        "--hash-mode",
        choices=[mode.value for mode in HashMode],
        default=HashMode.NONE.value,
    )
    inventory.add_argument("--source-authority", default=None)
    inventory.add_argument("--manifest", default=None)
    inventory.add_argument("--wiki-path", default=None)
    inventory.add_argument("--domain", default="Enterprise documents")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command != "inventory-local":  # pragma: no cover
        raise ValueError(args.command)
    source_root = Path(args.source).expanduser().resolve()
    state_paths = [Path(args.catalog)]
    if args.manifest:
        state_paths.append(Path(args.manifest))
    if args.wiki_path:
        state_paths.append(Path(args.wiki_path))
    for state_path in state_paths:
        resolved = state_path.expanduser().resolve()
        if resolved == source_root or source_root in resolved.parents:
            raise ValueError("catalog, manifest, and wiki paths must be outside the source root")
    with DocumentCatalog(args.catalog) as catalog:
        result = catalog.inventory_local(
            args.source,
            wiki_id=args.wiki_id,
            hash_mode=HashMode(args.hash_mode),
            source_authority=args.source_authority,
        )
        if args.manifest:
            catalog.export_manifest(args.manifest, wiki_id=args.wiki_id)
        if args.wiki_path:
            emit_wiki_scaffold(
                args.wiki_path,
                catalog.list_observations(wiki_id=args.wiki_id),
                domain=args.domain,
            )
    output = {
        **asdict(result),
        "catalog": str(Path(args.catalog)),
        "manifest": str(Path(args.manifest)) if args.manifest else None,
        "wiki_path": str(Path(args.wiki_path)) if args.wiki_path else None,
        "hash_mode": args.hash_mode,
        "mutated_sources": False,
    }
    print(json.dumps(output, sort_keys=True))
    return 0 if not result.errors else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
