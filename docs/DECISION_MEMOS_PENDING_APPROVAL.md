# Decision memos (recorded)

**Status: BOTH MEMOS DECIDED — Memo 1 = `A1`, Memo 2 = `P1`, recorded 2026-10-16.**

**The preregistration is NOT yet approved for launch.** These decisions settle
two scientific questions; final human approval of the preregistration, and the
launch authorisation itself, remain outstanding. See *Remaining approval
requirements* at the end of this file.

This file is the audit trail: the original question, the options considered and
their consequences are retained below next to the recorded decision, so the
reasoning stays inspectable. `docs/EXPERIMENT_DESIGN.md` carries the same
choices in the normative protocol text.

---

## Memo 1 — How the C−B contrast is to be read

### Question

Is `C − B` intended to estimate

* **(a)** the effect of Evidence Ledger mediation **under equal nominal
  budgets and the implemented per-arm algorithm**, or
* **(b)** the effect of mediation **at equal realized compute / call usage**?

### What the code actually does (verified by inspection)

* Both arms receive ≤3 refinement rounds and ≤3 new counterexamples per round.
* Arm B dispatches **1** model call per refinement round; Arm C dispatches
  **2** (analyst, then implementer) — `src/reconx/arms.py`.
* Maximum dispatchable calls: A ≤ 2, B ≤ 7, C ≤ 11. The shared ≤12-call ceiling
  is therefore reachable only by C.
* There is **no total-token budget** — only the per-call cap of 16384 — so C
  also consumes more tokens and more wall clock than B at the same nominal
  rounds.
* The shared 900 s wall clock binds asymmetrically: a C run that reaches it
  stops refining with fewer effective rounds (still yielding a valid earlier
  terminal candidate, never a zero).

### Consequence

The experiment as implemented **cannot** support option (b): nothing equalises
realized calls, tokens or wall clock across arms. Option (a) is what the data
would support.

### Options for the reviewer

| Option | Meaning | Implication |
|---|---|---|
| **A1 (recommended)** | Adopt (a): C−B measures the mediation effect of the implemented policy at equal *nominal* rounds/counterexamples, with realized resource usage reported beside every contrast | No code or budget change. `EXPERIMENT_DESIGN.md` §4.2 already states this and flags the asymmetry |
| A2 | Adopt (b) | **Requires new work**: a second equal-compute arm (e.g. C with a halved round budget, or B granted a second call per round), a new frozen budget, and a re-derivation of the decision rules. Out of scope for this pilot |
| A3 | Reframe C−B as descriptive only | Weakens rule 3/4, which currently use C−B in the GO and PARTIAL GO thresholds |

### Decision — RECORDED: A1 (2026-10-16)

`C − B` compares **the implemented arm policies under equal nominal budgets and
the existing per-arm algorithm**.

It explicitly **does NOT** estimate the isolated effect of Evidence Ledger
mediation at equal realized compute / call / token usage.

Realized resource consumption (model calls, tokens, wall clock) must be
reported alongside every contrast, so that a reader can see the realized
asymmetry rather than assume it away.

```
C-B interpretation : A1  (decided)
date               : 2026-10-16
decided by         : ____________________   (left blank - not provided)
```

---

## Memo 2 — Uncertainty reporting and multiplicity

### Question

Is the confirmatory study

* **(P)** a **pilot-scale decision-heuristic** comparison that reports
  descriptive paired target-level contrasts and **no** inferential p-values or
  confidence intervals; or
* **(I)** an **inferential** study, in which case the full analysis plan must be
  written and frozen before launch?

### What the protocol currently says

* Rules 2–6 of `EXPERIMENT_DESIGN.md` §7 are labelled "pilot heuristics"; §8
  states decisions are indicative.
* The only preregistered quantification is the rule-2 stability guard: per-rep
  macro std > 15 pp ⇒ INCONCLUSIVE, computed over **2** replications
  (`report.py`, `statistics.pstdev` over 2 values).
* No interval, test, resampling scheme or multiplicity correction is
  preregistered.
* Three paired contrasts are evaluated (C−A, B−A, C−B) plus three
  target-level win counts, with no family-wise treatment.

### Constraints a human should weigh (not recommendations)

* With 5 targets and 2 replications per cell, the per-target mean rests on two
  observations; a single target can move a macro difference substantially.
* The GO rule already requires C to beat A on ≥3 of 5 targets, which limits
  (but does not eliminate) single-target artefacts.
* The held-out pool per cell is fixed and finite (200 inputs), so per-cell
  agreement is a deterministic quantity; the only stochasticity is the model,
  captured by the 2 replications.
* Relabelling the existing thresholds as "statistically significant" would be
  incorrect and is explicitly forbidden by §7.1 as written.

### Options for the reviewer

| Option | Meaning | Implication |
|---|---|---|
| **P1 (recommended)** | Adopt (P): keep the existing thresholds as operational decision heuristics unchanged; report C−A, B−A, C−B and the win counts descriptively, with per-arm realized usage beside them; make **no** significance claim | No threshold or code change. Already the state of §7.1 |
| P2 | Adopt (P) **and** additionally preregister a descriptive uncertainty display (e.g. per-target spread and the range of the paired differences), explicitly labelled descriptive | Small reporting addition; no inferential claim |
| I1 | Adopt (I): a real inferential analysis is intended | **Requires** a new frozen analysis plan: unit of analysis, test, interval method, multiplicity handling, and how 5 targets / 2 reps are treated. Must be written and approved before launch; thresholds in §7 would need restating so that the inferential result and the decision rule cannot disagree |

### Decision — RECORDED: P1 (2026-10-16)

This is a **pilot-scale decision-heuristic comparison**.

* `C − A`, `B − A`, `C − B` and the target-level win counts are reported
  **descriptively**, with realized resource usage reported alongside them.
* **No inferential p-values or confidence intervals** are to be produced, and
  the pre-registered thresholds must **not** be described as statistical
  significance.
* The existing `GO` / `NO-GO` / `INCONCLUSIVE` thresholds remain **unchanged**.

```
uncertainty policy : P1  (decided)
date               : 2026-10-16
decided by         : ____________________   (left blank - not provided)
```

---

## What is *not* open

These are already frozen and are **not** reopened by these memos:

* the arms, targets, held-out set, primary metric and ITT denominator;
* the terminal-candidate rule and all failure scoring (§9);
* every budget, including `max_tokens = 16384` and the ≤12-call ceiling;
* the no-retry / no-reseed / no-refund / no-exclusion rules;
* the GO / NO-GO / INCONCLUSIVE thresholds themselves.

## Remaining approval requirements

Recording A1 and P1 does **not** approve the preregistration. Still required
of a human, before any launch:

1. Review and approve `docs/EXPERIMENT_DESIGN.md` as the frozen confirmatory
   protocol (including the newly added §4.1, §4.2, §4.3, §7.1 and the
   reproducibility-binding paragraph).
2. Fill in the `decided by` field above for each memo (left blank here; no
   decision-maker was provided and none has been invented).
3. Decide whether the uncommitted working tree is acceptable, given that the
   recorded `source_fingerprint` — not a Git commit — is currently the
   authoritative binding (preflight reports `git_dirty=True`).
4. Authorise the launch itself. Until then the repository stays at
   `READY_FOR_PREREGISTRATION_REVIEW`.