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

from .targets import DEFAULT_BIN_DIR, REPO_ROOT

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


def target_binaries(target_info: dict[str, Any] | None = None,
                    bin_dir: Path | None = None) -> dict[str, Any]:
    """sha256 of every oracle binary, reusing build_targets' hash algorithm.

    ``target_info`` is the mapping returned by ``targets.build_targets``; when
    omitted the existing binaries are hashed directly so the identity is still
    recorded for a run that did not rebuild them.
    """
    out: dict[str, Any] = {"available": True, "bin_dir": None,
                           "targets": {}, "missing": []}
    if target_info:
        out["bin_dir"] = str(bin_dir or DEFAULT_BIN_DIR)
        for tid, info in sorted(target_info.items()):
            out["targets"][tid] = {"sha256": info.get("sha256"),
                                   "stripped": info.get("stripped")}
        return out
    directory = Path(bin_dir or DEFAULT_BIN_DIR)
    out["bin_dir"] = str(directory)
    for tid in sorted({p.name for p in directory.glob("*") if p.is_file()}):
        out["targets"][tid] = {"sha256": _sha256_file(directory / tid),
                               "stripped": None}
    if not out["targets"]:
        out["available"] = False
        out["missing"] = [tid for tid in _declared_targets() if
                          not (directory / tid).exists()]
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
            root: Path | None = None) -> dict[str, Any]:
    """Full provenance block for ``experiment_config.json``."""
    return {
        "schema": "recon-provenance-v1",
        "source_fingerprint": source_fingerprint(root),
        "git": git_state(root),
        "compiler": compiler_identity(cc),
        "runtime": runtime_identity(),
        "targets": target_binaries(target_info),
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