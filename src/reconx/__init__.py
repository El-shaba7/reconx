"""reconx: Counterexample-Guided Agentic Reconstruction - minimal go/no-go experiment.

SCOPE (MVP): black-box oracle-guided reconstruction only.
No Ghidra, angr, Z3, fuzzing, planning agents, or equivalence proofs.
"""

__version__ = "0.1.0"

# Canonical prompt-contract version recorded in run artifacts, ledger, and provenance.
PROMPT_VERSION = "recon-prompts-v6"

# Arms
ARM_A = "A"  # direct one-shot baseline
ARM_B = "B"  # naive counterexample feedback loop
ARM_C = "C"  # ledger-mediated (Analyst + specification) loop
ARM_D = "D"  # coordinated multi-agent (Tool Agents + Planner + Tournament)
BASELINE_ARMS = (ARM_A, ARM_B, ARM_C)
ALL_ARMS = (ARM_A, ARM_B, ARM_C, ARM_D)

# Claim statuses. "Proved" is deliberately NOT an allowed status in this MVP.
CLAIM_STATUSES = ("Unknown", "Supported", "Refuted")

# Documented protocol exception: a process that exceeds its time budget is
# recorded with this exit code and timed_out=True. Applied identically to the
# oracle and to every candidate in every arm.
TIMEOUT_EXIT_CODE = 124
# Documented protocol exception: outputs above the capture cap are flagged.
OUTPUT_LIMIT_EXIT_CODE = 126
# Recorded when a candidate fails to compile (never produced by the oracle).
COMPILE_FAILED_EXIT_CODE = 125
