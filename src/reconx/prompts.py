"""Versioned prompt builders.

Leakage rules enforced here (and tested in ``tests/test_leakage.py``):

* Prompts are built **only** from explicitly constructed observations
  (initial examples, disclosed counterexamples) and the current behavioral
  specification.  Held-out inputs/outputs never enter any prompt.
* Reference source code, reference file names, source paths, comments and
  target file names never enter any prompt.
* Reconstruction models receive plain chat messages only — no tools, no
  filesystem, no shell.

The Implementer never receives the raw evidence ledger or raw oracle
transcripts (Arm C) / raw counterexample-free initial corpus (Arm C round 0
goes through the Analyst's specification).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from . import PROMPT_VERSION  # noqa: F401 - canonical re-export

# --------------------------------------------------------------------------
# byte rendering (lossless, deterministic)
# --------------------------------------------------------------------------

_PRINTABLE = {b: chr(b) for b in range(0x20, 0x7F)}
_PRINTABLE[0x5C] = "\\"  # escape backslash for unambiguity


def escaped_text(data: bytes) -> str:
    """Lossless escaped form: printable ASCII kept, others as \\xNN."""
    out = []
    for b in data:
        if b == 0x5C:
            out.append("\\\\")
        elif b in _PRINTABLE:
            out.append(_PRINTABLE[b])
        else:
            out.append(f"\\x{b:02x}")
    return "".join(out)


def render_observation(input_bytes: bytes, stdout: bytes, stderr: bytes,
                       exit_code: int, label: str = "") -> str:
    head = f"### {label}\n" if label else ""
    return (
        f"{head}"
        f"input_hex:  {input_bytes.hex()}\n"
        f"input_text: {escaped_text(input_bytes)}\n"
        f"stdout_hex: {stdout.hex()}\n"
        f"stdout_text: {escaped_text(stdout)}\n"
        f"stderr_text: {escaped_text(stderr)}\n"
        f"exit: {exit_code}\n"
    )


def render_counterexample(input_bytes: bytes,
                          oracle: tuple[bytes, bytes, int],
                          candidate: tuple[bytes, bytes, int],
                          differing_fields: Sequence[str]) -> str:
    return (
        "COUNTEREXAMPLE\n"
        "differing_fields: " + ",".join(differing_fields) + "\n"
        + render_observation(input_bytes, oracle[0], oracle[1], oracle[2],
                             label="expected (original program)")
        + render_observation(input_bytes, candidate[0], candidate[1], candidate[2],
                             label="observed (your current implementation)")
    )


# --------------------------------------------------------------------------
# system prompts
# --------------------------------------------------------------------------

IMPL_SYSTEM = """You are the Implementer role in a black-box behavioral reconstruction system.

Your job: write ONE complete C11 program that reproduces an unknown program's
observable behavior as exactly as possible.

Interface contract (all cases):
- The program reads the ENTIRE standard input as raw bytes (until EOF).
- It writes results to standard output and/or standard error.
- Its exit status is observed and must match.
- It must be deterministic, must not read or write files, must not use the
  network, must not depend on the current working directory or environment.
- Compile with: gcc -O1 -std=c11 -o prog prog.c  (no extra libraries).

Observation encoding used in prompts:
- "*_hex" fields are the exact bytes in lowercase hexadecimal (lossless).
- "*_text" fields are the same bytes escaped: printable ASCII characters
  appear as themselves, a backslash appears as "\\\\", every other byte
  appears as \\xNN (e.g. \\x00, \\x0a).

Response format (strict):
- Reply with exactly ONE fenced code block tagged ```c containing the COMPLETE
  program, including #include lines and int main.
- A short plain-text summary outside the code block is allowed.
- Do not describe tests as proofs of correctness; finite examples only
  constrain the observed inputs.
- You have no tools, no file access, and no shell. Only the messages you
  receive are available to you.
"""

ANALYST_SYSTEM = """You are the Analyst role in a black-box behavioral reconstruction system.

You receive the evidence ledger: oracle observations (input/output records of
an unknown program) and counterexamples found by differential testing. You
write and maintain a BEHAVIORAL SPECIFICATION that an Implementer (who cannot
see the raw evidence) will code against.

Rules:
1. The specification must be precise enough to implement byte-exact behavior:
   formats, field order, validation order, exact message texts, exit codes,
   boundary values.
2. You may record claims about behavior. Allowed claim statuses ONLY:
   "Unknown", "Supported", "Refuted".
   - Supported means ONLY that the cited finite evidence supports the claim
     within the stated scope. Cite concrete evidence ids.
   - Refuted requires a concrete contradictory observation (cite its id).
   - A claim without traceable supporting evidence must remain Unknown.
   - "Proved" is forbidden. Never claim that a finite passing test set proves
     universal behavior or formal equivalence.
3. Mark observations as observed, inferred, contradicted, or unknown.
   Distinguish what the ledger shows from what you infer.
4. Evidence ids have the canonical form
   `<run_id>#obsNNNN` / `<run_id>#cexNNN` / `<run_id>#cexNNN#oracle`.
   `<run_id>` is a PLACEHOLDER for the run identifier you are shown - it is
   NOT the literal text "run". copy every id EXACTLY as it appears in the ledger
   you were given, verbatim in the ledger you were given.
   Never invent, shorten, abbreviate, or substitute a literal token (such as
   `run#obs0004`) for the real id. Never include label prefixes such
   as "obs_id:", "oracle_obs_id:" or "cex_id:" inside an evidence id.
5. Revise rather than delete: when evidence contradicts a Supported claim,
   change it to Refuted or split it into explicitly scoped claims.

Output format (strict) — two parts:
Part 1: a markdown section beginning with exactly:
## SPEC
...the full current behavioral specification (write the COMPLETE specification
each time, self-contained).

Part 2: a fenced ```json block containing the claims update:
{
  "claims": [
    {"text": "...", "scope": "...", "status": "Unknown|Supported|Refuted",
      "supporting_evidence": ["<run_id>#obsNNNN", ...], "contradicting_evidence": ["obs-id", ...],
      "notes": "..."}
  ]
}
Only reference evidence ids that appear in the ledger you were given.
You have no tools, no file access, and no shell.
"""

CONTRACT_SUMMARY = (
    "Program: reads all of stdin as raw bytes; deterministic; no files/network; "
    "compile with `gcc -O1 -std=c11 -o prog prog.c`."
)


# --------------------------------------------------------------------------
# user prompts
# --------------------------------------------------------------------------

# ---- Fix A: verified evidence handoff (Arm C Implementer) -----------------
# Bounded, deterministic selection of oracle-verified behavioural examples.
# Hex encoding is lossless for arbitrary bytes (NUL, invalid UTF-8, trailing
# newlines); examples are never truncated mid-item, only omitted whole.
EVIDENCE_MAX_ITEMS = 6          # items shown to the Implementer
EVIDENCE_MAX_ITEM_CHARS = 3000   # per-item hex budget (whole-item omission)
EVIDENCE_MAX_TOTAL_CHARS = 12000  # total rendered evidence budget

# ---- Fix B: bounded compiler diagnostics delivered to the Analyst --------
COMPILE_EVENT_MAX_DIAGNOSTIC = 2000

# ---- Fix A: bounded Analyst evidence context -----------------------------
# The Evidence Ledger keeps every record; these limits bound only what is
# SERIALIZED into one Analyst prompt. Selection order is deterministic:
#   1. compile-failure events, newest first
#   2. counterexamples, newest disclosed first
#   3. initial observations, ascending observation index
#   4. claims, ascending claim id order
ANALYST_MAX_COMPILE_EVENTS = 3
ANALYST_MAX_COUNTEREXAMPLES = 3      # == budgets.counterexamples_per_round
ANALYST_MAX_OBSERVATIONS = 4
ANALYST_MAX_CLAIMS = 8
ANALYST_ITEM_MAX_CHARS = 2500        # whole-item omission only

# ---- Fix C: prompt/input budget guard ------------------------------------
# No offline tokenizer is available (tiktoken / transformers / tokenizers are
# all absent), so an EXACT token count is impossible here. A byte-level BPE
# emits at most one token per byte, therefore the UTF-8 byte length of the
# serialized prompt is a SAFE UPPER BOUND on its token count. That bound -
# never presented as an exact tokenizer count - is what the guard enforces.
PROMPT_BUDGET_ESTIMATE = "utf8-byte-upper-bound (no offline tokenizer available)"

# ---- Fix: structural delta protocol (v5) ---------------------------------
# The configured endpoint was PROBED and SILENTLY IGNORES
# response_format/json_schema (a schema-forbidden field was emitted), so
# provider-enforced constrained decoding is unavailable. Enforcement is
# therefore STRICT CLIENT-SIDE: raw JSON only, one object, exact key set,
# versioned schema, deterministic validation. Anything else is classified
# invalid - never heuristically reinterpreted.
DELTA_SCHEMA_VERSION = "recon-delta-v2"
DELTA_TOP_LEVEL_KEYS = frozenset(
    {"schema_version", "spec_delta", "no_change", "justification", "evidence_ids"})
DELTA_OPS = ("add", "modify", "retire")


DELTA_CONTRACT = """\n===== RESPONSE CONTRACT (strict) =====
Your ENTIRE reply must be ONE raw JSON object and nothing else.
- Do NOT write prose, markdown, a "## SPEC" heading, or ``` ``` fences.
- Do NOT restate the current specification.
- Do NOT emit trailing commas, comments, or multiple JSON objects.
- Every JSON string MUST be valid RFC 8259 JSON: escape inner double quotes as
  `\\"` and backslashes as `\\\\`, keep `"justification"` concise on a single line,
  and NEVER emit raw unescaped newlines, tabs, or control characters (0x00-0x1F)
  inside any string literal.
- The object MUST have EXACTLY these five keys with these exact JSON types and
  no other keys:
  {
    "schema_version": "recon-delta-v2",
    "spec_delta": [ ...one or more operation objects (array)... ],
    "no_change": false,
    "justification": "<non-empty single-line string referring to evidence ids>",
    "evidence_ids": ["<cex_id or obs_id copied verbatim from this prompt>"]
  }
  Key types (mandatory):
    * "schema_version": string, must equal "recon-delta-v2"
    * "spec_delta": array of operation objects ([] ONLY when "no_change": true)
    * "no_change": boolean (true or false, never a string)
    * "justification": non-empty string
    * "evidence_ids": array of strings
- Operation objects, one of exactly these shapes:
    {"op": "add",    "text": "<the new requirement text>"}
    {"op": "modify", "match": "<VERBATIM substring of the current specification>",
                       "replacement": "<corrected text>"}
    {"op": "retire", "match": "<VERBATIM substring of the current specification>",
                       "reason": "<why it is superseded>"}
- Every "match" MUST occur VERBATIM and EXACTLY ONCE in the current
  specification, otherwise the whole delta is rejected.
- "evidence_ids" MUST contain only ids copied VERBATIM from the
  "CITABLE EVIDENCE IDS" list below. That list is the complete, authoritative
  set for THIS call. Ids that exist elsewhere in the ledger but were omitted
  from this prompt are NOT citable. Any other id is rejected and the whole
  delta is discarded.
- "CITABLE EVIDENCE IDS" are the ONLY ids you may cite. Do NOT cite
  "oracle_obs_id" values, "candidate_id" values from compilation-failure
  events, "claim_id" values, or any id you have not seen in that list.
- COMPILATION-FAILURE events are NOT behavioral evidence and are NEVER
  citable. They record that the candidate could not be built, so no oracle
  behavior was measured for them.
- If you conclude that nothing should change, you MUST still cite at least
  one citable id from the list unless that list is empty; an empty list is
  allowed only when "spec_delta" is also empty and "no_change" is true.
- To report an empty / no-op delta (no change), use EXACTLY this raw JSON object
  and nothing else:
  {"schema_version": "recon-delta-v2", "spec_delta": [], "no_change": true, "justification": "<why nothing needs to change>", "evidence_ids": ["<id>"]}
  (or `"evidence_ids": []` ONLY when the CITABLE EVIDENCE IDS list is empty;
  no_change=true together with a non-empty spec_delta is invalid)
- Any reply that is not one JSON object matching the above is INVALID and the
  current specification is kept unchanged.
"""
ANALYST_PROMPT_TOKEN_UPPER_BOUND = 24000


def estimate_token_upper_bound(text: str) -> int:
    """Conservative UPPER BOUND on prompt tokens (never an exact count)."""
    return len(text.encode("utf-8"))


def select_analyst_evidence(observations, counterexamples, claims_view,
                            compile_events,
                            max_compile_events: int = ANALYST_MAX_COMPILE_EVENTS,
                            max_counterexamples: int = ANALYST_MAX_COUNTEREXAMPLES,
                            max_observations: int = ANALYST_MAX_OBSERVATIONS,
                            max_claims: int = ANALYST_MAX_CLAIMS):
    """Deterministically bound what one Analyst prompt may serialize.

    Returns ``(selected, omitted)``; every omitted entry carries its stable
    evidence/event id, its kind and the reason, so run artifacts record every
    exclusion. The full ledger is untouched - only serialization is bounded.
    """
    omitted = []
    events = list(compile_events or [])
    keep_events = events[-max_compile_events:] if max_compile_events >= 0 else []
    for ev in events[:max(0, len(events) - len(keep_events))]:
        omitted.append({"id": str(ev.get("candidate_id") or ev.get("round")),
                        "kind": "compile_event",
                        "reason": "older_than_bounded_window"})

    cx = list(counterexamples)
    keep_cx = cx[-max_counterexamples:] if max_counterexamples >= 0 else []
    for c in cx[:max(0, len(cx) - len(keep_cx))]:
        omitted.append({"id": str(c.get("cex_id")), "kind": "counterexample",
                        "reason": "older_than_bounded_window"})

    obs = list(observations)
    keep_obs = obs[:max_observations] if max_observations >= 0 else []
    for o in obs[max(0, max_observations):]:
        omitted.append({"id": str(o.get("obs_id")), "kind": "observation",
                        "reason": "beyond_observation_window"})

    claims = list(claims_view)
    keep_claims = claims[:max_claims] if max_claims >= 0 else []
    for c in claims[max(0, max_claims):]:
        omitted.append({"id": str(c.get("claim_id")), "kind": "claim",
                        "reason": "beyond_claim_window"})

    return ({"compile_events": keep_events, "counterexamples": keep_cx,
             "observations": keep_obs, "claims": keep_claims}, omitted)


def _hex(value: bytes) -> str:
    """Lossless hex for arbitrary bytes; '(empty)' for zero-length."""
    return value.hex() if value else "(empty)"


def _render_evidence_item(idx: int, item) -> str:
    lines = [
        (
            f"[{idx}] kind={item['kind']} id={item['evidence_id']} "
            f"verified={item['verified']}"
        )
    ]
    if item.get("round") is not None:
        lines[0] += f" round={item['round']}"
    lines += [f"    input_hex            = {_hex(item['input'])}",
              f"    expected_stdout_hex  = {_hex(item['expected_stdout'])}",
              f"    expected_stderr_hex  = {_hex(item['expected_stderr'])}",
              f"    expected_exit        = {item['expected_exit']}"]
    if item["kind"] == "counterexample":
        lines += [f"    actual_candidate_stdout_hex = {_hex(item['actual_stdout'])}",
                  f"    actual_candidate_stderr_hex = {_hex(item['actual_stderr'])}",
                  f"    actual_candidate_exit       = {item['actual_exit']}",
                  f"    differing_fields            = {list(item['fields'])}"]
    return "\n".join(lines) + "\n"


def verified_evidence_block(items) -> str:
    """Render verified evidence for the Arm C Implementer.

    Only oracle-produced records are passed here, so an unverified Analyst
    claim can never be presented as an observed fact. Whole items are omitted
    when they exceed a bound; bytes are never truncated mid-example.
    """
    if not items:
        return ""
    rendered, used = [], 0
    for item in items:
        if len(rendered) >= EVIDENCE_MAX_ITEMS:
            break
        block = _render_evidence_item(len(rendered) + 1, item)
        if len(block) > EVIDENCE_MAX_ITEM_CHARS:
            continue
        if used + len(block) > EVIDENCE_MAX_TOTAL_CHARS and rendered:
            break
        rendered.append(block)
        used += len(block)
    if not rendered:
        return ""
    return ("\nVERIFIED BEHAVIORAL EVIDENCE - directly observed from the target "
            "binary.\nEach entry below is a measured fact (input bytes and the "
            "exact expected output), verified by differential testing. They are "
            "NOT analyst claims. Bytes are hex-encoded and byte-exact, including "
            "embedded NUL bytes, invalid UTF-8 and trailing newlines; '(empty)' "
            "means zero-length output.\n" + "".join(rendered))


def impl_initial_user(observations: Sequence[Mapping[str, Any]]) -> str:
    """Shared initial prompt for Arms A and B (identical text by design)."""
    parts = [
        (
            "Reimplement the unknown program described by the following observed "
            "input/output examples. These are the ONLY examples you get before your "
            "first implementation is tested.\n"
        ),
        CONTRACT_SUMMARY,
        (
            "\nEach numbered record is one invocation: input on stdin -> stdout, "
            "stderr, exit status.\n"
        ),
    ]
    for i, obs in enumerate(observations):
        parts.append(
            "\n" + render_observation(obs["input"], obs["stdout"], obs["stderr"],
                                      obs["exit"], label=f"example {i + 1}")
        )
    parts.append(
        "\nProduce the complete C program now (one ```c block)."
    )
    return "".join(parts)


def impl_patch_user(source: str, counterexamples: Sequence[Mapping[str, Any]],
                    compile_error: str | None = None) -> str:
    """Arm B: raw counterexamples handed directly to the Implementer."""
    parts = [
        (
            "Your previous implementation failed on some inputs. Fix it so all "
            "cases below behave exactly like the original program.\n"
        ),
        CONTRACT_SUMMARY,
        "\nCURRENT CANDIDATE SOURCE:\n```c\n" + source + "\n```\n",
    ]
    for i, cx in enumerate(counterexamples):
        parts.append(
            "\n" + render_counterexample(
                cx["input"],
                (cx["oracle_stdout"], cx["oracle_stderr"], cx["oracle_exit"]),
                (cx["cand_stdout"], cx["cand_stderr"], cx["cand_exit"]),
                cx["fields"],
            ).replace("### COUNTEREXAMPLE", f"### counterexample {i + 1}")
        )
    if compile_error:
        parts.append(
            "\nYour previous source failed to compile:\n```\n"
            + compile_error[:4000] + "\n```\n"
        )
    parts.append("\nReply with ONE ```c block containing the complete fixed program.")
    return "".join(parts)


def analyst_user(observations, counterexamples, claims_view, is_initial: bool,
                 compile_events=None, spec_state: str | None = None,
                 current_spec: str | None = None,
                 spec_version: int | None = None,
                 spec_sha256: str | None = None,
                 selected=None, omitted=None, citable_ids=None) -> str:
    """Arm C Analyst: bounded ledger view + (on refinement) a delta contract.

    Fix A: ``selected`` bounds what is serialized and ``omitted`` records every
    id left out and why. The Evidence Ledger itself is untouched.

    Fix B: on refinement the Analyst edits the CURRENT specification with a
    structured, verbatim-anchored delta instead of rewriting it in full. The
    current specification plus its version and hash are always included and are
    never dropped by the budget guard.
    """
    sel = selected or {"compile_events": list(compile_events or []),
                       "counterexamples": list(counterexamples),
                       "observations": list(observations),
                       "claims": list(claims_view)}
    parts = []
    if is_initial:
        parts.append("Initial oracle observations for a new target. Write the "
                     "first behavioral specification (## SPEC) and the claims "
                     "update.\n")
    else:
        parts.append("NEW EVIDENCE arrived since your last specification. "
                     "Revise the CURRENT specification with a STRUCTURED "
                     "DELTA - do NOT rewrite the whole specification.\n")
    if sel.get("compile_events"):
        parts.append(
            "\nLEDGER - COMPILATION FAILURE EVENTS (NOT behavioral evidence, "
            "NOT citable in evidence_ids):\n"
            "A compilation failure means the reconstructed program could not be "
            "built or executed, so NO oracle behavior was measured for it. Do "
            "NOT invent counterexamples or claim any output for these rounds. "
            "Use them only to revise the specification.\n")
        for ev in sel["compile_events"]:
            parts.append(
                f"\n- event_type: {ev['event_type']}\n  round: {ev['round']}"
                f"\n  candidate_id (NOT CITABLE): {ev['candidate_id']}"
                f"\n  spec_version: {ev['spec_version']}"
                f"\n  spec_sha256: {ev['spec_sha256']}"
                f"\n  compiler_exit: {ev['compiler_exit']}"
                f"\n  repair_attempt: {ev['repair_attempt']}"
                f"\n  previous_valid_candidate_available: "
                f"{ev['previous_valid_candidate_available']}"
                f"\n  compiler_diagnostics (bounded to {ev['diagnostic_chars']} "
                f"chars):\n{ev['diagnostic']}\n")
    if not is_initial and current_spec is not None:
        parts.append(
            f"\nCURRENT SPECIFICATION (version={spec_version}, "
            f"sha256={spec_sha256}) - edit THIS, do not restate it:\n"
            "<<<SPEC_BEGIN>>>\n" + current_spec + "\n<<<SPEC_END>>>\n")
    ids = sorted(citable_ids or ())
    parts.append("\nCITABLE EVIDENCE IDS (authoritative for this call; the "
                 "ONLY ids permitted in \"evidence_ids\"):\n")
    parts.append("\n".join(f"- {i}" for i in ids) if ids
                 else "- (none: no behavioral evidence is available this round)")
    parts.append("LEDGER - ORACLE OBSERVATIONS (obs_id: input/output records):\n")
    for obs in sel.get("observations", []):
        parts.append(render_observation(obs["input"], obs["stdout"],
                                        obs["stderr"], obs["exit"],
                                        label=f"obs_id: {obs['obs_id']}"))
    if sel.get("counterexamples"):
        parts.append("\nLEDGER - COUNTEREXAMPLES (candidate disagreed with oracle):\n")
        for cx in sel["counterexamples"]:
            ref = (f"oracle_ref (cross-reference only, NOT citable): "
                   f"{cx['obs_id']}\n" if cx.get("obs_id")
                   else "oracle_ref: (not materialised)\n")
            parts.append("\n" + f"cex_id: {cx['cex_id']}\n" + ref
                         + render_counterexample(
                             cx["input"],
                             (cx["oracle_stdout"], cx["oracle_stderr"],
                              cx["oracle_exit"]),
                             (cx["cand_stdout"], cx["cand_stderr"],
                              cx["cand_exit"]), cx["fields"]))
    if sel.get("claims"):
        parts.append("\nCURRENT CLAIMS:\n")
        for cl in sel["claims"]:
            parts.append(
                f"- [{cl['claim_id']}] status={cl['status']} "
                f"scope={cl['scope']!r} support={cl['supporting_evidence']} "
                f"contradict={cl['contradicting_evidence']}\n"
                f"  text: {cl['claim_text']}\n")
    if omitted:
        parts.append(f"\nNOTE: {len(omitted)} ledger item(s) were OMITTED from "
                     "this prompt by a deterministic size bound (newest evidence "
                     "is kept). They remain in the ledger; do not assume they do "
                     "not exist.\n")
    if spec_state:
        parts.append(f"\n(SPECIFICATION STATE: {spec_state}. If the evidence "
                     "does not warrant a change, emit an empty delta with "
                     "no_change=true and an explicit justification - that is a "
                     "valid answer.)\n")
    if is_initial:
        parts.append("\nProduce: (1) the complete specification starting with "
                     "'## SPEC', (2) a ```json claims block.")
    else:
        parts.append(DELTA_CONTRACT)
    return "".join(parts)


def impl_spec_user(spec: str, source: str | None,
                   compile_error: str | None = None,
                   verified_evidence=None,
                   spec_state: str | None = None) -> str:
    """Arm C Implementer: specification + verified evidence + current candidate.

    Arm C only (Arm A/B use impl_initial_user / impl_patch_user). Omitting the
    new keyword arguments reproduces the previous prompt exactly.
    """
    parts = [
        (
            "Update the implementation so it conforms to the behavioral "
            "specification below.\n"
        ),
        CONTRACT_SUMMARY,
        "\nBEHAVIORAL SPECIFICATION:\n" + spec + "\n",
    ]
    ev_block = verified_evidence_block(verified_evidence or [])
    if ev_block:
        parts.append(ev_block)
    if spec_state:
        parts.append(
            f"\n(SPECIFICATION STATE: {spec_state}. If the specification did "
            "not change since the previous round, the only new information "
            "available to you is the verified evidence above.)\n")
    if source is not None:
        parts.append(
            "\nCURRENT CANDIDATE SOURCE:\n```c\n" + source + "\n```\n"
        )
    if compile_error:
        parts.append(
            "\nThe current candidate failed to compile:\n```\n"
            + compile_error[:4000] + "\n```\n"
        )
    parts.append(
        "\nReply with ONE ```c block containing the complete program "
        "conforming to the specification."
    )
    return "".join(parts)


def compile_repair_user(previous_user: str, compile_error: str) -> str:
    """Identical in all arms: only compiler output is added, no oracle info."""
    return (
        previous_user
        + "\n\nADDITIONAL FEEDBACK — your source failed to compile:\n```\n"
        + compile_error[:4000]
        + "\n```\nReply with ONE ```c block containing the complete fixed program."
    )


def messages(system: str, user: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# --------------------------------------------------------------------------
# Phase 2: Coordinated Multi-Agent Prompts (Arm D: Planner + Tool Context + Tournament)
# --------------------------------------------------------------------------

PLANNER_SCHEMA_VERSION = "recon-plan-v1"
PLANNER_ACTIONS = (
    "INSPECT_STATIC",
    "PROBE_DYNAMIC",
    "REFINE_SPEC",
    "IMPLEMENT_CANDIDATES",
    "REPAIR_COMPILE",
    "TERMINATE",
)
PLANNER_REQUIRED_KEYS = frozenset(
    {"schema_version", "action", "tournament_k", "rationale", "focus_evidence_ids"}
)
PLANNER_OPTIONAL_KEYS = frozenset({"action_ref", "proposal_id", "probe_k"})
PLANNER_TOP_LEVEL_KEYS = PLANNER_REQUIRED_KEYS | PLANNER_OPTIONAL_KEYS

PLANNER_SYSTEM = """You are the Coordinator Planner role in a black-box behavioral reconstruction system.

You inspect the current reconstruction state (remaining model-call and execution
budgets, specification confidence, candidate compilation status, failure-mode
clusters, and available behavioral evidence ids) and choose the single best next
action from the allowed vocabulary.

Closed action vocabulary:
- "INSPECT_STATIC": run the sandboxed static binary inspector (0 model calls).
- "PROBE_DYNAMIC": run targeted runtime probes against the binary (0 model calls).
- "REFINE_SPEC": invoke the Analyst to synthesize or update the specification (1 model call).
- "IMPLEMENT_CANDIDATES": run a multi-candidate synthesis tournament (tournament_k model calls).
- "REPAIR_COMPILE": run targeted compiler-diagnostic repair on a broken candidate (1 model call).
- "TERMINATE": finish early when all checks pass or budgets/diminishing returns are reached.

Rules:
1. You MUST pick an action listed in ALLOWED_ACTIONS for this step.
2. Never select REFINE_SPEC unless at least 2 model calls remain (1 to refine, >=1 to implement).
3. Cite ONLY behavioral evidence ids copied verbatim from CITABLE EVIDENCE IDS in
   "focus_evidence_ids" (or [] when none apply).
4. You have no shell, no filesystem access, and no reference source access.
"""

PLANNER_CONTRACT = """\n===== PLANNER RESPONSE CONTRACT (strict) =====
Your ENTIRE reply must be ONE raw JSON object and nothing else (no prose, no markdown fences):
{
  "schema_version": "recon-plan-v1",
  "action": "<one action from ALLOWED_ACTIONS>",
  "tournament_k": 2,
  "rationale": "<concise single-line justification with properly escaped JSON characters>",
  "focus_evidence_ids": ["<id from CITABLE EVIDENCE IDS>"]
}
Key types (mandatory):
- "schema_version": string, must equal "recon-plan-v1"
- "action": string, must appear in ALLOWED_ACTIONS
- "tournament_k": integer in [1, 4] (used when action is IMPLEMENT_CANDIDATES; set 1 otherwise)
- "rationale": non-empty single-line string (no raw control characters 0x00-0x1F)
- "focus_evidence_ids": array of strings copied verbatim from CITABLE EVIDENCE IDS (or [])
"""

_STRATEGY_DIRECTIVES: dict[str, str] = {
    "spec_strict": (
        "Implement a clean, specification-faithful state machine following every "
        "validation rule, output format, and exit status in exact order."
    ),
    "defensive_boundary": (
        "Prioritize defensive byte-exact binary I/O: handle empty input, embedded "
        "NUL bytes (0x00), CRLF vs LF boundaries, integer overflow, and exact length "
        "bounds without buffering assumptions."
    ),
    "minimal_state_machine": (
        "Prefer a compact, single-pass, minimal-branching implementation with small "
        "code footprint and zero redundant allocations."
    ),
}


def planner_user(
    state_summary: Mapping[str, Any],
    allowed_actions: Sequence[str],
    citable_ids: Iterable[str] | None = None,
) -> str:
    """Build the bounded user prompt for the Coordinator Planner role."""
    ids = sorted(set(citable_ids or ()))
    allowed = [a for a in allowed_actions if a in PLANNER_ACTIONS]
    lines = [
        "Select the next coordinated multi-agent action for this reconstruction step.\n",
        "\nSTATE SUMMARY:\n",
    ]
    for k, v in state_summary.items():
        lines.append(f"- {k}: {v}\n")
    lines.append("\nALLOWED_ACTIONS (you MUST choose one of these):\n")
    for act in allowed:
        lines.append(f"- {act}\n")
    lines.append(
        "\nCITABLE EVIDENCE IDS (the ONLY ids permitted in \"focus_evidence_ids\"):\n"
    )
    if ids:
        lines.append("\n".join(f"- {i}" for i in ids) + "\n")
    else:
        lines.append("- (none)\n")
    lines.append(PLANNER_CONTRACT)
    return "".join(lines)


def render_tool_context(
    static_facts: Mapping[str, Any] | None = None,
    diff_summary: Mapping[str, Any] | None = None,
    runner_up_diff: Mapping[str, Any] | None = None,
) -> str:
    """Render path-free Tool Agent summaries for the Analyst (never the Implementer)."""
    blocks: list[str] = []
    if static_facts:
        secs = ", ".join(list(static_facts.get("sections") or [])[:12]) or "(none)"
        strs = list(static_facts.get("strings") or [])[:16]
        str_preview = ", ".join(repr(s[:48]) for s in strs) if strs else "(none)"
        blocks.append(
            "STATIC BINARY INSPECTOR (structural context ONLY, NOT citable in evidence_ids):\n"
            f"  format={static_facts.get('format')} arch={static_facts.get('arch')} "
            f"size_bytes={static_facts.get('size_bytes')} stripped={static_facts.get('stripped')} "
            f"entropy={static_facts.get('entropy_bits_per_byte')}\n"
            f"  sections: {secs}\n"
            f"  printable_literals (redacted, bounded): {str_preview}\n"
        )
    if diff_summary and diff_summary.get("clusters"):
        lines = [
            (
                "DIFFERENTIAL FAILURE CLUSTERS (cite only underlying cex_id/obs_id in CITABLE EVIDENCE IDS):\n"
                f"  total_mismatches={diff_summary.get('n_counterexamples')} "
                f"dominant_mode={diff_summary.get('dominant_mode')} "
                f"fault_count={diff_summary.get('fault_count')}\n"
            )
        ]
        for cl in list(diff_summary.get("clusters") or [])[:6]:
            lines.append(
                f"  - mode={cl.get('mode')} count={cl.get('count')} "
                f"fields={cl.get('fields')} exit_pairs={cl.get('exit_pairs')} "
                f"stdout_div={cl.get('stdout_first_divergence')} "
                f"evidence_ids={cl.get('evidence_ids')}\n"
            )
        blocks.append("".join(lines))
    if runner_up_diff and runner_up_diff.get("clusters"):
        lines = [
            (
                "TOURNAMENT RUNNER-UP DISTINCT FAILURES (diagnostic contrast):\n"
                f"  distinct_count={runner_up_diff.get('n_counterexamples')} "
                f"dominant_mode={runner_up_diff.get('dominant_mode')}\n"
            )
        ]
        for cl in list(runner_up_diff.get("clusters") or [])[:4]:
            lines.append(
                f"  - mode={cl.get('mode')} count={cl.get('count')} "
                f"fields={cl.get('fields')} exit_pairs={cl.get('exit_pairs')}\n"
            )
        blocks.append("".join(lines))
    if not blocks:
        return ""
    return "\nTOOL AGENT EVIDENCE SUMMARY:\n" + "".join(blocks)


def tool_assisted_analyst_user(
    observations,
    counterexamples,
    claims_view,
    is_initial: bool,
    *,
    static_facts: Mapping[str, Any] | None = None,
    diff_summary: Mapping[str, Any] | None = None,
    runner_up_diff: Mapping[str, Any] | None = None,
    **kwargs,
) -> str:
    """Arm D Analyst prompt: tool-agent summaries + standard bounded ledger view."""
    base = analyst_user(observations, counterexamples, claims_view, is_initial, **kwargs)
    tool_block = render_tool_context(static_facts, diff_summary, runner_up_diff)
    if not tool_block:
        return base
    anchor = "\nCITABLE EVIDENCE IDS"
    pos = base.find(anchor)
    if pos < 0:
        return tool_block + "\n" + base
    return base[:pos] + "\n" + tool_block + base[pos:]


def impl_tournament_user(
    spec: str,
    source: str | None,
    *,
    strategy: str,
    entrant_index: int,
    tournament_k: int,
    compile_error: str | None = None,
    verified_evidence=None,
    spec_state: str | None = None,
) -> str:
    """Arm D Tournament Implementer: specification + verified evidence + strategy directive.

    Preserves the strict Implementer boundary: never exposes raw tool dumps,
    raw ledger records, or unverified Analyst claims.
    """
    base_key = strategy.split("_v", 1)[0]
    directive = _STRATEGY_DIRECTIVES.get(
        base_key,
        "Produce a clean, deterministic implementation strictly conforming to the specification.",
    )
    header = (
        f"TOURNAMENT CANDIDATE SYNTHESIS (entrant {entrant_index + 1} of "
        f"{tournament_k}, strategy={strategy}):\n"
        f"Strategy focus: {directive}\n\n"
    )
    return header + impl_spec_user(
        spec,
        source,
        compile_error=compile_error,
        verified_evidence=verified_evidence,
        spec_state=spec_state,
    )
