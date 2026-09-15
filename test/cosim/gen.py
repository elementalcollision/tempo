#!/usr/bin/env python3
"""Constrained-random TEMPO program generator for ISS-vs-RTL co-simulation.

Emits assembly text (so the same source goes through the real assembler for both
the ISS and the RTL). Programs always terminate: conditional branches only jump
forward, loops are DJNZ with a fresh counter register and a straight-line body,
subroutines are leaf. Data lives in words 0x300..0x3FF (bytes 0xC00..0xFFF).
Architectural state to compare after HALT: r1..r7 of thread 0, POUT, PINCFG,
memory words 0x300..0x3FF, HALTCODE, and the cycle count at HALT.

Usage: gen.py --seed N [--len 60] [--pins] [--time] [--mem] -o prog.s
"""
import argparse
import random

REGS = ["r1", "r2", "r3", "r4", "r5", "r6"]  # r7 reserved for JAL link
DATA_BASE = 0xC00
DATA_WORDS = 256

ALU_RR = ["add", "sub", "and", "or", "xor", "sll", "srl", "sra", "slt", "sltu", "ror"]
ALU_RI = ["addi", "andi", "ori", "xori", "slti", "sltiu"]
SHIFT_I = ["slli", "srli", "srai", "rori"]
BRANCH = ["beq", "bne", "blt", "bge", "bltu", "bgeu"]


class Gen:
    def __init__(self, seed, length=60, pins=False, time_ops=False, mem=True):
        self.r = random.Random(seed)
        self.length = length
        self.pins = pins
        self.time_ops = time_ops
        self.mem = mem
        self.lines = []
        self.nlabel = 0

    def label(self):
        self.nlabel += 1
        return f"L{self.nlabel}"

    def emit(self, s):
        self.lines.append("        " + s)

    def reg(self, exclude=()):
        return self.r.choice([x for x in REGS if x not in exclude])

    def imm16s(self):
        return self.r.choice([0, 1, -1, 2, 0x7FFF, -0x8000, self.r.randint(-32768, 32767)])

    def imm16u(self):
        return self.r.choice([0, 1, 0xFFFF, 0x8000, self.r.randint(0, 0xFFFF)])

    def simple(self):
        """One straight-line instruction with no control flow."""
        k = self.r.random()
        if k < 0.30:
            self.emit(f"{self.r.choice(ALU_RR)} {self.reg()}, {self.reg()}, {self.reg()}")
        elif k < 0.50:
            op = self.r.choice(ALU_RI)
            imm = self.imm16u() if op in ("andi", "ori", "xori") else self.imm16s()
            self.emit(f"{op} {self.reg()}, {self.reg()}, {imm}")
        elif k < 0.58:
            self.emit(f"{self.r.choice(SHIFT_I)} {self.reg()}, {self.reg()}, {self.r.randint(0, 31)}")
        elif k < 0.64:
            self.emit(f"lui {self.reg()}, {self.imm16u()}")
        elif k < 0.70:
            self.emit(f"li {self.reg()}, {self.r.choice([0, -1, 0x12345678, 0x80000000, self.r.getrandbits(32)])}")
        elif k < 0.74:
            self.emit(f"brev {self.reg()}, {self.reg()}")
        elif k < 0.78:
            self.emit(f"sext {self.reg()}, {self.reg()}, {self.r.randint(0, 31)}")
        elif k < 0.82:
            pos = self.r.randint(0, 31)
            self.emit(f"bfe {self.reg()}, {self.reg()}, {pos}, {self.r.randint(1, 32 - pos)}")
        elif k < 0.92 and self.mem:
            base = self.reg()
            off = self.r.randint(0, DATA_WORDS - 17) * 4
            # keep the base in range: base = DATA_BASE + small multiple of 4 first
            self.emit(f"li {base}, {DATA_BASE + self.r.randint(0, 15) * 4}")
            if self.r.random() < 0.5:
                if self.r.random() < 0.7:
                    self.emit(f"sw {self.reg(exclude=(base,))}, [{base} + {off}]")
                else:
                    self.emit(f"sb {self.reg(exclude=(base,))}, [{base} + {off + self.r.randint(0, 3)}]")
            else:
                if self.r.random() < 0.7:
                    self.emit(f"lw {self.reg(exclude=(base,))}, [{base} + {off}]")
                else:
                    self.emit(f"lb {self.reg(exclude=(base,))}, [{base} + {off + self.r.randint(0, 3)}]")
        elif k < 0.96 and self.pins:
            m = self.r.getrandbits(16)
            c = self.r.random()
            if c < 0.3:
                self.emit(f"setp {m}")
            elif c < 0.6:
                self.emit(f"clrp {m}")
            elif c < 0.8:
                self.emit(f"outp {self.reg()}, {m}")
            elif c < 0.9:
                self.emit(f"inp {self.reg()}")
            else:
                self.emit(f"pincfg {self.reg()}")
        elif k < 0.99 and self.time_ops:
            rt = self.reg()
            self.emit(f"rdtime {rt}")
            self.emit(f"waitt {rt}, {self.r.randint(0, 40)}")
            self.emit(f"li {rt}, 0")     # absolute TIME differs between ISS and RTL (host load latency)
        else:
            self.emit("nop")

    def block(self, n):
        for _ in range(n):
            self.simple()

    def forward_branch(self):
        lab = self.label()
        op = self.r.choice(BRANCH + ["bbs", "bbc", "bz", "bnz"])
        if op in ("bbs", "bbc"):
            self.emit(f"{op} {self.reg()}, {self.r.randint(0, 31)}, {lab}")
        elif op in ("bz", "bnz"):
            self.emit(f"{op} {self.reg()}, {lab}")
        else:
            self.emit(f"{op} {self.reg()}, {self.reg()}, {lab}")
        self.block(self.r.randint(1, 4))
        self.lines.append(f"{lab}:")

    def loop(self):
        cnt = self.reg()
        lab = self.label()
        self.emit(f"li {cnt}, {self.r.randint(1, 5)}")
        self.lines.append(f"{lab}:")
        # body must not touch the counter
        saved = REGS[:]
        try:
            REGS.remove(cnt)
            self.block(self.r.randint(1, 3))
        finally:
            REGS[:] = saved
        self.emit(f"djnz {cnt}, {lab}")

    def call(self, subs):
        if subs:
            self.emit(f"call {self.r.choice(subs)}")

    def generate(self):
        subs = [self.label() for _ in range(self.r.randint(0, 2))]
        body_len = self.length
        while body_len > 0:
            k = self.r.random()
            if k < 0.65:
                self.simple(); body_len -= 1
            elif k < 0.80:
                self.forward_branch(); body_len -= 3
            elif k < 0.92:
                self.loop(); body_len -= 3
            else:
                self.call(subs); body_len -= 1
        self.emit("halt 0")
        for s in subs:
            self.lines.append(f"{s}:")
            self.block(self.r.randint(1, 4))
            self.emit("ret")
        return "\n".join(["; generated by test/cosim/gen.py"] + self.lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--len", type=int, default=60)
    ap.add_argument("--pins", action="store_true")
    ap.add_argument("--time", action="store_true")
    ap.add_argument("--no-mem", action="store_true")
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    g = Gen(a.seed, a.len, pins=a.pins, time_ops=a.time, mem=not a.no_mem)
    with open(a.out, "w") as f:
        f.write(g.generate())


if __name__ == "__main__":
    main()
