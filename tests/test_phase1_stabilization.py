"""Phase 1 stabilization regression tests (P1 / C1 + A1).

Covers:
1. Multi-round Arm C stale-spec propagation fix (Round 1 and Round 2 Implementer
   and compile-repair prompts receive the latest refined specification, never
   the stale Round-0 specification).
2. Canonical PROMPT_VERSION single source of truth across reconx.__init__,
   reconx.prompts, reconx.arms, reconx.report, provenance, and preflight.
3. Hardened JSON delta contract and strict parser (raw deltas, empty/no-op
   deltas, benign markdown fences, leading/trailing whitespace, and fail-closed
   rejection of malformed JSON, bad fences, wrong field types, and invalid
   schemas/citations).
4. Pure-stdlib cross-platform target binary metadata extraction (synthetic
   ELF32/ELF64 and PE/COFF headers, stripped vs unstripped detection,
   truncated/corrupt/unknown fail-closed handling, native build verification,
   and integration with provenance, preflight, and verify).
"""

from __future__ import annotations

import hashlib
import json
import struct
import sys

import pytest

import reconx
from reconx import arms, prompts, provenance, report
from reconx.arms import _apply_delta_response, parse_delta_payload
from reconx.backend import BackendBase, MockBackend, ModelResponse
from reconx.config import ExperimentConfig
from reconx.evaluate import evaluate_experiment
from reconx.observe import EXE_SUFFIX
from reconx.preflight import preflight, render_preflight
from reconx.prompts import DELTA_CONTRACT, DELTA_SCHEMA_VERSION, analyst_user
from reconx.report import build_report
from reconx.runner import generate_splits, run_experiment
from reconx.targets import TARGET_IDS, build_targets, inspect_binary
from reconx.verify import (
    REPRO_ERROR,
    frozen_token_budget,
    render_verification,
    verify_artifacts,
)

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


# ---------------------------------------------------------------------------
# Helpers: synthetic binary builders & Arm C scripted backend
# ---------------------------------------------------------------------------


def _make_elf64(
    e_machine: int,
    *,
    little_endian: bool = True,
    with_symtab: bool = False,
) -> bytes:
    """Build a minimal valid 64-bit ELF header (+ optional section table)."""
    endian = "<" if little_endian else ">"
    ei_data = 1 if little_endian else 2
    e_ident = b"\x7fELF" + bytes([2, ei_data, 1]) + (b"\x00" * 9)

    if not with_symtab:
        e_shoff = 0
        e_shentsize = 0
        e_shnum = 0
        sections = b""
    else:
        e_shoff = 64
        e_shentsize = 64
        e_shnum = 2
        sh_null = b"\x00" * 64
        # sh_name=0, sh_type=SHT_SYMTAB (2), remaining 56 bytes zeroed
        sh_symtab = struct.pack(f"{endian}II", 0, 2) + (b"\x00" * 56)
        sections = sh_null + sh_symtab

    rest = struct.pack(
        f"{endian}HHIQQQIHHHHHH",
        2,  # e_type = ET_EXEC
        e_machine,
        1,  # e_version
        0x400000,  # e_entry
        0,  # e_phoff
        e_shoff,
        0,  # e_flags
        64,  # e_ehsize
        0,  # e_phentsize
        0,  # e_phnum
        e_shentsize,
        e_shnum,
        0,  # e_shstrndx
    )
    return e_ident + rest + sections


def _make_elf32(
    e_machine: int,
    *,
    little_endian: bool = False,
    with_symtab: bool = False,
) -> bytes:
    """Build a minimal valid 32-bit ELF header (+ optional section table)."""
    endian = "<" if little_endian else ">"
    ei_data = 1 if little_endian else 2
    e_ident = b"\x7fELF" + bytes([1, ei_data, 1]) + (b"\x00" * 9)

    if not with_symtab:
        e_shoff = 0
        e_shentsize = 0
        e_shnum = 0
        sections = b""
    else:
        e_shoff = 52
        e_shentsize = 40
        e_shnum = 2
        sh_null = b"\x00" * 40
        sh_symtab = struct.pack(f"{endian}II", 0, 2) + (b"\x00" * 32)
        sections = sh_null + sh_symtab

    rest = struct.pack(
        f"{endian}HHIIIIIHHHHHH",
        2,  # e_type = ET_EXEC
        e_machine,
        1,  # e_version
        0x08048000,  # e_entry
        0,  # e_phoff
        e_shoff,
        0,  # e_flags
        52,  # e_ehsize
        0,  # e_phentsize
        0,  # e_phnum
        e_shentsize,
        e_shnum,
        0,  # e_shstrndx
    )
    return e_ident + rest + sections


def _make_pe(
    machine: int,
    *,
    num_symbols: int = 0,
    ptr_symtab: int = 0,
    section_names: tuple[bytes, ...] = (b".text",),
) -> bytes:
    """Build a minimal valid PE/COFF image header with section table."""
    e_lfanew = 0x40
    dos_hdr = bytearray(64)
    dos_hdr[0:2] = b"MZ"
    struct.pack_into("<I", dos_hdr, 0x3C, e_lfanew)

    pe_sig = b"PE\x00\x00"
    coff_hdr = struct.pack(
        "<HHIIIHH",
        machine,
        len(section_names),
        0,  # TimeDateStamp
        ptr_symtab,
        num_symbols,
        0,  # SizeOfOptionalHeader
        0x0002,  # IMAGE_FILE_EXECUTABLE_IMAGE
    )
    sections = bytearray()
    for name in section_names:
        entry = bytearray(40)
        entry[0 : min(8, len(name))] = name[:8]
        sections.extend(entry)
    return bytes(dos_hdr) + pe_sig + coff_hdr + bytes(sections)


def _extract_first_citable_id(prompt_text: str) -> str:
    block = prompt_text.split("CITABLE EVIDENCE IDS", 1)[1].split("LEDGER -", 1)[0]
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and not stripped.startswith("- (none"):
            return stripped[2:].strip()
    raise AssertionError(f"No citable evidence ID found in prompt:\n{block}")


def _wrong_c_program(tag: str) -> str:
    return (
        "#include <stdio.h>\n"
        "int main(void) {\n"
        "    int c;\n"
        "    while ((c = getchar()) != EOF) {}\n"
        f'    puts("mismatch_{tag}");\n'
        "    return 99;\n"
        "}\n"
    )


BROKEN_C = "#include <stdio.h>\nint main(void) { undeclared_symbol_xyz; return 0; }\n"


class _MultiRoundStaleSpecProbeBackend(BackendBase):
    """Drives Arm C across Round 0 -> Round 1 (with repair) -> Round 2."""

    experimental = False
    model_id = "mock-phase1-multirnd"

    def __init__(self) -> None:
        self.analyst_round = 0
        self.implementer_round = 0
        self.implementer_prompts: list[str] = []
        self.repair_prompts: list[str] = []

    def describe(self) -> dict:
        return {
            "kind": "mock",
            "model": self.model_id,
            "seed": 123,
            "max_tokens": FROZEN_MAX_TOKENS,
            "experimental": False,
        }

    def chat(self, messages, *, role=None, seed=None) -> ModelResponse:
        user_text = messages[-1]["content"]
        if role == "analyst":
            rnd = self.analyst_round
            self.analyst_round += 1
            if rnd == 0:
                reply = (
                    "## SPEC\n"
                    "SPEC_MARKER_R0: initial round-zero baseline behavior.\n"
                    "ANCHOR_SHARED: preserve framing invariant.\n\n"
                    '```json\n{"claims": []}\n```\n'
                )
            elif rnd == 1:
                ev_id = _extract_first_citable_id(user_text)
                reply = json.dumps(
                    {
                        "schema_version": DELTA_SCHEMA_VERSION,
                        "spec_delta": [
                            {
                                "op": "modify",
                                "match": "SPEC_MARKER_R0: initial round-zero baseline behavior.",
                                "replacement": "SPEC_MARKER_R1: refined round-one specification.",
                            },
                            {
                                "op": "add",
                                "text": "ADDED_IN_R1: enforce strict checksum check.",
                            },
                        ],
                        "no_change": False,
                        "justification": f"Updated in round 1 based on {ev_id}",
                        "evidence_ids": [ev_id],
                    }
                )
            else:
                ev_id = _extract_first_citable_id(user_text)
                # Exercise benign ```json ... ``` fenced delta in Round 2 as well
                delta_json = json.dumps(
                    {
                        "schema_version": DELTA_SCHEMA_VERSION,
                        "spec_delta": [
                            {
                                "op": "modify",
                                "match": "SPEC_MARKER_R1: refined round-one specification.",
                                "replacement": "SPEC_MARKER_R2: refined round-two specification.",
                            },
                            {
                                "op": "retire",
                                "match": "ADDED_IN_R1: enforce strict checksum check.",
                                "reason": "Superseded by round-two framing rule",
                            },
                        ],
                        "no_change": False,
                        "justification": f"Refined in round 2 based on {ev_id}",
                        "evidence_ids": [ev_id],
                    }
                )
                reply = f"```json\n{delta_json}\n```"
            return ModelResponse(
                text=reply,
                ok=True,
                model=self.model_id,
                usage_available=True,
                prompt_tokens=50,
                completion_tokens=40,
                http_attempts=1,
                latency_ms=1,
                finish_reason="stop",
            )

        if role == "implementer":
            rnd = self.implementer_round
            self.implementer_round += 1
            self.implementer_prompts.append(user_text)
            if rnd == 1:
                # Trigger one compile-repair exchange in Round 1 to verify
                # repair prompts also carry the updated Round-1 spec.
                c_src = BROKEN_C
            else:
                c_src = _wrong_c_program(f"r{rnd}")
            return ModelResponse(
                text=f"```c\n{c_src}```\n",
                ok=True,
                model=self.model_id,
                usage_available=True,
                prompt_tokens=50,
                completion_tokens=40,
                http_attempts=1,
                latency_ms=1,
                finish_reason="stop",
            )

        if role == "implementer_repair":
            self.repair_prompts.append(user_text)
            return ModelResponse(
                text=f"```c\n{_wrong_c_program('r1_repaired')}```\n",
                ok=True,
                model=self.model_id,
                usage_available=True,
                prompt_tokens=50,
                completion_tokens=40,
                http_attempts=1,
                latency_ms=1,
                finish_reason="stop",
            )

        raise AssertionError(f"Unexpected role: {role!r}")


# ===========================================================================
# 1. Stale Spec Regression (Multi-Round Arm C)
# ===========================================================================


def test_arm_c_multi_round_propagates_latest_refined_spec(tmp_path):
    cfg = ExperimentConfig()
    cfg.experiment_id = "phase1-stale-spec"
    cfg.targets = ["pktdec"]
    cfg.arms = ["C"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 12
    cfg.n_heldout = 6
    cfg.budgets.rounds_max = 2
    cfg.budgets.model_calls_max_per_run = 12
    cfg.budgets.compile_repair_attempts = 1
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS

    backend = _MultiRoundStaleSpecProbeBackend()
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(
        cfg,
        runs_root,
        backend=backend,
        ensure_built=False,
        progress=False,
    )

    assert len(backend.implementer_prompts) == 3  # Round 0, Round 1, Round 2
    r0_prompt, r1_prompt, r2_prompt = backend.implementer_prompts

    # Round 0 receives initial spec
    assert "SPEC_MARKER_R0: initial round-zero baseline behavior." in r0_prompt

    # Round 1 MUST receive Round-1 refined spec (NOT stale Round-0 spec)
    assert "SPEC_MARKER_R1: refined round-one specification." in r1_prompt
    assert "ADDED_IN_R1: enforce strict checksum check." in r1_prompt
    assert "SPEC_MARKER_R0" not in r1_prompt

    # Round-1 compile-repair prompt MUST also preserve the Round-1 refined spec
    assert len(backend.repair_prompts) == 1
    assert "SPEC_MARKER_R1: refined round-one specification." in backend.repair_prompts[0]
    assert "SPEC_MARKER_R0" not in backend.repair_prompts[0]

    # Round 2 MUST receive Round-2 refined spec (neither Round-0 nor retired Round-1 lines)
    assert "SPEC_MARKER_R2: refined round-two specification." in r2_prompt
    assert "SPEC_MARKER_R0" not in r2_prompt
    assert "SPEC_MARKER_R1" not in r2_prompt
    assert "ADDED_IN_R1" not in r2_prompt

    # Verify run_result.json persisted spec progression accurately
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armC_rep0"
    res = json.loads((run_dir / "run_result.json").read_text(encoding="utf-8"))
    assert res["rounds_used"] == 2
    assert res["spec_version"] == 3
    assert len(res["spec_deltas"]) == 2
    assert all(d["applied"] is True for d in res["spec_deltas"])


# ===========================================================================
# 2. PROMPT_VERSION Unity
# ===========================================================================


def test_prompt_version_single_source_of_truth(tmp_path):
    assert reconx.PROMPT_VERSION == "recon-prompts-v6"
    assert prompts.PROMPT_VERSION is reconx.PROMPT_VERSION
    assert arms.PROMPT_VERSION is reconx.PROMPT_VERSION
    assert report.PROMPT_VERSION is reconx.PROMPT_VERSION

    prov = provenance.collect()
    assert prov["prompt_version"] == reconx.PROMPT_VERSION
    compact = provenance.run_block(prov)
    assert compact["prompt_version"] == reconx.PROMPT_VERSION

    cfg = ExperimentConfig()
    cfg.experiment_id = "phase1-pv-unity"
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    pf = preflight(cfg, tmp_path / "pf")
    assert pf["info"]["provenance"]["prompt_version"] == reconx.PROMPT_VERSION


# ===========================================================================
# 3. JSON Delta Prompting & Strict Parser Hardening
# ===========================================================================


class _DeltaCtx:
    def __init__(self, spec: str = "## SPEC\nLine 1: alpha.\nLine 2: beta.\n") -> None:
        self.spec_version = 1
        self.spec_sha256 = hashlib.sha256(spec.encode("utf-8")).hexdigest()
        self.effective_spec = spec
        self.spec_updates: list[dict] = []
        self.spec_deltas: list[dict] = []
        self.notes: list[str] = []
        self.last_spec_state: str | None = None


def _delta_dict(**overrides) -> dict:
    base = {
        "schema_version": DELTA_SCHEMA_VERSION,
        "spec_delta": [
            {
                "op": "modify",
                "match": "Line 1: alpha.",
                "replacement": "Line 1: alpha-updated.",
            }
        ],
        "no_change": False,
        "justification": "Evidence obs0000 requires alpha-updated",
        "evidence_ids": ["t#obs0000"],
    }
    base.update(overrides)
    return base


def test_delta_prompt_tightens_escaping_types_and_noop_contract():
    rendered = analyst_user(
        [],
        [],
        [],
        is_initial=False,
        current_spec="## SPEC\nLine 1.\n",
        spec_version=1,
        spec_sha256="a" * 64,
        citable_ids={"t#obs0000"},
    )
    assert DELTA_CONTRACT.strip() in rendered
    assert "RFC 8259" in rendered
    assert "control characters" in rendered
    assert "Key types (mandatory):" in rendered
    assert '"no_change": true' in rendered
    assert '"spec_delta": []' in rendered


@pytest.mark.parametrize(
    "wrapper",
    [
        "{raw}",
        "   \n\t  {raw}  \r\n  ",
        "\ufeff{raw}\n",
        "```json\n{raw}\n```",
        "```JSON  \r\n{raw}\r\n```",
        "```\n{raw}\n```",
        "  \n```json\n  {raw}  \n```\n  ",
    ],
)
def test_delta_parser_accepts_valid_and_noop_with_benign_wrappers(wrapper):
    raw_valid = json.dumps(_delta_dict())
    ctx = _DeltaCtx()
    state = _apply_delta_response(
        ctx, wrapper.format(raw=raw_valid), 1, {"t#obs0000"}, "stop"
    )
    assert state == "valid_delta_applied"
    assert "Line 1: alpha-updated." in ctx.effective_spec
    assert ctx.spec_version == 2

    raw_noop = json.dumps(
        _delta_dict(
            spec_delta=[],
            no_change=True,
            justification="No behavioral change required",
        )
    )
    ctx_noop = _DeltaCtx()
    state_noop = _apply_delta_response(
        ctx_noop, wrapper.format(raw=raw_noop), 1, {"t#obs0000"}, "stop"
    )
    assert state_noop == "valid_no_change"
    assert ctx_noop.spec_version == 1
    assert ctx_noop.spec_deltas[-1]["applied"] is False


@pytest.mark.parametrize(
    "bad_payload,expected_state",
    [
        ("", "invalid_json"),
        ("   \n\t  ", "invalid_json"),
        ("```json\n```", "invalid_json"),
        ("```json\n" + json.dumps(_delta_dict()), "invalid_json"),
        ("Prose preface:\n```json\n" + json.dumps(_delta_dict()) + "\n```", "invalid_json"),
        ("```json\n" + json.dumps(_delta_dict()) + "\n```\nTrailing prose", "invalid_json"),
        ("```c\n" + json.dumps(_delta_dict()) + "\n```", "invalid_json"),
        (
            "```json\n```json\n" + json.dumps(_delta_dict()) + "\n```\n```",
            "invalid_json",
        ),
        (
            "```json\n"
            + json.dumps(_delta_dict())
            + "\n```\n```json\n"
            + json.dumps(_delta_dict())
            + "\n```",
            "invalid_json",
        ),
        # Unescaped literal newline inside justification string (Round-3 failure mode)
        (
            (
                '{"schema_version":"recon-delta-v2","spec_delta":[],"no_change":true,'
                '"justification":"line1\nline2","evidence_ids":["t#obs0000"]}'
            ),
            "invalid_json",
        ),
        # Fenced JSON with invalid schema / wrong types must still fail schema validation
        ('```json\n{"schema_version": "recon-delta-v2"}\n```', "schema_validation_failed"),
        (
            "```json\n" + json.dumps(_delta_dict(no_change="false")) + "\n```",
            "schema_validation_failed",
        ),
        (
            "```json\n"
            + json.dumps(_delta_dict(spec_delta=[{"op": "add", "text": 12345}]))
            + "\n```",
            "schema_validation_failed",
        ),
        (
            "```json\n"
            + json.dumps(
                _delta_dict(
                    spec_delta=[
                        {"op": "modify", "match": 999, "replacement": "Line 1: x."}
                    ]
                )
            )
            + "\n```",
            "schema_validation_failed",
        ),
        (
            "```json\n"
            + json.dumps(
                _delta_dict(
                    spec_delta=[
                        {"op": "modify", "match": "Line 1: alpha.", "replacement": 999}
                    ]
                )
            )
            + "\n```",
            "schema_validation_failed",
        ),
        (
            "```json\n"
            + json.dumps(
                _delta_dict(
                    spec_delta=[
                        {"op": "retire", "match": "Line 1: alpha.", "reason": False}
                    ]
                )
            )
            + "\n```",
            "schema_validation_failed",
        ),
        (
            "```json\n" + json.dumps(_delta_dict(evidence_ids=["t#bogus"])) + "\n```",
            "evidence_validation_failed",
        ),
    ],
)
def test_delta_parser_strictly_rejects_malformed_and_invalid_schemas(
    bad_payload, expected_state
):
    ctx = _DeltaCtx()
    before = ctx.effective_spec
    assert _apply_delta_response(ctx, bad_payload, 2, {"t#obs0000"}, "stop") == expected_state
    assert ctx.effective_spec == before
    assert ctx.spec_version == 1
    assert ctx.spec_deltas == []


def test_parse_delta_payload_helper_directly():
    parsed, err = parse_delta_payload('```json\n{"ok": true}\n```')
    assert err is None and parsed == {"ok": True}
    parsed_bad, err_bad = parse_delta_payload("```markdown\n{}\n```")
    assert parsed_bad is None and err_bad is not None


# ===========================================================================
# 4. Target Binary Metadata Extraction & Provenance/Preflight/Verify Wiring
# ===========================================================================


@pytest.mark.parametrize(
    "builder,expected_fmt,expected_arch,expected_stripped",
    [
        (lambda: _make_elf64(0x003E, with_symtab=False), "ELF", "x86_64", True),
        (lambda: _make_elf64(0x003E, with_symtab=True), "ELF", "x86_64", False),
        (lambda: _make_elf64(0x00B7, with_symtab=False), "ELF", "arm64", True),
        (
            lambda: _make_elf32(0x0028, little_endian=False, with_symtab=True),
            "ELF",
            "arm",
            False,
        ),
        (lambda: _make_elf64(0x1234, with_symtab=False), "ELF", "0x1234", True),
        (lambda: _make_pe(0x8664, num_symbols=0, ptr_symtab=0), "PE/COFF", "x86_64", True),
        (
            lambda: _make_pe(0x8664, num_symbols=16, ptr_symtab=128),
            "PE/COFF",
            "x86_64",
            False,
        ),
        (lambda: _make_pe(0x014C, num_symbols=0, ptr_symtab=0), "PE/COFF", "x86", True),
        (
            lambda: _make_pe(
                0x014C, num_symbols=0, ptr_symtab=0, section_names=(b".text", b".debug_i")
            ),
            "PE/COFF",
            "x86",
            False,
        ),
        (lambda: _make_pe(0x7777), "PE/COFF", "0x7777", True),
    ],
)
def test_inspect_binary_synthetic_elf_and_pe_headers(
    tmp_path, builder, expected_fmt, expected_arch, expected_stripped
):
    payload = builder()
    path = tmp_path / "synthetic.bin"
    path.write_bytes(payload)

    meta = inspect_binary(path)
    assert meta["error"] is None
    assert meta["format"] == expected_fmt
    assert meta["arch"] == expected_arch
    assert meta["size_bytes"] == len(payload)
    assert meta["stripped"] is expected_stripped
    assert meta["sha256"] == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize(
    "name,payload",
    [
        ("empty", b""),
        ("unknown_magic", b"plain text or random data\x00\xff\x1a"),
        ("truncated_elf_ident", b"\x7fELF\x02\x01"),
        ("invalid_elf_class", b"\x7fELF\x09\x01\x01" + b"\x00" * 64),
        ("invalid_elf_endian", b"\x7fELF\x02\x09\x01" + b"\x00" * 64),
        ("truncated_elf64_hdr", b"\x7fELF\x02\x01\x01" + b"\x00" * 30),
        (
            "oob_elf_shoff",
            b"\x7fELF\x02\x01\x01"
            + b"\x00" * 9
            + struct.pack("<HHIQQQIHHHHHH", 2, 0x3E, 1, 0, 0, 9999, 0, 64, 0, 0, 64, 2, 0),
        ),
        ("truncated_mz", b"MZ" + b"\x00" * 10),
        ("mz_oob_lfanew", b"MZ" + b"\x00" * 58 + struct.pack("<I", 4096)),
        ("mz_bad_pe_sig", b"MZ" + b"\x00" * 58 + struct.pack("<I", 64) + b"NOPE" + b"\x00" * 24),
        (
            "pe_truncated_sections",
            b"MZ"
            + b"\x00" * 58
            + struct.pack("<I", 64)
            + b"PE\x00\x00"
            + struct.pack("<HHIIIHH", 0x8664, 4, 0, 0, 0, 0, 2)
            + b"\x00" * 40,
        ),
    ],
)
def test_inspect_binary_fails_closed_on_corrupt_or_unknown_payloads(
    tmp_path, name, payload
):
    path = tmp_path / f"{name}.bin"
    path.write_bytes(payload)

    meta = inspect_binary(path)
    assert meta["format"] == "unknown"
    assert meta["arch"] == "unknown"
    assert meta["size_bytes"] == len(payload)
    assert meta["stripped"] is False
    assert meta["sha256"] == hashlib.sha256(payload).hexdigest()
    assert isinstance(meta["error"], str) and meta["error"]


def test_inspect_binary_handles_missing_and_directory_paths(tmp_path):
    missing = inspect_binary(tmp_path / "does_not_exist")
    assert missing["format"] == "unknown"
    assert missing["size_bytes"] == 0
    assert missing["sha256"] is None
    assert missing["stripped"] is False
    assert missing["error"]

    as_dir = inspect_binary(tmp_path)
    assert as_dir["format"] == "unknown"
    assert as_dir["sha256"] is None
    assert as_dir["error"]


def test_native_build_targets_populates_host_metadata(tmp_path, built_targets):
    expected_fmt = "PE/COFF" if sys.platform == "win32" else "ELF"
    for tid in TARGET_IDS:
        entry = built_targets[tid]
        assert entry["format"] == expected_fmt
        assert isinstance(entry["arch"], str) and entry["arch"] != "unknown"
        assert isinstance(entry["size_bytes"], int) and entry["size_bytes"] > 0
        assert isinstance(entry["stripped"], bool)
        assert len(entry["sha256"]) == 64

    unstripped_dir = tmp_path / "bin_unstripped"
    unstripped = build_targets(unstripped_dir, strip_symbols=False)
    for tid in TARGET_IDS:
        assert unstripped[tid]["format"] == expected_fmt
        assert unstripped[tid]["stripped"] is False
        assert unstripped[tid]["size_bytes"] >= built_targets[tid]["size_bytes"]


def test_target_metadata_surfaces_in_provenance_preflight_and_verify(tmp_path):
    # 1. Synthetic bin_dir checked through provenance + preflight
    synth_bin = tmp_path / "synth_bin"
    synth_bin.mkdir()
    elf_bytes = _make_elf64(0x00B7, with_symtab=False)
    (synth_bin / f"pktdec{EXE_SUFFIX}").write_bytes(elf_bytes)

    prov = provenance.collect(bin_dir=synth_bin)
    t_entry = prov["targets"]["targets"]["pktdec"]
    assert t_entry == {
        "format": "ELF",
        "arch": "arm64",
        "size_bytes": len(elf_bytes),
        "stripped": True,
        "sha256": hashlib.sha256(elf_bytes).hexdigest(),
    }

    cfg = ExperimentConfig()
    cfg.experiment_id = "phase1-meta-check"
    cfg.targets = ["pktdec"]
    cfg.arms = ["A"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 8
    cfg.n_heldout = 6
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS

    pf_ok = preflight(cfg, tmp_path / "pf_runs", bin_dir=synth_bin)
    assert pf_ok["ok"], pf_ok["errors"]
    assert pf_ok["info"]["target_binaries"]["targets"]["pktdec"]["arch"] == "arm64"
    pf_text = render_preflight(pf_ok)
    assert "format=ELF arch=arm64" in pf_text

    # Corrupting the target binary on disk causes preflight to block fail-closed
    corrupt_bin = tmp_path / "corrupt_bin"
    corrupt_bin.mkdir()
    (corrupt_bin / f"pktdec{EXE_SUFFIX}").write_bytes(b"\x7fELF\x02")
    pf_bad = preflight(cfg, tmp_path / "pf_bad_runs", bin_dir=corrupt_bin)
    assert not pf_bad["ok"]
    assert any("TARGET BINARY METADATA INVALID (pktdec)" in e for e in pf_bad["errors"])

    # 2. End-to-end experiment -> verify_artifacts surfaces and validates metadata
    runs_root = tmp_path / "exp_runs"
    exp_dir = runs_root / cfg.experiment_id
    generate_splits(cfg, exp_dir / "splits")
    run_experiment(
        cfg,
        runs_root,
        backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        ensure_built=False,
        progress=False,
    )
    evaluate_experiment(cfg, exp_dir)
    build_report(cfg, exp_dir)

    vres = verify_artifacts(cfg, exp_dir)
    assert vres["ok"], vres["errors"]
    v_pkt = vres["target_binaries"]["targets"]["pktdec"]
    assert v_pkt["format"] in ("ELF", "PE/COFF")
    assert v_pkt["arch"] != "unknown"
    assert v_pkt["size_bytes"] > 0
    assert "target binaries   :" in render_verification(vres)

    # Tampering with format in experiment_config.json fails verification closed
    exp_cfg_path = exp_dir / "experiment_config.json"
    exp_cfg = json.loads(exp_cfg_path.read_text(encoding="utf-8"))
    exp_cfg["provenance"]["targets"]["targets"]["pktdec"]["format"] = "unknown"
    exp_cfg_path.write_text(json.dumps(exp_cfg), encoding="utf-8")

    vres_bad = verify_artifacts(cfg, exp_dir)
    assert not vres_bad["ok"]
    assert any(
        REPRO_ERROR in e and "pktdec.format" in e for e in vres_bad["errors"]
    )
