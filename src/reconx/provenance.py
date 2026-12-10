"""Run provenance: bind an experiment to an exact code, compiler and runtime state.

Everything here is read-only and offline: it inspects the working tree, the
frozen preregistration file and the local toolchain. It performs no network
call, reads no credential and records **no environment variable**, so the
result is safe to persist in an artifact.

Honesty rules (a missing fact is recorded as unavailable, never invented):

* if no Git repository is present, or ``git`` is missing, ``git.available`` is
  ``false`` and ``commit`` is ``None`` - a revision is never fabricated;
* the deterministic ``source_fingerprint`` always exists and is the binding
  used by ``reconx verify``, so an uncommitted tree is still reproducible;
* compiler and target-binary identity are recorded only when they can be
  determined locally.
"""

from __future__ import annotations

import hashlib
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import PROMPT_VERSION
from .observe import EXE_SUFFIX
from .planner import PLANNER_VERSION
from .targets import DEFAULT_BIN_DIR, REPO_ROOT, inspect_binary
from .tool_agents import TOOL_AGENTS_VERSION
from .tournament import TOURNAMENT_VERSION

# Directories/files whose bytes fully determine an experiment's code.
FINGERPRINT_ROOTS = ("src", "config")
FINGERPRINT_SUFFIXES = (".py", ".json")

TREE_ALGORITHM = "sha256-tree-v1"
GIT_TIMEOUT_S = 5
COMPILER_TIMEOUT_S = 10


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_fingerprint(root: Path | None = None) -> dict[str, Any]:
    """Deterministic fingerprint of the code+config that defines an experiment.

    Algorithm ``sha256-tree-v1``: every ``*.py`` / ``*.json`` file under the
    fingerprint roots is hashed individually, then the sorted
    ``"<relpath>\\0<filehash>\\n"`` lines are hashed together. Independent of
    filesystem order, timestamps and untracked-vs-tracked status.
    """
    root = Path(root or REPO_ROOT)
    files: list[tuple[str, str]] = []
    for name in FINGERPRINT_ROOTS:
        base = root / name
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if path.is_file() and path.suffix in FINGERPRINT_SUFFIXES:
                rel = path.relative_to(root).as_posix()
                files.append((rel, _sha256_file(path)))
    files.sort()
    digest = hashlib.sha256()
    for rel, file_hash in files:
        digest.update(rel.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\n")
    return {"algorithm": TREE_ALGORITHM,
            "roots": list(FINGERPRINT_ROOTS),
            "suffixes": list(FINGERPRINT_SUFFIXES),
            "n_files": len(files),
            "fingerprint": digest.hexdigest(),
            "files": {rel: h for rel, h in files}}


def git_state(root: Path | None = None) -> dict[str, Any]:
    """Best-effort Git revision. Never fabricated when unavailable."""
    root = Path(root or REPO_ROOT)
    out: dict[str, Any] = {"available": False, "commit": None,
                           "branch": None, "dirty": None, "error": None}
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
            timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        out["error"] = f"git unavailable: {type(exc).__name__}"
        return out
    if proc.returncode != 0:
        out["error"] = "not a git repository"
        return out
    out["available"] = True
    out["commit"] = proc.stdout.decode("ascii", "replace").strip() or None
    for key, args in (("branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]),
                      ("dirty", ["git", "status", "--porcelain"])):
        try:
            p = subprocess.run(args, cwd=root, capture_output=True,
                               timeout=GIT_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if p.returncode != 0:
            continue
        text = p.stdout.decode("utf-8", "replace")
        if key == "branch":
            out["branch"] = text.strip() or None
        else:
            out["dirty"] = bool(text.strip())
    return out


def compiler_identity(cc: str | None = None) -> dict[str, Any]:
    """Compiler path and version banner (never invented)."""
    requested = cc or "gcc"
    out: dict[str, Any] = {"requested": requested, "path": None,
                           "version": None, "available": False}
    import shutil
    path = shutil.which(requested)
    if path is None and requested == "gcc":
        path = shutil.which("cc")
    if path is None:
        return out
    out["path"] = path
    out["available"] = True
    try:
        proc = subprocess.run([path, "--version"], capture_output=True,
                              timeout=COMPILER_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        out["version"] = f"unavailable: {type(exc).__name__}"
        return out
    first = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    out["version"] = first[0].strip() if first else None
    return out


def runtime_identity() -> dict[str, Any]:
    """Interpreter and platform identity (no hostname, no environment)."""
    return {
        "python": sys.version.split()[0],
        "implementation": platform.python_implementation(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
    }


def _metadata_record(meta: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {
        "format": meta.get("format"),
        "arch": meta.get("arch"),
        "size_bytes": meta.get("size_bytes"),
        "stripped": meta.get("stripped"),
        "sha256": meta.get("sha256"),
    }
    if meta.get("error") is not None:
        record["error"] = meta["error"]
    return record


def _resolve_target_binary(directory: Path, tid: str) -> Path | None:
    candidates = [directory / f"{tid}{EXE_SUFFIX}"]
    if EXE_SUFFIX:
        candidates.append(directory / tid)
    else:
        candidates.append(directory / f"{tid}.exe")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def target_binaries(target_info: dict[str, Any] | None = None,
                    bin_dir: Path | None = None) -> dict[str, Any]:
    """Metadata and sha256 of every oracle binary.

    ``target_info`` is the mapping returned by ``targets.build_targets``; when
    omitted, existing binaries in ``bin_dir`` are inspected directly via pure-
    stdlib header parsing so format, architecture, size, stripped status, and
    sha256 are always recorded deterministically.
    """
    declared = _declared_targets()
    out: dict[str, Any] = {"available": True, "bin_dir": None,
                           "targets": {}, "missing": []}
    if target_info:
        out["bin_dir"] = str(bin_dir or DEFAULT_BIN_DIR)
        for tid, info in sorted(target_info.items()):
            needs_inspect = any(
                info.get(k) is None
                for k in ("format", "arch", "size_bytes", "stripped", "sha256")
            )
            if needs_inspect and info.get("path"):
                inspected = inspect_binary(
                    info["path"], stripped_hint=info.get("stripped")
                )
                merged = {**inspected, **{k: v for k, v in info.items() if v is not None}}
                out["targets"][tid] = _metadata_record(merged)
            else:
                out["targets"][tid] = _metadata_record(info)
        out["missing"] = [tid for tid in declared if tid not in out["targets"]]
        out["available"] = bool(out["targets"])
        return out

    directory = Path(bin_dir or DEFAULT_BIN_DIR)
    out["bin_dir"] = str(directory)
    matched_paths: set[Path] = set()
    if directory.is_dir():
        for tid in declared:
            found = _resolve_target_binary(directory, tid)
            if found is not None:
                matched_paths.add(found.resolve())
                out["targets"][tid] = _metadata_record(inspect_binary(found))
        for p in sorted(directory.glob("*")):
            if not p.is_file() or p.resolve() in matched_paths:
                continue
            key = p.stem if (p.suffix.lower() == ".exe" and p.stem in declared) else p.name
            if key not in out["targets"]:
                out["targets"][key] = _metadata_record(inspect_binary(p))
    out["missing"] = [tid for tid in declared if tid not in out["targets"]]
    if not out["targets"]:
        out["available"] = False
    return out


def _declared_targets() -> list[str]:
    try:
        from .targets import TARGET_IDS
        return sorted(TARGET_IDS)
    except (ImportError, AttributeError):  # pragma: no cover - defensive
        return []


def preregistration(path: Path | None = None) -> dict[str, Any]:
    """Identity of the frozen protocol file this run claims to follow."""
    if path is None:
        from .verify import PREREG_PATH
        path = PREREG_PATH
    path = Path(path)
    if not path.is_file():
        return {"available": False, "path": path.name, "sha256": None,
                "protocol_version": None}
    try:
        data = __import__("json").loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"available": False, "path": path.name, "sha256": None,
                "protocol_version": None}
    return {"available": True, "path": path.name,
            "sha256": _sha256_file(path),
            "protocol_version": data.get("protocol_version")}


def collect(target_info: dict[str, Any] | None = None, cc: str | None = None,
            root: Path | None = None,
            bin_dir: Path | None = None) -> dict[str, Any]:
    """Full provenance block for ``experiment_config.json``."""
    return {
        "schema": "recon-provenance-v1",
        "prompt_version": PROMPT_VERSION,
        "multi_agent_versions": {
            "tool_agents": TOOL_AGENTS_VERSION,
            "planner": PLANNER_VERSION,
            "tournament": TOURNAMENT_VERSION,
        },
        "source_fingerprint": source_fingerprint(root),
        "git": git_state(root),
        "compiler": compiler_identity(cc),
        "runtime": runtime_identity(),
        "targets": target_binaries(target_info, bin_dir=bin_dir),
        "preregistration": preregistration(),
    }


def run_block(block: dict[str, Any] | None) -> dict[str, Any]:
    """Compact per-run provenance stored in ``run_result.json``.

    Carries only the binding facts; the full block (compiler, runtime, target
    hashes) stays once in ``experiment_config.json``.
    """
    block = block or {}
    sf = block.get("source_fingerprint") or {}
    git = block.get("git") or {}
    prereg = block.get("preregistration") or {}
    compiler = block.get("compiler") or {}
    return {
        "schema": block.get("schema"),
        "prompt_version": block.get("prompt_version"),
        "source_fingerprint": sf.get("fingerprint"),
        "git_commit": git.get("commit"),
        "git_dirty": git.get("dirty"),
        "preregistration_sha256": prereg.get("sha256"),
        "compiler_version": compiler.get("version"),
        "experiment_provenance": "experiment_config.json",
    }


REQUIRED_EXPERIMENT_KEYS = ("schema", "source_fingerprint", "git", "compiler",
                            "runtime", "targets", "preregistration")
REQUIRED_FINGERPRINT_KEYS = ("algorithm", "n_files", "fingerprint")