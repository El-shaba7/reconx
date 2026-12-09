"""Differential engine, source extraction, observation conventions."""

from __future__ import annotations

import sys

from reconx.candidate import compile_candidate, extract_c_source
from reconx.diff import Counterexample, select_new
from reconx.observe import Observation, run_observed
from reconx.config import ProcessLimits


def test_extract_fenced_block():
    text = "summary\n```c\n#include <stdio.h>\nint main(void){return 0;}\n```\ntrailing"
    src = extract_c_source(text)
    assert src is not None and src.startswith("#include") and "int main" in src


def test_extract_last_block_wins():
    text = ("```c\nint broken(\n```\ntry again\n"
            "```c\n#include <stdio.h>\nint main(void){return 0;}\n```")
    src = extract_c_source(text)
    assert "int main" in src and "int broken" not in src


def test_extract_unfenced_fallback():
    text = "blah\n#include <stdio.h>\nint main(void){return 0;}\n"
    src = extract_c_source(text)
    assert src is not None and src.startswith("#include")


def test_extract_none():
    assert extract_c_source("") is None
    assert extract_c_source("no code here at all") is None


def test_observation_diff_fields():
    a = Observation(b"x", b"", 0)
    b = Observation(b"y", b"", 1)
    assert a.differing_fields(b) == ["stdout", "exit"]
    assert Observation(b"x", b"", 0).matches(a)


def test_timeout_and_output_limit_flags(tmp_path):
    lim = ProcessLimits(timeout_s=0.3, mem_mb=128, out_cap_bytes=64)
    obs = run_observed([sys.executable, "-c", "import time; time.sleep(3)"], b"",
                       timeout_s=lim.timeout_s, mem_mb=lim.mem_mb,
                       out_cap_bytes=lim.out_cap_bytes)
    assert obs.timed_out and obs.exit_code == 124 and obs.stdout == b""
    big = run_observed(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'A' * 500 + b'\\n')"],
        b"", timeout_s=5, mem_mb=128, out_cap_bytes=64,
    )
    assert big.output_limit and len(big.stdout) <= 64


def _cex(inp: bytes, cex_id: str) -> Counterexample:
    return Counterexample(cex_id=cex_id, input=inp, oracle_stdout=b"a",
                          oracle_stderr=b"", oracle_exit=0, cand_stdout=b"b",
                          cand_stderr=b"", cand_exit=0, fields=("stdout",), round=0)


def test_select_new_skips_disclosed_and_flags_recurring():
    pool = [_cex(b"i1", "c1"), _cex(b"i2", "c2"), _cex(b"i1", "c3"), _cex(b"i3", "c4")]
    sel = select_new(pool, disclosed={b"i1"}, limit=2)
    assert [c.input for c in sel] == [b"i2", b"i3"]
    assert pool[0].recurring and pool[2].recurring
    assert not pool[1].recurring


def test_compile_candidate_roundtrip(tmp_path):
    src = "#include <stdio.h>\nint main(void){putchar(getchar());return 0;}\n"
    cand = compile_candidate(src, tmp_path)
    assert cand.ok and not cand.broken


def test_compile_failure_is_broken(tmp_path):
    cand = compile_candidate("int main( {", tmp_path)
    assert cand.broken and "error" in cand.compile_stderr.lower()
