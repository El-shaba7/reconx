"""CLI entry point for the ReconX Arena backend.

    PYTHONPATH=src:. python -m reconx_arena serve --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import argparse
from pathlib import Path

from reconx.targets import REPO_ROOT

from .adapter import DEFAULT_CONFIG, DEFAULT_RUNS_ROOT, ReconXAdapter
from .api import FRONTEND_DIST, serve
from .run_manager import RunManager


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m reconx_arena")
    sub = parser.add_subparsers(dest="command", required=True)
    serve_p = sub.add_parser("serve", help="run the Arena API and static frontend")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8765)
    serve_p.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    serve_p.add_argument("--registry-dir", default=str(REPO_ROOT / "arena_runs"))
    serve_p.add_argument("--config", default=str(DEFAULT_CONFIG))
    serve_p.add_argument("--static-dir", default=str(FRONTEND_DIST))
    serve_p.add_argument("--max-workers", type=int, default=2)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        runs_root = Path(args.runs_root)
        config_path = Path(args.config)
        adapter = ReconXAdapter(runs_root=runs_root, config_path=config_path)
        manager = RunManager(
            adapter,
            registry_dir=Path(args.registry_dir),
            runs_root=runs_root,
            config_path=config_path,
            max_workers=args.max_workers,
        )
        try:
            serve(manager, host=args.host, port=args.port,
                  static_dir=Path(args.static_dir))
        finally:
            manager.close()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
