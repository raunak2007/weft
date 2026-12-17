"""Loom assembler.

Syntax (one instruction per line, `;` or `//` comments):

    .program uart_tx          ; optional name
    .side_set 1 [pindirs]     ; side-set bit count (and target)
    .define BAUD 7            ; numeric constant
    label:
    .wrap_target
        pull        side 1
        set x, 7    side 0 [7]
    bit:
        out pins, 1
        jmp x--, bit [6]
    .wrap

Instructions:
    jmp [cond,] target       cond: !x x-- !y y-- x!=y pin !osre
    wait <0|1> gpio <n> | pin <n> | irq <n> [rel] | jmppin
    in  <pins|x|y|null|crc|status|isr|osr>, <n>
    out <pins|x|y|null|pindirs|pc|isr|crc>, <n>
    push [iffull] [block|noblock]       (default: block)
    pull [ifempty] [block|noblock]
    mov <pins|x|y|pindirs|crc|pc|isr|osr>, [~|!|::]<pins|x|y|null|crc|status|isr|osr>
    irq [set|wait|clear] <n> [rel]
    set <pins|x|y|pindirs>, <value>
    nop                               (= mov y, y)
Every instruction may end with `side <v>` and/or `[delay]`.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field

JMP_COND = {"": 0, "!x": 1, "x--": 2, "!y": 3, "y--": 4, "x!=y": 5, "pin": 6, "!osre": 7}
SRC = {"pins": 0, "x": 1, "y": 2, "null": 3, "crc": 4, "status": 5, "isr": 6, "osr": 7}
OUT_DST = {"pins": 0, "x": 1, "y": 2, "null": 3, "pindirs": 4, "pc": 5, "isr": 6, "crc": 7}
MOV_DST = {"pins": 0, "x": 1, "y": 2, "pindirs": 3, "crc": 4, "pc": 5, "isr": 6, "osr": 7}
SET_DST = {"pins": 0, "x": 1, "y": 2, "pindirs": 4}


class AsmError(Exception):
    pass


@dataclass
class Program:
    name: str = ""
    code: list = field(default_factory=list)
    labels: dict = field(default_factory=dict)
    side_count: int = 0
    side_pindir: bool = False
    wrap_bottom: int = 0
    wrap_top: int = -1

    def __post_init__(self):
        if self.wrap_top < 0:
            self.wrap_top = max(len(self.code) - 1, 0)

    def execctrl(self, jmp_pin: int = 0, status_sel: bool = False) -> int:
        return (self.wrap_bottom | self.wrap_top << 5 | jmp_pin << 10
                | int(self.side_pindir) << 15 | int(status_sel) << 16)


def _num(tok: str, defines: dict) -> int:
    tok = tok.strip()
    if tok in defines:
        return defines[tok]
    try:
        return int(tok, 0)
    except ValueError:
        raise AsmError(f"bad number {tok!r}") from None


def assemble(text: str) -> Program:
    defines: dict[str, int] = {}
    lines = []
    side_count, side_pindir, name = 0, False, ""
    wrap_bottom, wrap_top = None, None
    labels: dict[str, int] = {}

    # pass 1: directives, labels, addresses
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = re.split(r";|//", raw, maxsplit=1)[0].strip()
        if not line:
            continue
        while True:
            m = re.match(r"^([A-Za-z_]\w*):\s*(.*)$", line)
            if not m:
                break
            labels[m.group(1)] = len(lines)
            line = m.group(2).strip()
        if not line:
            continue
        if line.startswith("."):
            parts = line.split()
            d = parts[0].lower()
            if d == ".program":
                name = parts[1] if len(parts) > 1 else ""
            elif d == ".side_set":
                side_count = int(parts[1])
                side_pindir = "pindirs" in parts[2:]
                if not 0 <= side_count <= 5:
                    raise AsmError(f"line {lineno}: side_set count must be 0..5")
            elif d == ".define":
                defines[parts[1]] = _num(parts[2], defines)
            elif d == ".wrap_target":
                wrap_bottom = len(lines)
            elif d == ".wrap":
                wrap_top = len(lines) - 1
            else:
                raise AsmError(f"line {lineno}: unknown directive {d}")
            continue
        lines.append((lineno, line))

    if len(lines) > 32:
        raise AsmError(f"program has {len(lines)} instructions; an engine holds 32")

    code = []
    for lineno, line in lines:
        try:
            code.append(_encode(line, labels, defines, side_count))
        except AsmError as e:
            raise AsmError(f"line {lineno}: {e}  [{line}]") from None
    return Program(name=name, code=code, labels=labels, side_count=side_count,
                   side_pindir=side_pindir,
                   wrap_bottom=wrap_bottom or 0,
                   wrap_top=len(code) - 1 if wrap_top is None else wrap_top)


def _encode(line: str, labels: dict, defines: dict, side_count: int) -> int:
    delay = 0
    m = re.search(r"\[\s*([^\]]+)\]\s*$", line)
    if m:
        delay = _num(m.group(1), defines)
        line = line[: m.start()].strip()
    side = None
    m = re.search(r"\bside\s+(\S+)\s*$", line)
    if m:
        side = _num(m.group(1), defines)
        line = line[: m.start()].strip()
    if side is not None and side_count == 0:
        raise AsmError("side-set used without .side_set")
    if side_count and side is None:
        raise AsmError("this program uses .side_set; every instruction needs `side`")
    max_delay = (1 << (5 - side_count)) - 1
    if not 0 <= delay <= max_delay:
        raise AsmError(f"delay {delay} out of range 0..{max_delay}")
    if side is not None and not 0 <= side < (1 << side_count):
        raise AsmError(f"side value {side} out of range")
    dfld = ((side or 0) << (5 - side_count)) | delay

    toks = line.replace(",", " ").split()
    mn, args = toks[0].lower(), [t.lower() for t in toks[1:]]

    def target(t):
        if t in labels:
            return labels[t]
        return _num(t, defines) & 31

    def count(t):
        n = _num(t, defines)
        if not 1 <= n <= 32:
            raise AsmError("bit count must be 1..32")
        return n & 31

    if mn == "nop":
        op, arg = 5, (2 << 5) | 2
    elif mn == "jmp":
        cond = args[0] if len(args) == 2 else ""
        if cond not in JMP_COND:
            raise AsmError(f"bad jmp condition {cond!r}")
        op, arg = 0, JMP_COND[cond] << 5 | target(args[-1])
    elif mn == "wait":
        pol = _num(args[0], defines)
        src = args[1]
        if src == "gpio":
            arg = 0 << 5 | _num(args[2], defines)
        elif src == "pin":
            arg = 1 << 5 | _num(args[2], defines)
        elif src == "irq":
            arg = 2 << 5 | (_num(args[2], defines) & 7) | (0x10 if "rel" in args[3:] else 0)
        elif src == "jmppin":
            arg = 3 << 5
        else:
            raise AsmError(f"bad wait source {src!r}")
        op, arg = 1, (pol & 1) << 7 | arg
    elif mn == "in":
        if args[0] not in SRC:
            raise AsmError(f"bad in source {args[0]!r}")
        op, arg = 2, SRC[args[0]] << 5 | count(args[1])
    elif mn == "out":
        if args[0] not in OUT_DST:
            raise AsmError(f"bad out destination {args[0]!r}")
        op, arg = 3, OUT_DST[args[0]] << 5 | count(args[1])
    elif mn in ("push", "pull"):
        flag = "iffull" if mn == "push" else "ifempty"
        blk = 0 if "noblock" in args else 1
        op, arg = 4, (mn == "pull") << 7 | (flag in args) << 6 | blk << 5
    elif mn == "mov":
        dst, src = args[0], args[1]
        mop = 0
        if src.startswith("::"):
            mop, src = 2, src[2:]
        elif src[0] in "~!":
            mop, src = 1, src[1:]
        if dst not in MOV_DST or src not in SRC:
            raise AsmError("bad mov operands")
        op, arg = 5, MOV_DST[dst] << 5 | mop << 3 | SRC[src]
    elif mn == "irq":
        mode = "set"
        if args and args[0] in ("set", "nowait", "wait", "clear"):
            mode = args.pop(0)
        idx = _num(args[0], defines) & 7 | (0x10 if "rel" in args[1:] else 0)
        op, arg = 6, (mode == "clear") << 6 | (mode == "wait") << 5 | idx
    elif mn == "set":
        if args[0] not in SET_DST:
            raise AsmError(f"bad set destination {args[0]!r}")
        v = _num(args[1], defines)
        if not 0 <= v <= 31:
            raise AsmError("set value must be 0..31")
        op, arg = 7, SET_DST[args[0]] << 5 | v
    else:
        raise AsmError(f"unknown instruction {mn!r}")
    return op << 13 | dfld << 8 | arg


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    if not argv:
        print("usage: python -m loom.asm prog.loom", file=sys.stderr)
        return 2
    prog = assemble(open(argv[0]).read())
    print(f"; {prog.name}  side_set={prog.side_count}{' pindirs' if prog.side_pindir else ''}"
          f"  wrap {prog.wrap_bottom}..{prog.wrap_top}")
    for i, w in enumerate(prog.code):
        print(f"{i:2d}: {w:04x}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
