"""Deterministic, benchmark-specific input generation and split construction.

Three disjoint splits per target: initial / refinement / held-out.
Disjointness is enforced at the input level (byte-string level) by construction
and re-verified. Generation is pure: the same (target, counts, base seed)
always yields identical splits. Held-out inputs are produced here but only the
final evaluator may compare them against oracle outputs.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Callable

SPLIT_ORDER = ("initial", "refinement", "heldout")
_SPLIT_OFFSET = {"initial": 11, "refinement": 2222, "heldout": 33333}
MAX_INPUT_BYTES = 4096

# ---------------------------------------------------------------------------
# per-target low level builders (format knowledge lives only in the harness)
# ---------------------------------------------------------------------------

def _mk_pkt(ver: int, typ: int, payload: bytes, ck_delta: int = 0) -> bytes:
    ln = len(payload)
    vt = (ver << 4) | typ
    s = (0x5A + vt + (ln >> 8) + (ln & 0xFF) + sum(payload) + ck_delta) & 0xFF
    return bytes([0xA5, vt, (ln >> 8) & 0xFF, ln & 0xFF]) + payload + bytes([s])


_RL_CHARS = b"abcXYZ019 .-_"

def _rl_literal(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b in (0x2A, 0x5C):  # '*' and '\' must be escaped
            out.append(0x5C)
        out.append(b)
    return bytes(out)


def _rand_token(rng: random.Random) -> bytes:
    kind = rng.randrange(10)
    if kind < 4:
        return str(rng.randint(-40000, 40000)).encode()
    if kind < 5:
        v = rng.randint(0, 0xFFFF)
        return f"{rng.choice(['0x', '0X'])}{v:X}".encode()
    if kind < 6:
        return f"0b{rng.getrandbits(rng.randint(1, 14)):b}".encode()
    if kind < 7:
        v = rng.randint(0, 4095)
        return f"0{v:o}".encode()
    if kind < 8:
        return str(rng.choice([0, -32768, 32767, -1, 1])).encode()
    if kind < 9:
        return rng.choice([b"32768", b"-32769", b"09", b"08", b"0x", b"0b",
                           b"+", b"-", b"12a", b"g", b"0x1g", b"0b12", b"-0x8001"])
    return rng.choice([b"5$", b"0z", b"0o7", b"+-5", b"--3", b"1 2", b"0x7fff", b"010"])


def _draw_pktdec(rng: random.Random) -> bytes:
    strat = rng.randrange(12)
    if strat == 0:
        return _mk_pkt(2, rng.randrange(6), bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 40))))
    if strat == 1:
        parts = [_mk_pkt(2, rng.randrange(6), bytes(rng.getrandbits(8) for _ in range(rng.randrange(0, 20))))
                 for _ in range(rng.randint(2, 3))]
        return b"".join(parts)
    if strat == 2:  # bad magic
        p = bytearray(_mk_pkt(2, rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(1, 30)))))
        p[0] = rng.choice([0x00, 0xA4, 0xA6, 0xFF])
        return bytes(p)
    if strat == 3:  # bad version
        return _mk_pkt(rng.choice([0, 1, 3, 15]), rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(0, 20))))
    if strat == 4:  # bad type
        return _mk_pkt(2, rng.choice([6, 7, 12, 15]), bytes(rng.randrange(256) for _ in range(rng.randrange(0, 20))))
    if strat == 5:  # oversize declared length
        ln = rng.choice([513, 600, 1024, 65535])
        return bytes([0xA5, 0x20, (ln >> 8) & 0xFF, ln & 0xFF]) + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 30)))
    if strat == 6:  # truncation
        p = _mk_pkt(2, rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(1, 30))))
        cut = rng.randrange(1, len(p))
        extra = b"".join(_mk_pkt(2, rng.randrange(6), b"x" * rng.randrange(0, 8)) for _ in range(rng.randrange(0, 2)))
        return (p + extra)[:cut] if rng.random() < 0.5 else p[:cut]
    if strat == 7:  # checksum corruption
        p = bytearray(_mk_pkt(2, rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(1, 30)))))
        p[-1] ^= 0x5A
        return bytes(p)
    if strat == 8:  # boundary payload sizes
        n = rng.choice([0, 1, 511, 512])
        return _mk_pkt(2, rng.choice([0, 5]), bytes(rng.randrange(256) for _ in range(n)))
    if strat == 9:  # valid then invalid tail
        return _mk_pkt(2, rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(0, 12)))) + bytes([rng.randrange(256)])
    if strat == 10:  # random garbage
        return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 24)))
    return _mk_pkt(2, rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(0, 16)))) + \
           _mk_pkt(2, rng.randrange(6), bytes(rng.randrange(256) for _ in range(rng.randrange(0, 16))))


def _draw_binint(rng: random.Random) -> bytes:
    ntok = rng.randint(1, 8)
    toks = [_rand_token(rng) for _ in range(ntok)]
    seps = [rng.choice([b" ", b"  ", b"\t", b"\n", b"\r\n", b" \n"]) for _ in range(ntok - 1)]
    pre = rng.choice([b"", b" ", b"\n", b"\t", b"\r\n"])
    post = rng.choice([b"", b" ", b"\n", b"\t", b"\r\n"])
    out = bytearray(pre)
    for i, t in enumerate(toks):
        out += t
        if i < len(seps):
            out += seps[i]
    out += post
    if rng.random() < 0.12:
        out += rng.choice([b"\x00", b"\xff", b"   "])  # NUL/high-byte inside or trailing ws
    return bytes(out[:MAX_INPUT_BYTES])


def _draw_rld(rng: random.Random) -> bytes:
    out = bytearray()
    mode = rng.randrange(10)
    if mode == 0:
        data = bytes(rng.choice(_RL_CHARS) for _ in range(rng.randrange(1, 30)))
        return _rl_literal(data)
    if mode == 1:
        for _ in range(rng.randint(1, 5)):
            out += _rl_literal(bytes(rng.choice(_RL_CHARS) for _ in range(rng.randrange(1, 6))))
            out += f"*{rng.randint(1, 64)};".encode() + bytes([rng.choice(_RL_CHARS)])
        return bytes(out)
    if mode == 2:  # dangling escape
        return _rl_literal(bytes(rng.choice(_RL_CHARS) for _ in range(rng.randrange(1, 10)))) + b"\\"
    if mode == 3:  # malformed run
        return _rl_literal(b"abc") + rng.choice([b"*.a", b"*a;x", b"*12", b"*", b"*;", b"*0;a",
                                                 b"*65;a", b"*999;z", b"*-1;a"])
    if mode == 4:  # literals needing escapes
        return _rl_literal(bytes([rng.choice([0x2A, 0x5C, 0x61, 0x42, 0x0A]) for _ in range(rng.randrange(1, 12))]))
    if mode == 5:  # output near limit
        n = rng.randint(60, 63)
        return b"*64;A" * n + _rl_literal(b"tail")
    if mode == 6:  # output over limit
        return b"*64;A" * rng.randint(64, 66)
    if mode == 7:  # over limit exactly at boundary then extra
        return b"*64;A" * 63 + b"*64;B" + bytes(rng.choice(_RL_CHARS) for _ in range(rng.randrange(1, 8)))
    if mode == 8:
        return rng.choice([b"", b"\\", b"*1;x", b"*64;x"])
    # mixed random
    for _ in range(rng.randint(1, 4)):
        if rng.random() < 0.5:
            out += _rl_literal(bytes(rng.choice(_RL_CHARS) for _ in range(rng.randrange(1, 8))))
        else:
            out += f"*{rng.randint(1, 64)};".encode() + bytes([rng.choice(_RL_CHARS)])
    return bytes(out)


_CK_MODES = [b"all", b"sum8", b"xor8", b"f16", b"crc16"]

def _draw_cksum(rng: random.Random) -> bytes:
    mode = rng.randrange(11)
    datalen = rng.choice([0, 1, 2, 3, 16, 64, 255, 256, rng.randrange(0, 512)])
    data = bytes(rng.randrange(256) for _ in range(datalen))
    if mode == 0:
        return data
    if mode == 1:
        return b"!" + rng.choice(_CK_MODES) + b"\n" + data
    if mode == 2:
        return b"!bogus\n" + data
    if mode == 3:
        return b"!" + data  # no newline -> bad mode line (data may be empty)
    if mode == 4:
        return b"!all\r\n" + data
    if mode == 5:
        return b"!" + rng.choice([b"ALL", b" f16", b"sum8 ", b"crc", b""]) + b"\n" + data
    if mode == 6:  # data containing bang-ish content
        return rng.choice(_CK_MODES)[:0] + b"prefix!" + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 30)))
    if mode == 7:  # mode then data starting with bang
        return b"!all\n!" + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 20)))
    if mode == 8:
        return b"!f16\n" + bytes([0xFF]) * rng.choice([254, 255, 256, 257])
    if mode == 9:
        return b"!crc16\n" + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 64)))
    return b"!" + rng.choice(_CK_MODES) + b"\n" + data


_KV_STRINGS = [b"hello", b"a b", b"a#b", b"a;b", b"", b"  spaced  ", b"5", b"true",
               b"x' y", b'x" y', b"[br]", b"tab\there", b"multi\nline" ]

def _rand_kv_key(rng: random.Random) -> bytes:
    return rng.choice([b"key", b"name", b"path", b"a.b", b"c_d", b"x-1", b"timeout",
                       b"host", b"port", b"flag", b"v", b"k2", b"z9"])

def _rand_kv_value(rng: random.Random) -> bytes:
    v = rng.choice(_KV_STRINGS)
    if v in (b"a b", b"a#b", b"a;b", b"", b"  spaced  ", b"x' y", b'x" y', b"[br]",
             b"tab\there", b"multi\nline", b"v"):
        # values with special chars must be quoted by the writer
        style = rng.randrange(3)
        if style == 0:
            esc = v.replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n").replace(b"\t", b"\\t")
            return b'"' + esc + b'"'
        if style == 1 and b"'" not in v:
            return b"'" + v.replace(b"\\", b"\\\\").replace(b"'", b"\\'") + b"'"
        elif style == 1:
            return b"'" + v + b"'"
        return v if v not in (b"", b"  ") else b'""'
    return v

def _draw_kvparse(rng: random.Random) -> bytes:
    crlf = rng.random() < 0.25
    eol = b"\r\n" if crlf else b"\n"
    lines: list[bytes] = []
    if rng.random() < 0.3:
        lines.append(rng.choice([b"# comment", b"; semi comment", b"   # indented", b""]))
    nsec = rng.randint(1, 3)
    bad = rng.random() < 0.35
    for s in range(nsec):
        sec = rng.choice([b"db", b"net", b"app", b"sec-1", b"x.y"])
        if bad and s == nsec - 1 and rng.random() < 0.4:
            lines.append(rng.choice([b"[" + sec, sec + b"]", b"[]", b"[" + sec + b" x]", b"[x]y"]))
        else:
            lines.append(b"[" + sec + b"]")
        for _ in range(rng.randint(0, 4)):
            k = _rand_kv_key(rng)
            v = _rand_kv_value(rng)
            eq = rng.choice([b"=", b" =", b"= ", b" = "])
            lines.append(k + eq + v)
        if rng.random() < 0.3:
            lines.append(rng.choice([b"", b"# inner", b"  "]))
    if bad:
        kind = rng.randrange(7)
        target_line = rng.randrange(len(lines))
        if kind == 0:  # missing '='
            lines.insert(target_line, b"justtext")
        elif kind == 1:  # duplicate key (insert into last section)
            lines.insert(target_line, b"key=dup")
            lines.insert(target_line, b"key=orig")
        elif kind == 2:  # duplicate section
            lines.insert(target_line, b"[" + rng.choice([b"db", b"net", b"app", b"sec-1", b"x.y"]) + b"]")
        elif kind == 3:  # key before any section
            lines.insert(0, b"early=1")
        elif kind == 4:  # bad key chars
            lines.insert(target_line, rng.choice([b"a b=c", b"=v", b"ke y=2"]))
        elif kind == 5:  # quote problems
            lines.insert(target_line, rng.choice([b'k="unterminated', b"k='unterm", b"k=\"a\"b",
                                                  b"q=unquoted'special'", b'e="bad \\x escape"']))
        else:  # section issues
            lines.insert(target_line, rng.choice([b"[bad name]", b"[no-close", b"[a b]"]))
    body = eol.join(lines)
    if rng.random() < 0.6:
        body += eol
    if rng.random() < 0.06:
        body += rng.choice([b"\x00", b"trailing no newline"])
    return body[:MAX_INPUT_BYTES]


_DRAWERS: dict[str, Callable[[random.Random], bytes]] = {
    "pktdec": _draw_pktdec,
    "binint": _draw_binint,
    "rld": _draw_rld,
    "cksum": _draw_cksum,
    "kvparse": _draw_kvparse,
}

# ---------------------------------------------------------------------------
# split-specific fixed edge pools (by construction disjoint across splits)
# ---------------------------------------------------------------------------

def _fixed_pool(target: str, split: str) -> list[bytes]:
    if target == "pktdec":
        if split == "initial":
            return [b"", _mk_pkt(2, 0, b""), _mk_pkt(2, 3, b"hello"), b"\x00"]
        if split == "refinement":
            return [b"\xa5", _mk_pkt(1, 0, b"ab"), _mk_pkt(2, 6, b"ab"), _mk_pkt(2, 4, b"xy", ck_delta=1)]
        return [_mk_pkt(3, 2, b"\x01\x02"), b"\xa5\x20", _mk_pkt(2, 5, b"")]
    if target == "binint":
        if split == "initial":
            return [b"", b"0", b"-1", b" 10\t20\n", b"0x10"]
        if split == "refinement":
            return [b"0b11", b"010", b"-32768", b"32767 ", b"32768"]
        return [b"-32769", b"0x7fff", b"0x8000", b"1 09", b"+\n"]
    if target == "rld":
        if split == "initial":
            return [b"", b"a", b"*3;x", b"\\*", b"ab\\cd"]
        if split == "refinement":
            return [b"*64;x", b"*0;x", b"*65;x", b"\\", b"*12"]
        return [b"*2;\\", b"\\\\", b"*1;*", b"*63;y", b"*.;z"]
    if target == "cksum":
        if split == "initial":
            return [b"", b"abc", b"!all\n", b"!f16\nxy"]
        if split == "refinement":
            return [b"!", b"!zz\n", b"!all\r\nq", b"x!y"]
        return [b"!sum8\n", b"!crc16\n", b"!all", b"\x00"]
    if target == "kvparse":
        if split == "initial":
            return [b"", b"[s]\n", b"[s]\nk=v\n", b"# only comment\n"]
        if split == "refinement":
            return [b"k=v\n", b"[s]\n[s]\n", b"[s]\nbadline\n", b"[s]\nk=1\nk=2\n"]
        return [b"[s]\r\nk=v\r\n", b'[s]\nk="q\n', b"[a b]\n", b"[s]\n k = \n"]
    raise KeyError(target)


def build_splits(target: str, n_initial: int, n_refinement: int, n_heldout: int,
                 base_seed: int) -> dict[str, list[bytes]]:
    """Build the three disjoint splits for one target. Deterministic."""
    if target not in _DRAWERS:
        raise KeyError(target)
    counts = {"initial": n_initial, "refinement": n_refinement, "heldout": n_heldout}
    used: set[bytes] = set()
    splits: dict[str, list[bytes]] = {}
    # fixed pools first, so split-specific edge cases are always present
    for split in SPLIT_ORDER:
        fixed = _fixed_pool(target, split)
        for item in fixed:
            if len(item) > MAX_INPUT_BYTES:
                raise ValueError(f"{target}/{split}: fixed input exceeds {MAX_INPUT_BYTES}")
        dup = [x for x in fixed if x in used]
        if dup:
            raise ValueError(f"{target}/{split}: fixed edge pool overlaps another split: {dup!r}")
        used.update(fixed)
        splits[split] = list(fixed)

    for split in SPLIT_ORDER:
        rng = random.Random(f"{base_seed}:{target}:{_SPLIT_OFFSET[split]}")
        need = counts[split] - len(splits[split])
        guard = 0
        while need > 0:
            guard += 1
            if guard > 200000:
                raise RuntimeError(f"{target}/{split}: unable to draw enough unique inputs")
            cand = _DRAWERS[target](rng)
            if len(cand) > MAX_INPUT_BYTES or cand in used:
                continue
            used.add(cand)
            splits[split].append(cand)
            need -= 1
    # explicit disjointness verification
    for a in SPLIT_ORDER:
        for b in SPLIT_ORDER:
            if a >= b:
                continue
            inter = set(splits[a]) & set(splits[b])
            if inter:
                raise ValueError(f"{target}: {a} and {b} overlap on {len(inter)} inputs")
    for split in SPLIT_ORDER:
        if len(splits[split]) != counts[split]:
            raise AssertionError(f"{target}/{split}: wrong size")
    return splits


# ---------------------------------------------------------------------------
# persistence (lossless: hex) + manifest with recorded seeds
# ---------------------------------------------------------------------------

def save_splits(out_dir: Path, target: str, splits: dict[str, list[bytes]],
                base_seed: int, counts: dict[str, int]) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"target": target, "generator_seed": base_seed, "counts": counts, "splits": {}}
    for split, items in splits.items():
        hexes = [x.hex() for x in items]
        digest = hashlib.sha256("\n".join(hexes).encode()).hexdigest()
        path = out_dir / f"{target}.{split}.hex"
        path.write_text("\n".join(hexes) + "\n")
        manifest["splits"][split] = {"file": path.name, "n": len(items), "sha256": digest}
    (out_dir / f"{target}.manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return manifest


def load_splits(out_dir: Path, target: str, split: str) -> list[bytes]:
    path = Path(out_dir) / f"{target}.{split}.hex"
    lines = path.read_text().splitlines()
    # NB: empty lines are meaningful - the empty input b"" has hex "".
    # splitlines() only drops the trailing newline, so all inputs survive.
    return [bytes.fromhex(x) for x in lines]


def verify_all_disjoint(out_dir: Path, targets: list[str]) -> dict[str, bool]:
    result: dict[str, bool] = {}
    for t in targets:
        sets = {s: set(load_splits(out_dir, t, s)) for s in SPLIT_ORDER}
        ok = all(sets[a].isdisjoint(sets[b])
                 for a in SPLIT_ORDER for b in SPLIT_ORDER if a < b)
        result[t] = ok
    return result
