"""Read-only inspection of actual ReconX run artifacts.

Nothing here invents a metric. A field is present only when the corresponding
artifact exists; held-out results are exposed separately and are never merged
into refinement data.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

CELL_ARM = "B"
CELL_REP = 0


def read_json(path: str | Path) -> dict[str, Any] | None:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def cell_dir(run_dir: str | Path, target: str) -> Path:
    return Path(run_dir) / target / f"arm{CELL_ARM}_rep{CELL_REP}"


def _sha256(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def list_candidates(run_dir: str | Path, target: str) -> list[dict[str, Any]]:
    cand_dir = cell_dir(run_dir, target) / "candidates"
    out: list[dict[str, Any]] = []
    if not cand_dir.is_dir():
        return out
    for path in sorted(cand_dir.glob("round*_*.c")):
        stem = path.stem  # round<N>_<tag>
        try:
            round_part, tag = stem.split("_", 1)
            rnd = int(round_part.removeprefix("round"))
        except (ValueError, AttributeError):
            rnd = None
            tag = stem
        out.append({
            "name": path.name,
            "round": rnd,
            "tag": tag,
            "size": path.stat().st_size,
            "sha256": _sha256(path),
            "path": str(path.relative_to(cell_dir(run_dir, target))),
        })
    out.sort(key=lambda c: (c["round"] if c["round"] is not None else 10**9,
                            c["name"]))
    return out


def read_candidate(run_dir: str | Path, target: str, name: str) -> dict[str, Any] | None:
    if "/" in name or "\\" in name or name.startswith("."):
        return None
    path = cell_dir(run_dir, target) / "candidates" / name
    if not path.is_file():
        return None
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return {
        "name": name,
        "sha256": _sha256(path),
        "source": source,
        "chars": len(source),
    }


def _ledger_rows(run_dir: Path, target: str) -> dict[str, dict[str, Any]]:
    db = run_dir / "ledger.sqlite"
    run_id = f"{target}_arm{CELL_ARM}_rep{CELL_REP}"
    if not db.is_file():
        return {}
    try:
        uri = f"file:{db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT cex_id, disclosed, disclosed_round, recurrence, status "
                "FROM counterexamples WHERE run_id=?",
                (run_id,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return {
        str(r[0]): {
            "disclosed": bool(r[1]),
            "disclosed_round": r[2],
            "recurrence": int(r[3]),
            "status": r[4],
        }
        for r in rows
    }


def list_counterexamples(run_dir: str | Path, target: str) -> list[dict[str, Any]]:
    run_dir = Path(run_dir)
    cex_dir = cell_dir(run_dir, target) / "counterexamples"
    ledger = _ledger_rows(run_dir, target)
    out: list[dict[str, Any]] = []
    if not cex_dir.is_dir():
        return out
    for path in sorted(cex_dir.glob("*.json")):
        data = read_json(path)
        if not data:
            continue
        cex_id = str(data.get("cex_id") or path.stem)
        meta = ledger.get(cex_id, {})
        out.append({
            "cex_id": cex_id,
            "round": data.get("round"),
            "fields": data.get("fields") or [],
            "input_hex": data.get("input_hex"),
            "oracle": data.get("oracle"),
            "candidate": data.get("candidate"),
            "recurring": bool(data.get("recurring")),
            "disclosed": bool(meta.get("disclosed", False)),
            "disclosed_round": meta.get("disclosed_round"),
            "recurrence": int(meta.get("recurrence", 0)),
            "status": meta.get("status"),
            "artifact": str(path.relative_to(cell_dir(run_dir, target))),
        })
    out.sort(key=lambda c: (c["round"] if c["round"] is not None else 10**9,
                            c["cex_id"]))
    return out


def build_artifacts(run_dir: str | Path, target: str) -> dict[str, Any]:
    """Return the evidence view for one Arena run. Missing artifacts stay null."""
    run_dir = Path(run_dir)
    cell = cell_dir(run_dir, target)
    run_result = read_json(cell / "run_result.json")
    eval_result = read_json(cell / "eval.json")
    config = read_json(run_dir / "experiment_config.json")
    summary = read_json(run_dir / "experiment_summary.json")
    candidates = list_candidates(run_dir, target)
    counterexamples = list_counterexamples(run_dir, target)

    held_out = None
    if eval_result:
        held_out = {
            "result": eval_result.get("result"),
            "scoring": eval_result.get("scoring"),
            "heldout_n": eval_result.get("heldout_n"),
            "final": eval_result.get("final"),
            "terminal_candidate": eval_result.get("terminal_candidate"),
            "rounds": eval_result.get("rounds"),
            "oracle_execs": eval_result.get("oracle_execs"),
            "candidate_execs": eval_result.get("candidate_execs"),
        }

    return {
        "run_dir": str(run_dir),
        "cell_dir": str(cell),
        "target": target,
        "arm": CELL_ARM,
        "rep": CELL_REP,
        "run_result": run_result,
        "experiment_config": config,
        "experiment_summary": summary,
        "candidates": candidates,
        "counterexamples": counterexamples,
        "held_out": held_out,
        "operational": {
            "artifact_present": run_result is not None,
            "status": (run_result or {}).get("status"),
            "outcome": (run_result or {}).get("outcome"),
            "rounds_used": (run_result or {}).get("rounds_used"),
            "model_calls": (run_result or {}).get("model_calls"),
            "oracle_execs": (run_result or {}).get("oracle_execs"),
            "candidate_execs": (run_result or {}).get("candidate_execs"),
        },
        "compilation": {
            "final_candidate_compiles": (run_result or {}).get("final_candidate_compiles"),
            "compile_attempts": (run_result or {}).get("compile_attempts"),
            "compile_failures": (run_result or {}).get("compile_failures"),
            "diagnostics": (run_result or {}).get("compile_diagnostics"),
        },
        "differential": {
            "counterexamples_recorded": (run_result or {}).get("counterexamples_recorded"),
            "counterexamples_disclosed": (run_result or {}).get("counterexamples_disclosed"),
            "recorded": len(counterexamples),
            "disclosed": sum(1 for c in counterexamples if c["disclosed"]),
        },
        "held_out_behavioral_agreement": held_out,
        "disclosure": {
            "note": (
                "Operational completion, compilation success, differential testing "
                "and held-out behavioral agreement are separate facts. "
                "status=ok is never proof of behavioral correctness."
            ),
            "held_out_evaluated": held_out is not None,
            "held_out_exposed_to_implementer": False,
        },
    }
