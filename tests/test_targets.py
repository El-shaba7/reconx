"""Target binaries + oracle: native build, deterministic byte-exact observables.

Expectations mirror the documented behavior of the reference targets in
targets/*.c (which are never shown to any model role).
"""

from __future__ import annotations

import os
import sys

import pytest

from reconx.config import ProcessLimits
from reconx.observe import run_observed
from reconx.targets import TARGET_IDS, load_oracle


def test_all_targets_build(built_targets):
    assert set(built_targets) == set(TARGET_IDS)
    for tid, info in built_targets.items():
        assert os.path.exists(info["path"]), tid


def test_oracle_deterministic(oracle_factory):
    for tid in TARGET_IDS:
        oracle = oracle_factory(tid)
        a = oracle.observe(b"anything\n")
        b = oracle.observe(b"anything\n")
        assert a.key() == b.key(), tid


# ---------------------------------------------------------------------- pktdec

def _pkt(ver: int, typ: int, payload: bytes, ck_delta: int = 0) -> bytes:
    ln = len(payload)
    vt = (ver << 4) | typ
    s = (0x5A + vt + (ln >> 8) + (ln & 0xFF) + sum(payload) + ck_delta) & 0xFF
    return bytes([0xA5, vt, (ln >> 8) & 0xFF, ln & 0xFF]) + payload + bytes([s])


def test_pktdec(oracle_factory):
    o = oracle_factory("pktdec")
    assert o.observe(b"").exit_code == 0 and o.observe(b"").stdout == b""
    assert o.observe(b"\x00\x00\x00\x00\x00").exit_code == 2          # bad magic
    good = _pkt(2, 3, b"hello")
    obs = o.observe(good)
    assert obs.exit_code == 0 and obs.stdout == b"t3 68656c6c6f\n"
    assert o.observe(_pkt(1, 0, b"ab")).exit_code == 3                 # bad version
    assert o.observe(_pkt(2, 6, b"ab")).exit_code == 7                 # bad type
    assert o.observe(bytes([0xA5, 0x20, 0x02, 0x01])).exit_code == 4   # oversize len
    assert o.observe(bytes([0xA5, 0x20, 0x00, 0x0A])).exit_code == 5   # truncated
    assert o.observe(_pkt(2, 0, b"xy", ck_delta=1)).exit_code == 6     # checksum
    multi = _pkt(2, 0, b"a") + _pkt(2, 5, b"")
    m = o.observe(multi)
    assert m.exit_code == 0 and m.stdout == b"t0 61\nt5 \n"


# ---------------------------------------------------------------------- binint

def test_binint(oracle_factory):
    o = oracle_factory("binint")
    assert o.observe(b"42\n").stdout == b"0:42\n"
    assert o.observe(b"0x10\n").stdout == b"0:16\n"
    assert o.observe(b"1 0x10\n").stdout == b"0:1\n1:16\n"
    assert o.observe(b"09\n").exit_code == 12    # radix (octal base, digit 9)
    assert o.observe(b"32768\n").exit_code == 11  # range
    assert o.observe(b"-32769\n").exit_code == 11
    assert o.observe(b"5$\n").exit_code == 10    # syntax
    assert o.observe(b"+\n").exit_code == 10
    assert o.observe(b"  \n").exit_code == 0     # whitespace only


# ------------------------------------------------------------------------ rld

def test_rld(oracle_factory):
    o = oracle_factory("rld")
    assert o.observe(b"a").stdout == b"a"
    assert o.observe(b"*3;x").stdout == b"xxx"
    assert o.observe(b"\\*").stdout == b"*"
    assert o.observe(b"\\").exit_code == 3       # dangling escape
    assert o.observe(b"*.a").exit_code == 2      # bad run
    assert o.observe(b"*12").exit_code == 2
    assert o.observe(b"*0;x").exit_code == 4     # run length bounds
    assert o.observe(b"*65;x").exit_code == 4
    exact = b"*64;A" * 64                        # exactly MAX_OUTPUT bytes
    obs = o.observe(exact)
    assert obs.exit_code == 0 and len(obs.stdout) == 4096
    assert o.observe(exact + b"z").exit_code == 5  # output too long


# ---------------------------------------------------------------------- cksum

def test_cksum(oracle_factory):
    o = oracle_factory("cksum")
    all_lines = o.observe(b"!all\nabc")
    assert all_lines.exit_code == 0
    assert all_lines.stdout.startswith(b"len=3\nsum8=")
    assert b"xor8=" in all_lines.stdout and b"f16=" in all_lines.stdout \
        and b"crc16=" in all_lines.stdout
    one = o.observe(b"!sum8\nabc")
    assert one.stdout == b"sum8=%d\n" % (sum(b"abc") & 0xFF)
    assert o.observe(b"!bogus\n").exit_code == 3   # unknown mode
    assert o.observe(b"!").exit_code == 2          # bad mode line (no newline)
    assert o.observe(b"abc").stdout.startswith(b"len=3\n")  # default = all


# --------------------------------------------------------------------- kvparse

def test_kvparse(oracle_factory):
    o = oracle_factory("kvparse")
    assert o.observe(b"[s]\n").exit_code == 0 and o.observe(b"[s]\n").stdout == b"[s]\n"
    assert o.observe(b"[s]\r\nk=v\r\n").stdout == b"[s]\nk=v\n"  # CRLF tolerance
    assert o.observe(b"no_section=1\n").exit_code == 2           # no-section
    assert o.observe(b"[s]\nbadline\n").exit_code == 3           # no-equals
    assert o.observe(b"[s]\n[t]\n[s]\n").exit_code == 4          # dup-section
    assert o.observe(b"[s]\nk=1\nk=2\n").exit_code == 5          # dup-key
    assert o.observe(b"[s\n").exit_code == 6                     # bad-section
    assert o.observe(b"[s]\na b=1\n").exit_code == 7             # bad-key
    assert o.observe(b'[s]\nk="unterminated\n').exit_code == 9   # unterminated
    assert o.observe(b'[s]\nk=v"junk\n').exit_code == 8          # bad-value
    q = o.observe(b'[s]\nk="a b"\n')
    assert q.stdout == b'[s]\nk="a b"\n'                          # re-quoted canonically


def test_timeout_convention_applied_identically(limits):
    obs = run_observed([sys.executable, "-c", "import time; time.sleep(5)"], b"",
                       timeout_s=0.4, mem_mb=limits.mem_mb,
                       out_cap_bytes=limits.out_cap_bytes)
    assert obs.timed_out is True
    assert obs.exit_code == 124
