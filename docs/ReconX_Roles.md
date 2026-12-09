---
title: ReconX Roles (Track)
tags: [reconx, roles, roadmap, track]
status: draft
date: 2026-12-08
---

# ReconX Roles (Track)

## Overview
- #reconx role map for the requested 12-phase model (C1-C7, A1-A5); repo is source of truth.
- Grounded in `README.md`, `ReconX-Vault/ReconX-Development-Plan.md`, `docs/*`, and `src/reconx/*`.
- Every component is marked `existing`, `partial`, or `proposed`; no invented capabilities/results.
- Plan conflict: authoritative roadmap is linear P1-P8, not C1-C7/A1-A5 (see [[#Standing Gates and Top Risks]]).
- Use this as an execution contract; update only with linked evidence.

## Team Matrix

| Person | Track | Owns (R/A) | Consulted | Informed |
|---|---|---|---|---|
| AI-1 | AI | A1-A5 | C1,C3,C5,C6,C7 | C2,C4 |
| CYB-1 | Cybersecurity | C1-C7 | A1,A2,A4,A5 | A3 |

RACI legend: R=Responsible, A=Accountable, C=Consulted, I=Informed.

| Phase | AI-1 | CYB-1 | Plan P1-P8 map | Status |
|---|---|---|---|---|
| C1 metadata/provenance | C | R/A | P1 | existing (partial) |
| C2 ELF/PE intake | I | R/A | P2 | proposed |
| C3 sandbox/oracle safety | C | R/A | P2 | partial |
| C4 AFL++ | I | R/A | P4 | proposed |
| C5 Ghidra | C | R/A | P5 | proposed |
| C6 Frida | C | R/A | P5 | proposed |
| C7 angr/Z3 | C | R/A | P6 | proposed |
| A1 stabilize core | R/A | C | P1 | existing (partial) |
| A2 evidence pipeline | R/A | C | P3 | existing |
| A3 counterexample ranking | R/A | I | P4 | proposed |
| A4 deterministic planner | R/A | C | P7 | proposed |
| A5 autonomy/product | R/A | C | P8 | proposed |

## AI-1 — AI Track 🧠

Mission: Own Analyst/Implementer behavior, evidence-to-spec reasoning, and deterministic decision logic while preserving ReconX evaluation gates.

> [!info] Scope boundary
> AI-1 owns model/prompt/spec/planner logic only. No Ghidra/Frida/angr/AFL++ claims; repo currently has no RE-tool integrations (`src/reconx/__init__.py`, `README.md`).

| Phase | Stat | Key tasks / deliverable | Acceptance criterion | Deps / handoff |
|---|---|---|---|---|
| A1 stabilize core | existing (partial) | Harden prompts/token/failure taxonomy (`prompts.py`, `arms.py`, `backend.py`); add note in `docs/`. | Repro run: no truncation-induced `NO_CANDIDATE`; `verify` clean. | Dep: none. -> CYB-1. |
| A2 evidence pipeline | existing | Keep ledger->Analyst->spec->Implementer (`ledger.py`, `arms.py`, `prompts.py`); delta notes in `docs/`. | `verify` passes; cex-to-revision chain recorded in `ledger.sqlite`. | Dep: A1,C3. -> CYB-1/A3. |
| A3 cex ranking | proposed | Add ranking policy (`src/reconx/ranking.py`); wire `diff.py`/`arms.py`. | Fixed budget: >=1 more distinct behavioral field than baseline. | Dep: A2,C4. -> A4. |
| A4 planner | proposed | Add seeded planner (`src/reconx/planner.py`); log tool/budget decisions. | Same seed/state => identical tool-call/artifact log. | Dep: A3,C7. -> A5. |
| A5 autonomy | proposed | Add orchestrated CLI/API run+report surface (`src/reconx/`, `docs/`); no GUI claim yet. | Reproducible multi-binary run with complete provenance/report bundle. | Dep: A4 + security audit. -> CYB-1. |

Phase checklist (AI-1):
- [ ] A1: record truncation/failure taxonomy delta (`docs/` note + tests).
- [ ] A2: preserve claim/evidence invariants (`src/reconx/ledger.py`).
- [ ] A3: define ranking contract before coding (`docs/` contract update).
- [ ] A4: make planner replay deterministic (seeded, logged).
- [ ] A5: package run/report flow without weakening gates.

## CYB-1 — Cybersecurity Track 🛡️

Mission: Own binary intake, oracle/sandbox safety, and RE-tool evidence adapters with provenance-preserving, auditable outputs.

> [!warning] Current reality
> Only in-repo C targets + local execution exist (`targets.py`, `observe.py`). ELF/PE intake, AFL++, Ghidra, Frida, angr/Z3 are `proposed` (absent in `src/reconx/`).

| Phase | Stat | Key tasks / deliverable | Acceptance criterion | Deps / handoff |
|---|---|---|---|---|
| C1 metadata/provenance | existing (partial) | Extend target metadata/provenance (`targets.py`, `provenance.py`); schema note in `docs/`. | `preflight`/`verify` show complete metadata + hashes. | Dep: none. -> C2/A1. |
| C2 ELF/PE intake | proposed | Add authorized intake/ABI parser (`src/reconx/intake.py`); intake contract in `docs/`. | 3 unseen authorized ELF/PE samples load with declared ABI/protocol. | Dep: C1. -> C3/C5. |
| C3 sandbox/oracle | partial | Harden isolation (`observe.py`: policy/FS/exec limits/audit log); threat note in `docs/`. | Same input => repeatable output; forbidden access blocked. | Dep: C2. -> A2/C4/C6. |
| C4 AFL++ | proposed | Add AFL++ harness/corpus adapter (`src/reconx/fuzz/`); normalize to cex schema. | Fixed-budget run stores reproducible crash/non-match inputs. | Dep: C3. -> A3. |
| C5 Ghidra | proposed | Add headless exporter (`tools/ghidra/`) + parser (`src/reconx/evidence/ghidra.py`). | 2 citable static evidence types land in ledger with provenance. | Dep: C2,A2. -> C7. |
| C6 Frida | proposed | Add Frida trace adapter (`src/reconx/evidence/frida.py`); sandbox-safe policy. | One target trace captured with provenance; no policy violation. | Dep: C3,A2. -> A4. |
| C7 angr/Z3 | proposed | Add symbolic adapter (`src/reconx/evidence/symbolic.py`, angr/Z3), bounded solver. | One unresolved mismatch closed by solver input recorded in ledger. | Dep: C5,A2. -> A4. |

Phase checklist (CYB-1):
- [ ] C1: document metadata fields and provenance hash sources.
- [ ] C2: define ELF/PE intake ABI/protocol contract before parser code.
- [ ] C3: record sandbox limits and denied-action behavior.
- [ ] C4: normalize AFL++ findings to counterexample schema.
- [ ] C5-C7: emit citable evidence only; never raw tool dumps to Implementer.

## Shared Contracts

| Contract | Owner | Reviewer | Ver. | Change rule |
|---|---|---|---|---|
| Oracle I/O + normalization (`observe.py`, `diff.py`) | CYB-1 | AI-1 | v0 | PR + fixture diff; no silent semantic change. |
| Evidence schema/ledger (`ledger.py`) | AI-1 | CYB-1 | v0 | Migration note + `verify`/tests; append-only history. |
| Counterexample format (`diff.py`, `runner.py`) | CYB-1 | AI-1 | v0 | Schema bump + golden sample update. |
| Spec/delta protocol (`prompts.py`, `arms.py`) | AI-1 | CYB-1 | v0 | Version bump; keep old parser readable. |
| Tool orchestration/provenance (`provenance.py`, `verify.py`) | CYB-1 | AI-1 | v0 | Change log in `docs/`; `preflight`+`verify` green. |

## Dependency Graph

```mermaid
%% img: reconx_roles_assets/deps.png
flowchart LR
  subgraph AI[AI Track]
    A1[A1 Stabilize core\nexisting]
    A2[A2 Evidence pipeline\nexisting/partial]
    A3[A3 Counterexample ranking\nproposed]
    A4[A4 Deterministic planner\nproposed]
    A5[A5 Autonomy/product\nproposed]
  end
  subgraph CYB[Cyber Track]
    C1[C1 Target metadata/provenance\nexisting]
    C2[C2 ELF/PE intake\nproposed]
    C3[C3 Sandbox/oracle safety\npartial]
    C4[C4 AFL++\nproposed]
    C5[C5 Ghidra\nproposed]
    C6[C6 Frida\nproposed]
    C7[C7 angr/Z3\nproposed]
  end

  C1 --> C2 --> C3 --> C4
  C2 --> C5
  C3 --> C6
  C5 --> C7
  A1 --> A2 --> A3 --> A4 --> A5
  C3 --> A2
  A2 --> C5
  A2 --> C6
  A2 --> C7
  C4 --> A3
  C7 --> A4
  A4 -. security audit .-> A5

  classDef existing fill:#1f6f43,stroke:#8fd19e,color:#f4fff7;
  classDef partial fill:#8a5a00,stroke:#ffd38a,color:#fffaf0;
  classDef proposed fill:#5a1f1f,stroke:#f2a6a6,color:#fff5f5;
  class A1,A2,C1 existing;
  class C3 partial;
  class A3,A4,A5,C2,C4,C5,C6,C7 proposed;
```

## Standing Gates and Top Risks

> [!warning] Conflict and risk gate
> Plan/repo conflicts are flagged, not silently resolved. Mock runs are NON-EXPERIMENTAL; `status=ok` is execution-only.

Gates (from repo/plan):
- [ ] Run `preflight` before runs; refuse dirty/overlapping output assumptions (`preflight.py`, `verify.py`).
- [ ] Open held-out only in `eval` (`evaluate.py`); keep split manifests immutable.
- [ ] `verify` must pass before any claim (`verify.py`); report ITT/complete-case separately (`report.py`).
- [ ] Keep provenance/fingerprints current (`provenance.py`, `docs/PREREGISTERED_PROTOCOL.json`).
- [ ] No "Proved" claims; ledger statuses only `Unknown/Supported/Refuted` (`ledger.py`).

Top risks:
- [ ] **Plan conflict:** authoritative roadmap is P1-P8 linear; requested C1-C7/A1-A5 is a remap, not plan-native.
- [ ] **Missing RE stack:** Ghidra/Frida/angr/Z3/AFL++/ELF-PE intake absent in `src/reconx/`.
- [ ] **Safety gap:** sandbox is rlimits+timeout+env only (`observe.py`), no namespace/seccomp isolation.
- [ ] **Model nondeterminism:** endpoint non-deterministic at temp 0; truncation/call budgets bind asymmetrically.
- [ ] **Evidence limit:** current C-vs-B measures implemented policy/resource asymmetry (A1/P1 decisions), not isolated mediation.
