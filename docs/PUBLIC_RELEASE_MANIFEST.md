# Public Release Manifest

Curated public release for `YMA0G0/reconx` (MIT). This manifest records what was included/excluded from `<original-workspace-root>` (baseline `b60d32e`, dirty working tree preserved).

## Included
- `src/reconx/*.py` — ReconX package source (CLI, runner, arms, ledger, generator, observe/diff, backends, evaluate/report/verify/preflight/provenance, targets/prompts/config).
- `tests/*.py` — pytest suite (18 modules + conftest).
- `targets/*.c` — five C reference targets (`pktdec`, `binint`, `rld`, `cksum`, `kvparse`).
- `config/pilot.json`, `config/smoke.json`, `config/pilot-slice.json` — primary/smoke/diagnostic configs.
- `README.md` — project overview (MVP scope, A/B/C arms, workflow, Evidence Ledger, install/run, validation, limitations/future work).
- `docs/INTERNAL_IMPLEMENTATION_AUDIT.md` — verified implementation audit.
- `docs/ARCHITECTURE.md`, `docs/AGENT_WORKFLOW.md`, `docs/DATA_FLOW.md` — technical architecture/workflow/data-flow docs (completed).
- `docs/EXPERIMENT_DESIGN.md`, `docs/PREREGISTERED_PROTOCOL.json`, `docs/BC_V6_PROTOCOL_FREEZE.json` — protocol/design records.
- `docs/PI_BACKEND.md` — Pi backend note.
- `docs/DECISION_MEMOS_PENDING_APPROVAL.md`, `docs/DIAGNOSTIC_V5_EVIDENCE_FAILURES.md` — existing decision/diagnostic records (non-evidential diagnostics labeled as such in content).
- `docs/ReconX_Roles.md`, `docs/reconx_roles_assets/` — existing role writeup/assets.
- `pyproject.toml`, `.gitignore`, `LICENSE` (MIT, Copyright (c) 2026 Youssef Magdy).
- `docs/PUBLIC_RELEASE_MANIFEST.md` — this manifest.

## Excluded (intentional)
- `.secrets/` (local credentials/tokens; gitignored, never published).
- `runs/` (generated experiment artifacts; may contain local absolute paths/logs; non-source).
- `build/` (compiled binaries).
- `ReconX-Vault/` (personal Obsidian vault/dev-plan material).
- `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`, `*.egg-info/` (caches/metadata).
- `.env`/env files (none found; pattern excluded by .gitignore).
- `md2pdf.py` (local utility; not required to run ReconX; contained local path).
- `docs/ReconX_Roles.tex/.aux/.log/.out/.pdf` (LaTeX build artifacts; contained/local-build metadata; markdown+assets kept).
- Internal pilot variant configs (`pilot-bc-*`, `pilot-armc-*`) not required for MVP reproduction.
- Temporary worktrees `/tmp/opencode/reconx-wt/*` and local audit/temp files.
- Any untracked personal/local files not on allowlist.

## Sanitization / safety
- Absolute workspace path strings (`<original-workspace-root>`) were replaced with `.` in release-copy docs where present.
- No secret values were printed; tracked/history scan found no tracked credentials. Test fixtures containing synthetic key-like strings remain in tests (not real credentials).

## Validation (run in release copy)
- `PYTHONPATH=src python -m reconx build` — PASS (5 targets built).
- `PYTHONPATH=src python -m pytest tests/ -q` — PASS (327 passed).
- `PYTHONPATH=src python -m reconx smoke --runs-root /tmp/reconx-public-smoke` — PASS, decision `NON-EXPERIMENTAL` (mock pipeline check only; not real experimental evidence).
