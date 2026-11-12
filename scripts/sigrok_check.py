#!/usr/bin/env python
"""Independent cross-check: sigrok protocol decoders judge the pad traces of TEMPO firmware.

Every check runs a firmware example on the instruction-set simulator (tools/tempo/iss.py, unmodified) with the stimulus
an existing ISS test uses (the rigs and peer models are imported from test/tempo_tb, not copied), records every pad
transition with its cycle number, writes a VCD (timescale 20 ns, the 50 MHz clock), runs `sigrok-cli` with a protocol
decoder written by someone else (libsigrokdecode) and compares the decoded payload with what the scenario sent or
expected.  A decoder error or warning annotation fails the check.  Exit status 0 only if every check passes.

The decoder options (baud rate, bit order, CPOL/CPHA, ...) come from the header of the firmware example.

Run: python scripts/sigrok_check.py [--only NAME ...] [--list] [--keep DIR]
Needs `sigrok-cli` (brew install sigrok-cli).  Not part of CI: the traces come from the ISS and the decoders are a local
install.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterable, Sequence

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "test", ROOT / "test" / "tempo_tb" / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from tools.tempo import asm as tasm  # noqa: E402
from tools.tempo import iss  # noqa: E402

FW = ROOT / "fw" / "examples"
CLK_NS = 20          # 50 MHz clock
CLK_HZ = 50_000_000
DATE = "2026-11-12"


# ---------------------------------------------------------------------------
# Recording: every pad transition of every machine the rigs create
# ---------------------------------------------------------------------------

class RecMachine(iss.Machine):
    """iss.Machine that also keeps (cycle, pad vector) at every change of the pad vector.

    The vector is the one the ISS logs its own pin_log from (iss.Machine._log_output_changes): the resolved pad level of
    uio[7:0] (the chip's drive or the external one), uo_out and ui_in as the rig sets them, one entry per clock cycle
    counted from the first step_cycle of this machine."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.rec: list[tuple[int, int]] = []
        self.rc = 0
        self._rec_last: int | None = None

    def _log_output_changes(self, pad_q: int) -> None:
        if pad_q != self._rec_last:
            self.rec.append((self.rc, pad_q))
            self._rec_last = pad_q
        self.rc += 1
        super()._log_output_changes(pad_q)


@contextlib.contextmanager
def recording():
    """Make iss.Machine() build RecMachines for the duration; yields the list of machines created."""
    made: list[RecMachine] = []

    class _M(RecMachine):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    saved = iss.Machine
    iss.Machine = _M
    try:
        yield made
    finally:
        iss.Machine = saved


class Trace:
    """A recorded pad trace plus its VCD."""

    def __init__(self, m: RecMachine, pins: dict[str, int], invert: Iterable[str] = ()):
        self.rec, self.end, self.pins = list(m.rec), m.rc, dict(pins)
        self.invert = set(invert)

    def pad_end(self, cycles: int) -> "Trace":
        """Extend the capture by `cycles` of unchanged lines: decoders that close an item on a timeout need it."""
        self.end += cycles
        return self

    def window(self, c0: int, c1: int) -> "Trace":
        """The part of the trace from cycle c0 to c1, with the line levels at c0 as its first entry."""
        t = Trace.__new__(Trace)
        before = [(c, v) for c, v in self.rec if c <= c0]
        t.rec = ([(0, before[-1][1])] if before else []) + [(c - c0, v) for c, v in self.rec if c0 < c <= c1]
        t.end, t.pins, t.invert = c1 - c0, dict(self.pins), set(self.invert)
        return t

    def edges(self, name: str) -> list[tuple[int, int]]:
        p, out, last = self.pins[name], [], None
        for c, vec in self.rec:
            b = (vec >> p) & 1
            if b != last:
                out.append((c, b))
                last = b
        return out

    def write_vcd(self, path: Path) -> None:
        ids = {n: chr(33 + i) for i, n in enumerate(self.pins)}
        lines = [f"$timescale {CLK_NS} ns $end", "$scope module tempo $end"]
        lines += [f"$var wire 1 {ids[n]} {n} $end" for n in self.pins]
        lines += ["$upscope $end", "$enddefinitions $end"]
        last: dict[str, int] = {}
        for c, vec in self.rec:
            ch = []
            for n, p in self.pins.items():
                b = (vec >> p) & 1
                if n in self.invert:
                    b ^= 1
                if last.get(n) != b:
                    last[n] = b
                    ch.append(f"{b}{ids[n]}")
            if ch:
                lines.append(f"#{c}")
                lines += ch
        lines.append(f"#{self.end}")
        path.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# sigrok-cli
# ---------------------------------------------------------------------------

_LINE = re.compile(r"^(\d+)-(\d+) (\S+): (.*)$")


@dataclasses.dataclass
class Ann:
    start: int
    end: int
    inst: str
    text: str

    def __str__(self):
        return f"{self.start}-{self.end} {self.inst}: {self.text}"


def have_sigrok() -> bool:
    return shutil.which("sigrok-cli") is not None


def sigrok_versions() -> str:
    out = subprocess.run(["sigrok-cli", "--version"], capture_output=True, text=True).stdout
    keep = [ln.strip(" -") for ln in out.splitlines() if re.match(r"^(sigrok-cli|- lib(sigrok|sigrokdecode) )", ln.strip())]
    return "; ".join(keep)


class SigrokError(RuntimeError):
    pass


def sigrok(vcd: Path, pds: Sequence[str], ann: Sequence[str]) -> list[Ann]:
    """Run sigrok-cli on a VCD with the decoder stack `pds` (each 'id:chan=name:opt=val') and the annotation
    selections `ann` (each 'id=class1:class2'); return the annotations in output order."""
    cmd = ["sigrok-cli", "-i", str(vcd), "-I", "vcd", "--protocol-decoder-samplenum"]
    for p in pds:
        cmd += ["-P", p]
    for a in ann:
        cmd += ["-A", a]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise SigrokError(f"{' '.join(cmd)}: exit {r.returncode}: {r.stderr.strip()[:400]}")
    out = []
    for ln in r.stdout.splitlines():
        m = _LINE.match(ln)
        if m:
            out.append(Ann(int(m[1]), int(m[2]), m[3], m[4]))
        elif ln.strip():
            raise SigrokError(f"unparsed sigrok-cli line: {ln!r}")
    if r.stderr.strip():
        raise SigrokError(f"sigrok-cli stderr: {r.stderr.strip()[:400]}")
    return out


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class Result:
    name: str            # row name
    example: str
    decoder: str
    frames: str          # what was decoded, short
    compared: str        # what was compared
    problems: list[str]  # empty: pass

    @property
    def ok(self) -> bool:
        return not self.problems

    def line(self) -> str:
        v = "PASS" if self.ok else "FAIL " + "; ".join(self.problems[:3])
        return f"{self.name:<26} {self.decoder:<24} {self.frames}  [{v}]"


class Workdir:
    """Where the VCDs go: a temporary directory, or --keep DIR."""
    keep: Path | None = None
    _tmp: tempfile.TemporaryDirectory | None = None

    @classmethod
    def path(cls, name: str) -> Path:
        if cls.keep is not None:
            cls.keep.mkdir(parents=True, exist_ok=True)
            return cls.keep / f"{name}.vcd"
        if cls._tmp is None:
            cls._tmp = tempfile.TemporaryDirectory(prefix="sigrok_check_")
        return Path(cls._tmp.name) / f"{name}.vcd"


def decode(name: str, tr: Trace, pds: Sequence[str], data: Sequence[str], bad: Sequence[str]):
    """Write the VCD, return (data annotations, problem annotations)."""
    vcd = Workdir.path(name)
    tr.write_vcd(vcd)
    return sigrok(vcd, pds, data), (sigrok(vcd, pds, bad) if bad else [])


# ---------------------------------------------------------------------------
# Firmware helpers
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def fw_words(name: str) -> tuple[int, ...]:
    return tuple(tasm.assemble_file(str(FW / name)))


def mutant_words(name: str, old: str, new: str, count: int = 1) -> tuple[int, ...]:
    """The example with `old` replaced by `new` in its source (exactly `count` occurrences), assembled."""
    text = (FW / name).read_text()
    if text.count(old) != count:
        raise ValueError(f"{name}: {text.count(old)} occurrences of {old!r}, expected {count}")
    return tuple(tasm.assemble(text.replace(old, new), include_base=ROOT, source_name=f"<mutant {name}>"))


def hexlist(xs: Iterable[int]) -> str:
    return " ".join(f"{x:02X}" for x in xs)


def drive_run(m, cycles, stim=(), pushes=()):
    """Plain loop: `stim` = [(cycle, pin, level)], `pushes` = [(cycle, word)] (a push waits for FIFO room);
    returns the popped C2H words as (cycle, word)."""
    stim, pushes = sorted(stim, key=lambda e: e[0]), sorted(pushes, key=lambda e: e[0])
    si = pi = 0
    got = []
    for c in range(cycles):
        while si < len(stim) and stim[si][0] <= c:
            m.set_input(stim[si][1], stim[si][2])
            si += 1
        while pi < len(pushes) and pushes[pi][0] <= c:
            if not m.push(pushes[pi][1]):
                break
            pi += 1
        m.step_cycle()
        while (w := m.pop()) is not None:
            got.append((c, w))
    return got


def level_stream(levels: Iterable[int], bit: float, t0: int, pin: int):
    """[(cycle, pin, level)]: `levels` one per `bit` cycles, boundaries at round(t0 + k * bit)."""
    return [(t0 + round(k * bit), pin, v) for k, v in enumerate(levels)]


# ---------------------------------------------------------------------------
# UART
# ---------------------------------------------------------------------------

def uart_levels(data: Iterable[int], parity=None, stop=1, gap_bits=1):
    """Bit levels of 8-bit UART frames, LSB first."""
    lv = []
    for b in data:
        lv += [0] + [(b >> i) & 1 for i in range(8)]
        if parity:
            p = bin(b).count("1") & 1
            lv.append(p ^ 1 if parity == "odd" else p)
        lv += [1] * (stop + gap_bits)
    return lv


def _uart_judge(name, tr, example, baud, tx_exp, rx_exp, parity="none", stop=1.0):
    problems, shown = [], []
    for direction, exp in (("tx", tx_exp), ("rx", rx_exp)):
        if exp is None:
            continue
        pd = f"uart:{direction}={direction}:baudrate={baud}:parity={parity}:stop_bits={stop}"
        got_a, bad = decode(f"{name}_{direction}", tr, [pd], [f"uart={direction}-data"],
                            [f"uart={direction}-warnings:{direction}-parity-err:{direction}-break"])
        got = [int(a.text, 16) for a in got_a]
        shown.append(f"{direction.upper()} {hexlist(got)}")
        if got != list(exp):
            problems.append(f"{direction.upper()} decoded {hexlist(got)}, expected {hexlist(exp)}")
        problems += [f"{direction.upper()} decoder annotation {a}" for a in bad]
    return Result(name, example, "uart", ", ".join(shown), "payload bytes, parity, stop bit, no warning", problems)


def _run_tx_fw(words, data, cycles=26000):
    with recording() as made:
        m = iss.Machine()
        m.load_words(list(words))
        m.threads[0].run = True
        drive_run(m, cycles, pushes=[(0, d) for d in data] + [(0, 0x100)])
    return Trace(made[0], {"tx": 10})


def check_uart_tx_ser(words=None):
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E]
    tr = _run_tx_fw(words or fw_words("uart_tx_ser.s"), data)
    return _uart_judge("uart_tx_ser", tr, "uart_tx_ser.s", 115200, data, None)


def check_uart_tx_bitbang(words=None):
    data = [0x55, 0xA3, 0x00, 0xFF, 0x7E]
    tr = _run_tx_fw(words or fw_words("uart_tx_bitbang.s"), data)
    return _uart_judge("uart_tx_bitbang", tr, "uart_tx_bitbang.s", 115200, data, None)


def check_uart_echo():
    data = [0x48, 0x65, 0x6C, 0xFF, 0x00, 0x7E]
    with recording() as made:
        m = iss.Machine()
        m.load_words(list(fw_words("uart_echo.s")))
        m.threads[0].run = True
        m.threads[1].pc = 0x200
        m.threads[1].run = True
        m.set_input(19, 1)
        drive_run(m, 40000, stim=level_stream(uart_levels(data), CLK_HZ / 115200, 600, 19))
    tr = Trace(made[0], {"tx": 10, "rx": 19})
    return _uart_judge("uart_echo", tr, "uart_echo.s", 115200, data, data)


def check_uart_baud(baud=115200, fmt="8N1", words=None):
    import test_uart_baud_iss as T
    raw = T.period_word(baud)
    with recording() as made:
        T.duplex(words or T.fw_words(), raw, fmt)
    _, par, _stop = T.FMTS[fmt]
    tr = Trace(made[0], {"tx": 10, "rx": 19})
    # sigrok has no 2-stop-bit setting: the second stop bit is idle line to the decoder
    return _uart_judge(f"uart_baud_{baud}_{fmt}", tr, "uart_baud.s", baud, T.DATA_TX, T.DATA_RX,
                       parity=par or "none")


UART_BAUDS = [(9600, "8N1"), (115200, "8N1"), (460800, "8N2"), (1_000_000, "8N1"), (115200, "8E1"), (230400, "8O1"),
              (115200, "8E2"), (57600, "8O2")]


# ---------------------------------------------------------------------------
# I2C
# ---------------------------------------------------------------------------

I2C_DATA = "i2c=start:repeat-start:stop:ack:nack:address-read:address-write:data-read:data-write"


def i2c_tokens(anns: list[Ann]) -> list[str]:
    """Decoder annotations as S, Sr, P, A<addr>w|r, W<byte>, R<byte>, ACK, NACK."""
    out = []
    for a in anns:
        t = a.text
        if t in ("Write", "Read"):
            continue
        if t == "Start":
            out.append("S")
        elif t == "Start repeat":
            out.append("Sr")
        elif t == "Stop":
            out.append("P")
        elif t in ("ACK", "NACK"):
            out.append(t)
        elif m := re.fullmatch(r"Address (write|read): ([0-9A-F]{2})", t):
            out.append(f"A{m[2]}{m[1][0]}")
        elif m := re.fullmatch(r"Data (write|read): ([0-9A-F]{2})", t):
            out.append(("W" if m[1] == "write" else "R") + m[2])
        else:
            out.append("?" + t)
    return out


def i2c_expected(transfers) -> list[str]:
    """Tokens of transfers [(ops, results)] as I2cMasterModel.transfer() ran them: ops [("w"|"r", addr7, bytes|n)],
    results as it returned them; consecutive ops of one transfer are joined by a repeated START."""
    out = []
    for ops, res in transfers:
        for k, ((kind, addr, arg), r) in enumerate(zip(ops, res)):
            out.append("S" if k == 0 else "Sr")
            out.append(f"A{addr:02X}{kind}")
            out.append("ACK" if r["addr_ack"] else "NACK")
            if not r["addr_ack"]:
                break
            if kind == "w":
                for b, ak in zip(arg, r["acks"]):
                    out += [f"W{b:02X}", "ACK" if ak else "NACK"]
            else:
                for i, b in enumerate(r["data"]):
                    out += [f"R{b:02X}", "ACK" if i != len(r["data"]) - 1 else "NACK"]
        out.append("P")
    return out


def _i2c_judge(name, example, tr, expected, note=""):
    anns, bad = decode(name, tr, ["i2c:scl=scl:sda=sda"], [I2C_DATA], ["i2c=warnings"])
    got = i2c_tokens(anns)
    problems = []
    if got != expected:
        i = next((k for k, (g, e) in enumerate(zip(got, expected)) if g != e), min(len(got), len(expected)))
        problems.append(f"token {i}: decoded {got[i:i + 6]}, expected {expected[i:i + 6]} ({len(got)} vs {len(expected)} tokens)")
    problems += [f"decoder warning {a}" for a in bad]
    n_ack = got.count("ACK")
    frames = f"{got.count('S')} S, {got.count('Sr')} Sr, {got.count('P')} P, {sum(t[0] in 'WR' and t[1:].isalnum() for t in got)} bytes, {n_ack} ACK, {got.count('NACK')} NACK{note}"
    return Result(name, example, "i2c", frames, "START/Sr/STOP, address, R/W, data bytes, ACK/NACK, no warning", problems)


def check_i2c_master(rate: int):
    import test_i2c_master_iss as T
    with recording() as made:
        probs = T.M1_rates(T.master_words(), (rate,))
    if probs:
        return Result(f"i2c_master_{('100k', '400k', '1M')[rate]}", "i2c_master.s", "i2c", "", "", ["scenario itself failed: " + probs[0]])
    A = T.A
    # the scenario of M1_rates: write 10 AA BB CC; write pointer 10 held, repeated START, read 3 (the slave holds AA BB CC there)
    exp = (["S", f"A{A:02X}w", "ACK"] + [x for b in (0x10, 0xAA, 0xBB, 0xCC) for x in (f"W{b:02X}", "ACK")] + ["P"]
           + ["S", f"A{A:02X}w", "ACK", "W10", "ACK", "Sr", f"A{A:02X}r", "ACK", "RAA", "ACK", "RBB", "ACK", "RCC", "NACK", "P"])
    return _i2c_judge(f"i2c_master_{('100k', '400k', '1M')[rate]}", "i2c_master.s", Trace(made[0], {"scl": 2, "sda": 3}), exp)


def check_i2c_master_nack():
    """The v1 descriptor sequence of test_i2c_master_iss.py M2 at 100 kHz, ending in a write to an absent address."""
    import test_i2c_master_iss as T
    with recording() as made:
        probs = T.M2_compat(T.master_words())
    if probs:
        return Result("i2c_master_nack", "i2c_master.s", "i2c", "", "", ["scenario itself failed: " + probs[0]])
    A = f"{T.A:02X}"
    exp = (["S", f"A{A}w", "ACK"] + [x for b in (0x10, 0xAA, 0xBB) for x in (f"W{b:02X}", "ACK")] + ["P"]
           + ["S", f"A{A}w", "ACK", "W10", "ACK", "P"]
           + ["S", f"A{A}r", "ACK", "RAA", "ACK", "RBB", "NACK", "P"]
           + ["S", "A51w", "NACK", "P"])
    return _i2c_judge("i2c_master_nack", "i2c_master.s", Trace(made[0], {"scl": 2, "sda": 3}), exp)


def check_i2c_target(khz: int, words=None):
    import i2c_iss_rig as R
    A = R.A
    ops = [[("w", A, [0x10, 0xDE, 0xAD, 0xBE, 0xEF, 0x01, 0x02, 0x03])],     # page write (8 bytes, one page)
           [("w", A, [0x10]), ("r", A, 5)],                                  # random read: pointer write, repeated START, read
           [("r", A, 3)],                                                    # current-address read continues at the pointer
           [("w", A, [0x00])] ,
           [("w", 0x51, [0x00])]]                                            # an address nobody has: NACK

    async def body(mm, rig):
        out = []
        for o in ops:
            out.append((o, await mm.transfer(o)))
        return out

    with recording() as made:
        rig, mm, res = R.custom(words or R.file_words(str(R.TARGET_FW)), body, khz=khz, maxc=1_500_000)
    if res is None:
        return Result(f"i2c_target_{khz}k", "i2c_target.s", "i2c", "", "", ["firmware hung"])
    name = f"i2c_target_{khz}k"
    # the scenario's own expectation, not the model's observation: the target ACKs every byte sent to it and its address, and
    # only the address nobody has (0x51) is NACKed
    exp = i2c_expected(res)
    for o, (ops_, rs) in enumerate(res):
        for (kind, addr, arg), rr in zip(ops_, rs):
            if rr["addr_ack"] != (addr == A) or (kind == "w" and addr == A and not all(rr["acks"])):
                exp = ["scenario expectation violated: " + str((ops_, rs))]
    r = _i2c_judge(name, "i2c_target.s", Trace(made[0], {"scl": R.SCL, "sda": R.SDA}), exp)
    # the controller model's own view of the reads must equal the oracle's (an EEPROM24C02 model written elsewhere)
    from tempo_tb.models.eeprom24 import Eeprom24C02
    ora = Eeprom24C02(A)
    want = ora.run([("w", A, ops[0][0][2])])  # noqa: F841
    want = ora.run([("w", A, [0x10]), ("r", A, 5)])
    if res[1][1][1]["data"] != want[1]["data"]:
        r.problems.append(f"read data {res[1][1][1]['data']} != oracle {want[1]['data']}")
    return r


def check_i2c_c2c(words_master=None, words_target=None):
    """Controller firmware (machine A) against target firmware (machine B) on a shared bus: both traces are the same bus."""
    import i2c_iss_rig as R
    import test_i2c_master_iss as T
    from tempo_tb.models.eeprom24 import Eeprom24C02
    A = R.A
    d = [R.desc(A, 7, rate=1), 0x06, 1, 2, 3, 4, 5, 6, R.desc(A, 1, rate=1, nostop=True), 0x04, R.desc(A, 8, read=True, rate=1)]
    with recording() as made:
        R.c2c_run(words_master or T.master_words(), words_target or T.target_words(), d, 1 + 1 + 8 + 1, tail=600, maxc=800_000)
    ora = Eeprom24C02(A)
    ora.run([("w", A, [0x06, 1, 2, 3, 4, 5, 6])])
    rd = ora.run([("w", A, [0x04]), ("r", A, 8)])[1]["data"]
    a = f"{A:02X}"
    exp = (["S", f"A{a}w", "ACK"] + [x for b in (0x06, 1, 2, 3, 4, 5, 6) for x in (f"W{b:02X}", "ACK")] + ["P"]
           + ["S", f"A{a}w", "ACK", "W04", "ACK", "Sr", f"A{a}r", "ACK"]
           + [x for i, b in enumerate(rd) for x in (f"R{b:02X}", "ACK" if i < 7 else "NACK")] + ["P"])
    return _i2c_judge("i2c_chip_to_chip", "i2c_master.s + i2c_target.s", Trace(made[0], {"scl": 2, "sda": 3}), exp)


# ---------------------------------------------------------------------------
# SPI
# ---------------------------------------------------------------------------

SPI_PINS = {"cs": 0, "mosi": 1, "miso": 2, "sck": 3}       # the header of spi_master.s / spi_slave.s / spi_regdev.s
SPI_MODES8 = [(cp, ch, ms) for cp in (0, 1) for ch in (0, 1) for ms in (True, False)]


def spi_frames(name: str, tr: Trace, cp: int, ch: int, msb: bool):
    """([(mosi bytes, miso bytes) per CS frame], [warnings]) as decoded by sigrok's spi decoder."""
    vcd = Workdir.path(name)
    tr.write_vcd(vcd)
    pd = (f"spi:clk=sck:mosi=mosi:miso=miso:cs=cs:cpol={cp}:cpha={ch}:"
          f"bitorder={'msb-first' if msb else 'lsb-first'}:wordsize=8")
    def one(cls):
        return [[int(x, 16) for x in a.text.split()] for a in sigrok(vcd, [pd], [f"spi={cls}"])]
    mosi, miso = one("mosi-transfer"), one("miso-transfer")
    warn = sigrok(vcd, [pd], ["spi=warnings"])
    return list(zip(mosi, miso)), warn


def _spi_mode_problems(tag, tr, cp, ch, msb, expected):
    got, warn = spi_frames(tag, tr, cp, ch, msb)
    probs = []
    exp = [(list(a), list(b)) for a, b in expected]
    if got != exp:
        i = next((k for k, (g, e) in enumerate(zip(got, exp)) if g != e), min(len(got), len(exp)))
        probs.append(f"{tag}: frame {i}: decoded {got[i:i + 1]}, expected {exp[i:i + 1]} ({len(got)} vs {len(exp)} frames)")
    probs += [f"{tag}: decoder warning {w}" for w in warn]
    return probs, sum(len(a) for a, _ in got)


def _mode_tag(cp, ch, ms):
    return f"m{cp}{ch}{'M' if ms else 'L'}"


def check_spi_slave(words=None):
    import test_spi_target_iss as T
    frames_spec = [(bytes([0x01, 0x02, 0x03]), bytes([0xA5, 0x5A, 0xFF])),
                   (bytes([0x80, 0x7F, 0x00, 0xFF, 0x55]), bytes([0x11, 0x22, 0x33, 0x44, 0x00])),
                   (bytes([0xC3]), bytes([0x3C]))]
    probs, nbytes = [], 0
    for cp, ch, ms in SPI_MODES8:
        with recording() as made:
            errs, rig = T.one_session(words or T.target_words(), cp, ch, ms, 16,
                                      [dict(tx=t, resp=r, cs_setup=24, cs_hold=8, cs_high=40) for t, r in frames_spec])
        if errs:
            return Result("spi_slave", "spi_slave.s", "spi", "", "", ["scenario itself failed: " + str(errs[0])])
        p, n = _spi_mode_problems(_mode_tag(cp, ch, ms), Trace(made[0], SPI_PINS), cp, ch, ms,
                                  [(t, r) for t, r in frames_spec])
        probs += p
        nbytes += n
    return Result("spi_slave", "spi_slave.s", "spi", f"8 mode/order combos x 3 frames, {nbytes} MOSI bytes + as many MISO",
                  "MOSI and MISO bytes per CS frame", probs)


def check_spi_master(words=None):
    import test_spi_target_iss as T
    probs, nbytes = [], 0
    combos = [(cp, ch, True) for cp in (0, 1) for ch in (0, 1)] + [(0, 0, False), (1, 1, False)]
    for cp, ch, ms in combos:
        with recording() as made:
            ok, d = T.run_master_fw(words or T.master_words(), cp, ch, ms, 24, n=5, seed=cp * 2 + ch, ncalls=2)
        if not ok:
            return Result("spi_master", "spi_master.s", "spi", "", "", ["scenario itself failed: " + str(d)[:150]])
        exp = [(d["tx"][i:i + 5], d["resp"][i:i + 5]) for i in range(0, len(d["tx"]), 5)]
        p, n = _spi_mode_problems(_mode_tag(cp, ch, ms), Trace(made[0], SPI_PINS), cp, ch, ms, exp)
        probs += p
        nbytes += n
    return Result("spi_master", "spi_master.s", "spi", f"6 mode/order combos x 2 frames of 5 bytes, {nbytes} MOSI bytes + as many MISO",
                  "MOSI and MISO bytes per CS frame", probs)


def check_spi_regdev(words=None):
    import test_spi_target_iss as T
    from tempo_tb.models.nrf24 import Nrf24Regs
    probs, nbytes = [], 0
    for cp, ch in ((0, 0), (0, 1), (1, 0), (1, 1)):
        with recording() as made:
            errs = T.run_script(words or T.regdev_words(), cp, ch, True, 64 if ch == 0 else 64, T.SCRIPT)
        if errs:
            return Result("spi_regdev", "spi_regdev.s", "spi", "", "", ["scenario itself failed: " + str(errs[0])])
        ora = Nrf24Regs()          # the independent register-file oracle the test judges by
        exp = []
        for f in T.SCRIPT:
            if f == "RXDR":
                ora.mem[0x38] |= 0x40
                continue
            exp.append((f, ora.frame(f)))
        p, n = _spi_mode_problems(f"m{cp}{ch}M", Trace(made[0], SPI_PINS), cp, ch, True, exp)
        probs += p
        nbytes += n
    return Result("spi_regdev", "spi_regdev.s", "spi", f"4 modes x {len(T.SCRIPT) - 1} nRF24L01-style frames, {nbytes} bytes",
                  "command and reply bytes per CS frame (reply from Nrf24Regs)", probs)


# ---------------------------------------------------------------------------
# CAN
# ---------------------------------------------------------------------------

def can_crc15(bits: Iterable[int]) -> int:
    """CAN CRC-15 (x^15+x^14+x^10+x^8+x^7+x^4+x^3+1, ISO 11898-1) over destuffed bits SOF..data.  Written here from the
    standard because sigrok's can decoder does not check the CRC (its is_valid_crc is a TODO returning True)."""
    crc = 0
    for b in bits:
        top = ((crc >> 14) & 1) ^ b
        crc = (crc << 1) & 0x7FFF
        if top:
            crc ^= 0x4599
    return crc


def can_frames(anns: list[Ann]):
    """Group the can decoder's annotations into frames: dict(id, rtr, dlc, data, crc, ack, eof, crc_ok)."""
    frames, cur = [], None
    for a in anns:
        t = a.text
        if t == "Start of frame":
            cur = {"id": None, "rtr": None, "dlc": None, "data": [], "crc": None, "ack": None, "eof": False}
            frames.append(cur)
        elif cur is None:
            continue
        elif m := re.match(r"Identifier: (\d+)", t):
            cur["id"] = int(m[1])
        elif t.startswith("Remote transmission request"):
            cur["rtr"] = t.endswith("remote frame")
        elif m := re.match(r"Data length code: (\d+)", t):
            cur["dlc"] = int(m[1])
        elif m := re.match(r"Data byte \d+: 0x([0-9a-f]+)", t):
            cur["data"].append(int(m[1], 16))
        elif m := re.match(r"CRC-15 sequence: 0x([0-9a-f]+)", t):
            cur["crc"] = int(m[1], 16)
        elif m := re.match(r"ACK slot: (\w+)", t):
            cur["ack"] = m[1]
        elif t == "End of frame":
            cur["eof"] = True
    for f in frames:
        if f["id"] is not None and f["dlc"] is not None and f["crc"] is not None:
            bits = [0] + [(f["id"] >> i) & 1 for i in range(10, -1, -1)] + [1 if f["rtr"] else 0, 0, 0]
            bits += [(f["dlc"] >> i) & 1 for i in range(3, -1, -1)]
            bits += [(b >> i) & 1 for b in f["data"] for i in range(7, -1, -1)]
            f["crc_ok"] = can_crc15(bits) == f["crc"]
        else:
            f["crc_ok"] = False
    return frames


def check_can(offsets=(0.0,), nframes=6, words=None, name="can_node"):
    import test_can_iss as T
    saved = T.FW_PATH
    try:
        if words is not None:
            # test_can_iss assembles FW_PATH itself: hand it the mutant through a patched assemble_file
            real = T.tasm.assemble_file
            T.tasm.assemble_file = lambda *_a, **_k: list(words)
        with recording() as made:
            counters, peers, sent, c2h, late = T._run_offsets(offsets, nframes=nframes)
    finally:
        if words is not None:
            T.tasm.assemble_file = real
        T.FW_PATH = saved
    tr = Trace(made[0], {"can_rx": 19})
    anns, bad = decode(name, tr, ["can:can_rx=can_rx:nominal_bitrate=500000:sample_point=70"],
                       ["can=sof:eof:id:full-id:rtr:dlc:data:crc-sequence:crc-delimiter:ack-slot:ack-delimiter"],
                       ["can=warnings"])
    frames = can_frames(anns)
    got = sorted((f["id"], bytes(f["data"])) for f in frames)
    exp = sorted([(i, bytes(d)) for i, d in sent] + [(i, bytes(d)) for p in peers for _, (i, d, _r) in p.tx_ok])
    problems = []
    if got != exp:
        problems.append(f"decoded frames {[(hex(i), d.hex()) for i, d in got]}, expected {[(hex(i), d.hex()) for i, d in exp]}")
    for f in frames:
        if not f["crc_ok"]:
            problems.append(f"frame {f['id']}: CRC-15 {f['crc']:#06x} does not match the CRC recomputed from the decoded bits")
        if f["ack"] != "ACK":
            problems.append(f"frame {f['id']}: ACK slot {f['ack']}")
        if not f["eof"]:
            problems.append(f"frame {f['id']}: no end of frame")
    problems += [f"decoder warning {a}" for a in bad]
    return Result(name, "can_node.s", "can", f"{len(frames)} frames ({len(sent)} from TEMPO, {len(frames) - len(sent)} from peers), all ACK",
                  "ID, DLC, data, ACK slot, end of frame; CRC-15 recomputed by this script (the decoder does not check it)", problems)


# ---------------------------------------------------------------------------
# LIN
# ---------------------------------------------------------------------------

def lin_frames(anns: list[Ann]):
    """Group lin decoder output: [dict(sync, id, parity_ok, data, checksum)] (one per Break)."""
    frames, cur = [], None
    for a in anns:
        t = a.text
        if t.startswith("Break"):
            cur = {"sync": False, "id": None, "parity_ok": None, "data": [], "checksum": None}
            frames.append(cur)
        elif cur is None:
            continue
        elif t == "Sync":
            cur["sync"] = True
        elif m := re.match(r"ID: ([0-9A-F]{2}) Parity: \d \((ok|bad)\)", t):
            cur["id"], cur["parity_ok"] = int(m[1], 16), m[2] == "ok"
        elif m := re.match(r"Data: 0x([0-9A-F]{2})", t):
            cur["data"].append(int(m[1], 16))
        elif m := re.match(r"Checksum: 0x([0-9A-F]{2})", t):
            cur["checksum"] = int(m[1], 16)
    return frames


def check_lin(baud=19200, words=None, name=None):
    import lin_iss_rig as R
    import test_lin_iss as T
    from tempo_tb.models import lin as L
    name = name or f"lin_node_{baud}"
    bit = L.bit_for_baud(baud)
    pub2 = bytes([0x11, 0x22, 0x33, 0x44])
    pub3d = bytes([0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80])
    sub1 = bytes([0xDE, 0xAD])
    sub3c = bytes([0x00, 0xFF, 0x55, 0xAA, 0x12, 0x34, 0x56, 0x78])
    # (id, data, who sends the response); the table of the image: 1 subscribe 2 enhanced, 2 publish 4 enhanced,
    # 0x3C subscribe 8 classic, 0x3D publish 8 classic.  Calling bufs= writes the published data like the host does.
    plan = [(2, pub2, "node"), (1, sub1, "master"), (0x3C, sub3c, "master"), (0x3D, pub3d, "node")]
    with recording() as made:
        rig = R.Rig(words, bufs={2: pub2, 0x3D: pub3d}, nomt=round(CLK_HZ / baud) if baud != 19200 else None)
        for fid, data, who in plan:
            if who == "node":
                T.pub(rig, fid, len(data), bit)
            else:
                T.sub(rig, fid, data, bit, enhanced=fid < 0x3C)
        # the decoder only closes a frame at the next break (or two UART idles): a header the node ignores flushes the last
        rig.frame(bit, 0x10, tail_bits=3)
    tr = Trace(made[0], {"bus": 19})
    pd = f"uart:rx=bus:baudrate={baud},lin:version=2"
    anns, bad = decode(name, tr, [pd], ["lin=data:control"], ["lin=error:inline_error"])
    got = lin_frames(anns)
    problems = []
    exp = [(fid, list(d)) for fid, d, _ in plan]
    seen = [(f["id"], f["data"]) for f in got if f["data"]]
    if seen != exp:
        problems.append(f"decoded frames {[(hex(i), bytes(d).hex()) for i, d in seen]}, expected {[(hex(i), bytes(d).hex()) for i, d in exp]}")
    for f in got:
        if f["data"] and (not f["sync"] or f["parity_ok"] is not True):
            problems.append(f"frame {f['id']}: sync {f['sync']}, parity ok {f['parity_ok']}")
        if f["data"]:
            enh = f["id"] < 0x3C
            if f["checksum"] != L.frame_checksum(f["id"], f["data"], enh):
                problems.append(f"frame {f['id']:#x}: checksum {f['checksum']:#04x} vs the lin model's")
    problems += [f"decoder annotation {a}" for a in bad]
    return Result(name, "lin_node.s", "uart + lin", f"{len(seen)} frames at {baud} bit/s: " + ", ".join(f"ID {i:02X}" for i, _ in seen),
                  "break, sync, protected ID parity, data bytes, checksum (decoder-validated; classic/enhanced)", problems)


# ---------------------------------------------------------------------------
# DMX512
# ---------------------------------------------------------------------------

DMX_ANN = "dmx512=break:mab:startcode:channel:data"
DMX_BAD = "dmx512=error"


def dmx_packets(anns: list[Ann]):
    """[dict(vals=[start code, slot 1, ...])] per Break of the dmx512 decoder's output."""
    pk = []
    for a in anns:
        if a.text == "Break":
            pk.append({"vals": []})
        elif pk and (m := re.fullmatch(r"(\d+) / 0x[0-9a-f]+", a.text)):
            pk[-1]["vals"].append(int(m[1]))
    return pk


def _dmx_run(words, cfg_kw, packets, buf):
    import test_dmx512_iss as T
    with recording() as made:
        r = T.play(words or T.SHIPPED, cfg=T.Cfg(**cfg_kw), buf=buf, preload=[packets], tokens=1, tail=20,
                   max_cycles=2_400 * (cfg_kw['n'] + 1) * packets + 200_000)
    return made[0], r


def check_dmx512(brk=8800, mab=800, n=48, words=None, name="dmx512_tx"):
    """One packet of `n` data slots, the mark time between slots 1 clock cycle (see check_dmx512_decoder_limit for why not 0).
    One packet per trace and a capture that ends with the packet: the decoder assumes 512 slots in every packet and reads a
    shorter packet's following BREAK as slots, and it does not find the BREAK of a second packet after a short one."""
    buf = [0] + [0x00, 0xFF, 0x55, 0xAA, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0xFE, 0xFD, 0xFB, 0xF7][:n]
    buf += [(37 * i + 11) & 0xFF for i in range(len(buf), n + 1)]
    m, r = _dmx_run(words, dict(n=n, brk=brk, mab=mab, mtbs=1), 1, buf)
    tr = Trace(m, {"dmx": 10})
    anns, bad = decode(name, tr, ["dmx512:dmx=dmx"], [DMX_ANN], [DMX_BAD])
    pk = dmx_packets(anns)
    problems = []
    if len(pk) != 1:
        problems.append(f"{len(pk)} packets decoded, 1 sent")
    for i, p in enumerate(pk):
        if p["vals"] != buf:
            j = next((k for k, (g, e) in enumerate(zip(p["vals"], buf)) if g != e), min(len(p["vals"]), len(buf)))
            problems.append(f"packet {i}: slot {j}: decoded {p['vals'][j:j + 3]}, expected {buf[j:j + 3]} ({len(p['vals'])} vs {len(buf)} values)")
    problems += [f"decoder annotation {a}" for a in bad[:3]]
    return Result(name, "dmx512_tx.s", "dmx512", f"1 packet: start code + {n} slots, BREAK {brk * 20 / 1000:.0f} us, MAB {mab * 20 / 1000:.0f} us",
                  "BREAK, MAB, start code, data slots, no error annotation", problems)


def check_dmx512_decoder_limit(words=None):
    """The DISAGREEMENT, reduced.  With the firmware's default mark time between slots (0: the start bit of slot k+1 comes
    at the very cycle the second stop bit of slot k ends) sigrok's dmx512 decoder mis-frames every slot after the start code
    ('Invalid start bit', 'Invalid stop bit', wrong values).  The same happens on an ideal stream generated here from the
    standard with no TEMPO involved, and one clock cycle (20 ns) of extra mark makes both decode.  The wire is legal
    (ANSI E1.11 / DMX512-A: mark time between slots 0 to 1 s); the decoder reads its 'next sample' on the first sample
    of the following start bit.  This check passes only while that is reproduced on both streams."""
    buf = [0x55, 0xAA, 0x01, 0xFE]
    m, r = _dmx_run(words, dict(n=4, mtbs=0), 1, buf)
    tr = Trace(m, {"dmx": 10})
    anns, bad = decode("dmx512_mtbs0", tr, ["dmx512:dmx=dmx"], [DMX_ANN], [DMX_BAD])
    vals = dmx_packets(anns)[0]["vals"] if dmx_packets(anns) else []
    tempo_misframed = vals[:5] != [0] + buf or bool(bad)

    def ideal(gap):
        t, ed = 100, [(0, 1), (100, 0)]
        t += 8800
        ed.append((t, 1))
        t += 800
        for b in [0] + buf:
            for c in [0] + [(b >> i) & 1 for i in range(8)] + [1, 1]:
                ed.append((t, c))
                t += 200
            t += gap
        ed.append((t + 3000, 1))
        out, last = [], None
        for c, v in ed:
            if v != last:
                out.append((c, v))
                last = v
        vcd = Workdir.path(f"dmx512_ideal_gap{gap}")
        vcd.write_text("\n".join(["$timescale 20 ns $end", "$scope module t $end", "$var wire 1 ! dmx $end", "$upscope $end",
                                  "$enddefinitions $end"] + [x for c, v in out for x in (f"#{c}", f"{v}!")] + [f"#{t + 3100}"]) + "\n")
        a = sigrok(vcd, ["dmx512:dmx=dmx"], [DMX_ANN])
        e = sigrok(vcd, ["dmx512:dmx=dmx"], [DMX_BAD])
        pk = dmx_packets(a)
        return pk[0]["vals"][:5] if pk else [], e

    v0, e0 = ideal(0)
    v1, e1 = ideal(1)
    problems = []
    if not tempo_misframed:
        problems.append("decoder now frames TEMPO's MTBS 0 stream correctly: the limitation is gone, move this to dmx512_tx")
    if v0 == [0] + buf and not e0:
        problems.append("decoder frames the ideal MTBS 0 stream correctly, so the fault is not the decoder's")
    if v1 != [0] + buf or e1:
        problems.append(f"decoder does not frame the ideal stream with 1 cycle of mark between slots: {v1} {e1[:1]}")
    return Result("dmx512_decoder_limit", "dmx512_tx.s (MTBS 0)", "dmx512",
                  f"TEMPO MTBS 0 decoded {vals[:5]} + {len(bad)} errors; ideal stream MTBS 0 decoded {v0} + {len(e0)} errors; ideal MTBS 1 clock decodes right",
                  "KNOWN DECODER LIMITATION reproduced on a TEMPO-independent stream", problems)


# ---------------------------------------------------------------------------
# 1-Wire
# ---------------------------------------------------------------------------

def dallas_crc8(data: bytes) -> int:
    """CRC-8/MAXIM, written here for the ROM and scratchpad CRC bytes (the sigrok 1-Wire decoders do not check CRCs)."""
    crc = 0
    for b in data:
        for _ in range(8):
            mix = (crc ^ b) & 1
            crc >>= 1
            if mix:
                crc ^= 0x8C
            b >>= 1
    return crc


OW_REC = "Recovery time not long enough"


def _ow_decode(name, tr):
    vcd = Workdir.path(name)
    tr.write_vcd(vcd)
    net = sigrok(vcd, ["onewire_link:owr=dq,onewire_network"], ["onewire_network=text"])
    link = sigrok(vcd, ["onewire_link:owr=dq"], ["onewire_link=reset:presence:warnings"])
    return net, link


def _ow_link_problems(link: list[Ann]):
    """Problems among the link annotations.  One warning is expected and counted: 'Recovery time not long enough' on the
    first slot after a reset (see check_onewire_decoder_rec); returns (problems, number of those)."""
    probs, rec = [], 0
    resets = [a for a in link if a.text.startswith("Reset")]
    for a in link:
        if a.text.startswith(OW_REC):
            if not any(0 <= a.start - (r.end + 24000) <= 10 for r in resets):
                probs.append(f"link warning not at the tRSTH boundary: {a}")
            rec += 1
        elif a.text.startswith(("Reset", "Presence: true")):
            continue
        else:
            probs.append(f"link annotation {a}")
    return probs, rec


def _ow_net_events(net: list[Ann]):
    ev = []
    for a in net:
        t = a.text
        if t.startswith("Reset/presence"):
            ev.append(("reset", t.endswith("true")))
        elif m := re.match(r"ROM command: 0x([0-9a-f]{2}) '(.*)'", t):
            ev.append(("cmd", int(m[1], 16)))
        elif m := re.match(r"ROM: 0x([0-9a-f]{16})", t):
            ev.append(("rom", int(m[1], 16)))
        elif m := re.match(r"Data: 0x([0-9a-f]{2})", t):
            ev.append(("data", int(m[1], 16)))
        else:
            ev.append(("?", t))
    return ev


def check_onewire_master(words=None):
    """READ ROM, then MATCH ROM + READ SCRATCHPAD of one DS18B20 model (scenarios of test_onewire_iss.py)."""
    import test_onewire_iss as T
    from tempo_tb.models.onewire import Ds18b20Model
    w = words or tasm.assemble_file(str(T.FW_PATH))
    dev = Ds18b20Model(bytes([1, 0x11, 0x22, 0x33, 0x44, 0x55]), temperature_c=10.0)
    with recording() as made:
        r = T.Rig(w, [dev])
        r.push(0x04)
        st, lo, hi = r.pop_n(3)
        r.push(0x07, lo, hi)
        sp = r.pop_n(1 + 3)
    tr = Trace(made[0], {"dq": T.OW_PIN}).pad_end(10_000)         # the decoder closes the last slot on a timeout
    net, link = _ow_decode("onewire_master", tr)
    ev = _ow_net_events(net)
    rom = (hi << 32) | lo
    spb = b"".join(x.to_bytes(4, "little") for x in sp[1:3]) + sp[3].to_bytes(1, "little")
    exp = [("reset", True), ("cmd", 0x33), ("rom", rom), ("reset", True), ("cmd", 0x55), ("rom", rom), ("data", 0xBE)] + [("data", b) for b in spb]
    problems = []
    if st != 0 or sp[0] != 0:
        problems.append(f"firmware status words {st}, {sp[0]}")
    if ev != exp:
        i = next((k for k, (g, e) in enumerate(zip(ev, exp)) if g != e), min(len(ev), len(exp)))
        problems.append(f"event {i}: decoded {ev[i:i + 3]}, expected {exp[i:i + 3]}")
    if dallas_crc8(rom.to_bytes(8, "little")[:7]) != rom >> 56 or dallas_crc8(spb[:8]) != spb[8]:
        problems.append("ROM or scratchpad CRC-8 does not match (computed here)")
    lp, rec = _ow_link_problems(link)
    problems += lp
    return Result("onewire_master", "onewire_master.s", "onewire_link + _network",
                  f"2 resets+presence, READ ROM {rom:016X}, MATCH ROM, READ SCRATCHPAD {len(spb)} bytes, CRC-8 ok; {rec} recovery warnings at tRSTH",
                  "reset/presence, ROM command, 64-bit ROM, function command and scratchpad bytes (CRC-8 by this script)", problems)


def check_onewire_search(words=None):
    """SEARCH ROM over two devices (Maxim AN187): the decoder rebuilds each pass's ROM from the bit triplets."""
    import test_onewire_iss as T
    from tempo_tb.models.onewire import Ds18b20Model
    w = words or tasm.assemble_file(str(T.FW_PATH))
    devs = [Ds18b20Model(bytes([i + 1, 0x11, 0x22, 0x33, 0x44, 0x55]), temperature_c=10.0 + i) for i in range(2)]
    with recording() as made:
        r = T.Rig(w, devs)
        r.push(0x02)
        out = r.pop_n(2 + 2 * 2)
        for _ in range(20_000):          # the firmware answers before its last queued slot edges have run
            r._tick()
    tr = Trace(made[0], {"dq": T.OW_PIN}).pad_end(10_000)
    net, link = _ow_decode("onewire_search", tr)
    ev = _ow_net_events(net)
    roms = [(out[3 + 2 * i] << 32) | out[2 + 2 * i] for i in range(out[0])]
    exp = [x for rom in roms for x in (("reset", True), ("cmd", 0xF0), ("rom", rom))]
    problems = []
    if out[0] != 2 or out[1] != 0:
        problems.append(f"firmware reports {out[0]} devices, truncated {out[1]}")
    if sorted(roms) != sorted(int.from_bytes(d.rom, "little") for d in devs):
        problems.append("firmware ROM list differs from the devices'")
    if ev != exp:
        i = next((k for k, (g, e) in enumerate(zip(ev, exp)) if g != e), min(len(ev), len(exp)))
        problems.append(f"event {i}: decoded {ev[i:i + 3]}, expected {exp[i:i + 3]}")
    lp, rec = _ow_link_problems(link)
    problems += lp
    return Result("onewire_search", "onewire_master.s", "onewire_link + _network",
                  f"SEARCH ROM, {len(roms)} passes -> " + ", ".join(f"{x:016X}" for x in roms) + f"; {rec} recovery warnings at tRSTH",
                  "reset/presence, command F0, ROM chosen per pass (AN187 triplets) vs the devices", problems)


def check_onewire_decoder_rec():
    """DISAGREEMENT, reduced.  sigrok's onewire_link warns 'Recovery time not long enough' when the first slot after a reset
    starts less than 1 us after the 480 us tRSTH window (it takes tREC from the end of that window).  The DS18B20 datasheet's
    tRSTH is 480 us minimum from the master's release to the next slot, which the firmware meets (480.06 us); tREC is a
    slot-to-slot time and the presence pulse ended at least 180 us earlier.  An ideal stream built here, no TEMPO involved,
    gives the same warning at 480.06 us and none at 481.00 us.  (At exactly 480.00 us the decoder loses the slot.)"""
    def stream(first_slot_cycles):
        us = 50
        rel = 100 + 500 * us
        ed = [(0, 1), (100, 0), (rel, 1), (rel + 30 * us, 0), (rel + 130 * us, 1)]
        slot = rel + first_slot_cycles
        ed += [(slot, 0), (slot + 6 * us, 1)]
        vcd = Workdir.path(f"onewire_ideal_{first_slot_cycles}")
        vcd.write_text("\n".join(["$timescale 20 ns $end", "$scope module t $end", "$var wire 1 ! dq $end", "$upscope $end",
                                  "$enddefinitions $end"] + [x for c, v in ed for x in (f"#{c}", f"{v}!")] + [f"#{slot + 200 * us}"]) + "\n")
        return sigrok(vcd, ["onewire_link:owr=dq"], ["onewire_link=warnings"])
    w480, w481 = stream(24003), stream(24050)
    problems = []
    if not any(a.text.startswith(OW_REC) for a in w480):
        problems.append("decoder no longer warns at 480.06 us: the limitation is gone, drop the allowance in _ow_link_problems")
    if w481:
        problems.append(f"decoder warns on the ideal stream at 481 us: {w481[0]}")
    return Result("onewire_decoder_rec", "onewire_master.s (tRSTH)", "onewire_link",
                  f"ideal stream: first slot 480.06 us after release -> {len(w480)} warning, at 481.00 us -> {len(w481)}",
                  "KNOWN DECODER STRICTNESS reproduced on a TEMPO-independent stream", problems)


# ---------------------------------------------------------------------------
# JTAG and SWD: a probe master against the peer models (no ISS rig exists for them: their tests are RTL-only)
# ---------------------------------------------------------------------------

class ProbeRig:
    """The firmware on one ISS machine, a peer model (JtagChainModel / SwDpModel) on its pins through the PadBus of the
    uart rig (test_uart_baud_iss.UBus plus get_output), and the probe commands of test/system/test_fw_jtag_swd.py: one
    command word [7:0] op, [31:16] arg, optional data words; two C2H words {status, value} back."""

    def __init__(self, words, make_model):
        import test_uart_baud_iss as U

        class PadBus(U.UBus):
            def get_output(self, pin):
                if pin < 8:
                    return (self.m._pin_drive(pin), 1 if self.m._uio_driving(pin) else 0)
                return (self.m._pin_drive(pin), 1)

        self.m = iss.Machine()
        self.m.load_words(list(words))
        self.bus = PadBus(self.m)
        self.model = make_model(self.bus)
        self.m.align_start(0)
        self.m.threads[0].run = True
        self.task = self.model.run()
        self.c2h: list[int] = []

    def tick(self, n=1):
        for _ in range(n):
            self.task.send(None)
            self.bus.tick()
            while (w := self.m.pop()) is not None:
                self.c2h.append(w)

    def cmd(self, op, arg=0, data=(), limit=3_000_000):
        for w in [op | ((arg & 0xFFFF) << 16)] + list(data):
            while not self.m.push(w):
                self.tick()
        n = len(self.c2h)
        for _ in range(limit):
            self.tick()
            if len(self.c2h) >= n + 2:
                return tuple(self.c2h[n:n + 2])
        raise TimeoutError(f"no reply to op {op:#x}")

    def words(self, addr, n):
        return [self.m.read_word(addr + 4 * i) for i in range(n)]


JTAG_IDA, JTAG_IDB = 0x1BA00477, 0x2A55A0C7      # the two IDCODEs of test_fw_jtag_swd.py's chain (nearest TDI, nearest TDO)
J_TDI, J_TDO = 0x0C04, 0x0C94
JTAG_SETTLED = ("RUN-TEST/IDLE", "UPDATE-DR", "UPDATE-IR")
JTAG_PD = "jtag:tck=tck:tms=tms:tdi=tdi:tdo=tdo"
JTAG_STATES = ("test-logic-reset:run-test/idle:select-dr-scan:capture-dr:shift-dr:exit1-dr:pause-dr:exit2-dr:update-dr:"
               "select-ir-scan:capture-ir:shift-ir:exit1-ir:pause-ir:exit2-ir:update-ir")


def _jtag_chain(bus):
    from tempo_tb.models.jtag import JtagChainModel, JtagTap
    return JtagChainModel(bus, tck=10, tms=0, tdi=11, tdo=1, taps=[
        JtagTap(irlen=4, idcode=JTAG_IDA, idcode_instr=0b1110, state="TLR"),
        JtagTap(irlen=5, idcode=JTAG_IDB, idcode_instr=0b00001, state="TLR")])


def jtag_scans(anns: list[Ann]):
    """[(kind IR|DR, {TDI: (value, nbits), TDO: (value, nbits)})] from the jtag decoder's bitstring annotations."""
    out, pend = [], {}
    for a in anns:
        m = re.match(r"(IR|DR) (TDI|TDO): ([01]+) \(0x([0-9a-f]+)\), (\d+) bits", a.text)
        if not m:
            continue
        key = (a.start, m[1])
        pend.setdefault(key, {})[m[2]] = (int(m[3], 2), int(m[5]))
        if len(pend[key]) == 2:
            out.append((m[1], pend.pop(key)))
    return out


def check_jtag(P=10, words=None):
    """SETUP, RESET, three host scans, then DISCOVER.  (Host scans after a DISCOVER can leave the TAP in the wrong state:
    see check_jtag_stale_tms.)"""
    w = words or fw_words("jtag_probe.s")
    with recording() as made:
        r = ProbeRig(w, _jtag_chain)
        r.tick(100)
        st = [r.cmd(1, P), r.cmd(2)]                                 # SETUP, RESET
        for i in range(3):
            r.m.write_word(J_TDI + 4 * i, 0xFFFFFFFF)
        st.append(r.cmd(5, 64))                                      # SCAN_DR 64 ones: the IDCODEs come out
        dr64 = r.words(J_TDO, 2)
        r.m.write_word(J_TDI, 0)
        st.append(r.cmd(4, 9))                                       # SCAN_IR 9 zeros: BYPASS on both
        ir9 = r.words(J_TDO, 1)[0]
        r.m.write_word(J_TDI, 0xFFFFFFFF)
        st.append(r.cmd(5, 2))                                       # SCAN_DR 2 ones: two bypass bits
        dr2 = r.words(J_TDO, 1)[0]
        disc = r.cmd(3)                                              # DISCOVER
        r.tick(200)
    tr = Trace(made[0], {"tck": 10, "tdi": 11, "tdo": 1, "tms": 0})
    anns, _ = decode(f"jtag_p{P}", tr, [JTAG_PD], ["jtag=bitstring-tdi:bitstring-tdo"], [])
    states, _ = decode(f"jtag_p{P}_st", tr, [JTAG_PD], [f"jtag={JTAG_STATES}"], [])
    scans = jtag_scans(anns)
    problems = []
    if any(x[0] != 0 for x in st) or disc != (0, 2 | 9 << 8 | 2 << 16):
        problems.append(f"firmware replies {st}, DISCOVER {disc}")
    name = f"jtag_probe_P{P}"
    if len(scans) != 6:
        return Result(name, "jtag_probe.s", "jtag", f"{len(scans)} scans decoded", "", problems + [f"{len(scans)} scans decoded, 6 expected"])
    h_dr64, h_ir9, h_dr2, walk, flush, byp = scans
    idc = (JTAG_IDA << 32) | JTAG_IDB                   # nearest TDO first: B's 32 bits, then A's
    if h_dr64[0] != "DR" or h_dr64[1]["TDI"] != (2**64 - 1, 64) or h_dr64[1]["TDO"] != ((dr64[1] << 32) | dr64[0], 64) or h_dr64[1]["TDO"][0] != idc:
        problems.append(f"SCAN_DR 64: decoded {h_dr64[1]}, firmware TDO buffer {dr64[1]:#x}{dr64[0]:08x}, IDCODEs {idc:#x}")
    if h_ir9[0] != "IR" or h_ir9[1]["TDI"] != (0, 9) or h_ir9[1]["TDO"][1] != 9 or h_ir9[1]["TDO"][0] != ir9 & 0x1FF:
        problems.append(f"SCAN_IR 9: decoded {h_ir9[1]}, firmware TDO buffer {ir9 & 0x1FF:#x}")
    if [h_ir9[1]["TDO"][0] >> i & 1 for i in (0, 1, 5, 6)] != [1, 0, 1, 0]:
        problems.append("captured IR does not start 1,0 in each TAP (IEEE 1149.1 7.2.1)")
    if h_dr2[0] != "DR" or h_dr2[1]["TDI"] != (3, 2) or h_dr2[1]["TDO"] != (0, 2) or dr2 & 3:
        problems.append(f"SCAN_DR 2 after BYPASS: decoded {h_dr2[1]}, firmware TDO buffer {dr2 & 3}")
    if walk[0] != "DR" or walk[1]["TDO"][0] & (2**64 - 1) != idc:
        problems.append(f"DISCOVER IDCODE walk: TDO low 64 bits {walk[1]['TDO'][0] & (2**64 - 1):#x}, chain holds {idc:#x}")
    zeros = next((i for i in range(byp[1]["TDO"][1]) if byp[1]["TDO"][0] >> i & 1), -1)
    if flush[0] != "IR" or byp[0] != "DR" or zeros != 2:
        problems.append(f"DISCOVER BYPASS scan: {zeros} leading zeros, 2 devices in the chain")
    if r.model.errors:
        problems.append(f"model reports {r.model.errors[:2]}")
    states.sort(key=lambda a: a.start)
    # the decoder prints a state when it is left, so the final state of a capture is not printed: the last printed one is
    # RUN-TEST/IDLE or the UPDATE state that precedes it
    if not any(a.text == "TEST-LOGIC-RESET" for a in states) or not states or states[-1].text not in JTAG_SETTLED:
        problems.append(f"decoded TAP states: no Test-Logic-Reset, or end in {states[-1].text if states else None}")
    return Result(name, "jtag_probe.s", "jtag",
                  f"TCK period {P} clocks: SCAN_DR 64 = IDCODEs {idc:#x}, SCAN_IR 9, SCAN_DR 2, DISCOVER (3 scans)",
                  "TAP state path, TDI and TDO bit strings of every scan vs the chain and the firmware buffers", problems)


def check_jtag_stale_tms(P=10, words=None, n=64):
    """FIRMWARE DEFECT found by this cross-check, reduced.  SETUP, DISCOVER, RESET, SCAN_DR n=64 (any n with 63 <= n <= 65 or
    127 <= n <= 129; also n = 31, 32): the scan returns status 0 with correct data, but the TAP is left in CAPTURE-IR instead
    of RUN-TEST/IDLE (decoder's last state; the project's JtagChainModel agrees), so the next scan starts in the wrong state
    (a following SCAN_IR 9 shifts 48 bits).  Cause: scan_common zeroes TMS words 0..W-1 (W = (n+65)/32) but SER1 runs 16
    bits ahead and the last 16 TCK edges use word W, which still holds the tail bits of an earlier, longer scan (DISCOVER's
    BYPASS scan sets word 4 bits 13-14).  Also reproduced without DISCOVER: RESET, SCAN_DR 158, SCAN_DR 127.  The check
    fails while the defect exists."""
    w = words or fw_words("jtag_probe.s")
    with recording() as made:
        r = ProbeRig(w, _jtag_chain)
        r.tick(100)
        r.cmd(1, P)
        r.cmd(3)
        r.cmd(2)
        for i in range(15):
            r.m.write_word(J_TDI + 4 * i, 0xFFFFFFFF)
        st = r.cmd(5, n)
        r.tick(2000)
    tr = Trace(made[0], {"tck": 10, "tdi": 11, "tdo": 1, "tms": 0})
    states, _ = decode(f"jtag_stale_{n}", tr, [JTAG_PD], [f"jtag={JTAG_STATES}"], [])
    states.sort(key=lambda a: a.start)
    last = states[-1].text if states else None
    problems = []
    if st != (0, 0):
        problems.append(f"firmware reply {st}")
    if last not in JTAG_SETTLED:
        problems.append(f"after SCAN_DR {n} the last decoded TAP state is {last}, not RUN-TEST/IDLE or UPDATE-DR (project model: {r.model.states})")
    return Result("jtag_stale_tms", "jtag_probe.s", "jtag", f"DISCOVER, RESET, SCAN_DR {n}: last TAP state {last}",
                  "TAP state after a host scan", problems)


SWD_DPIDR = 0x2BA01477


def check_swd(words=None):
    from tempo_tb.models.swd import SwDpModel
    w = words or fw_words("swd_probe.s")
    with recording() as made:
        r = ProbeRig(w, lambda bus: SwDpModel(bus, swclk=10, swdio=0, dpidr=SWD_DPIDR))
        dp = r.model
        r.tick(100)
        rep = {"setup": r.cmd(1, 24), "connect": r.cmd(2), "wr_ctrl": r.cmd(4, 4, [(1 << 28) | (1 << 30)]),
               "rd_ctrl": r.cmd(3, 4), "abort": r.cmd(8, 0, [0x1E]), "sel0": r.cmd(7, 0, [0]),
               "wr_tar": r.cmd(6, 4, [0xDEADBEEF]), "rd_tar": r.cmd(5, 4), "selF": r.cmd(7, 0, [0xF0]),
               "rd_idr": r.cmd(5, 0xC)}
        dp.wait_count = 3
        rep["rd_wait3"] = r.cmd(3, 0)
        dp.fault_once = True
        rep["rd_fault"] = r.cmd(3, 4)
        dp.bad_parity_count = 1
        rep["rd_badpar1"] = r.cmd(3, 0)
        r.tick(300)
    tr = Trace(made[0], {"swclk": 10, "swdio": 0})
    pd = "swd:swclk=swclk:swdio=swdio"
    anns, _ = decode("swd_probe", tr, [pd], ["swd=reset:enable:read:write:ack:data"], [])
    par, _ = decode("swd_probe_par", tr, [pd], ["swd=parity"], [])
    D = f"{SWD_DPIDR:#010x}"
    # the stale value of the first read of a posted AP read pipeline is the model's (the decoder does not judge it)
    exp = (["LINERESET", "JTAG->SWD", "LINERESET", "IDCODE", "OK", D,
            "W CTRL/STAT", "OK", "0x50000000", "R CTRL/STAT", "OK", "0xf0000000", "W ABORT", "OK", "0x0000001e",
            "W SELECT", "OK", "0x00000000", "W AP4", "OK", "0xdeadbeef", "R AP4", "OK", "0x00000000", "RDBUFF", "OK", "0xdeadbeef",
            "W SELECT", "OK", "0x000000f0", "R APc", "OK", "0xdeadbeef", "RDBUFF", "OK", "0x24770011"]
           + ["IDCODE", "WAIT"] * 3 + ["IDCODE", "OK", D]
           + ["R CTRL/STAT", "FAULT", "W ABORT", "OK", "0x0000001e"]
           + ["IDCODE", "OK", D, "RESEND", "OK", D])
    got = [a.text for a in anns]
    problems = []
    if got != exp:
        i = next((k for k, (g, e) in enumerate(zip(got, exp)) if g != e), min(len(got), len(exp)))
        problems.append(f"annotation {i}: decoded {got[i:i + 5]}, expected {exp[i:i + 5]} ({len(got)} vs {len(exp)})")
    if len(par) != 1:
        problems.append(f"{len(par)} data-parity annotations, 1 corrupted reply injected")
    sts = {k: v[0] for k, v in rep.items() if v[0] != 0}
    if sts != {"rd_fault": 2}:
        problems.append(f"firmware statuses {sts}, expected only rd_fault: 2 (FAULT)")
    if dp.errors:
        problems.append(f"model reports {dp.errors[:2]}")
    return Result("swd_probe", "swd_probe.s", "swd",
                  f"{sum(1 for t in got if t in ('OK', 'WAIT', 'FAULT'))} transactions (3 WAIT, 1 FAULT) + 1 corrupted reply -> {len(par)} parity annotation",
                  "line reset, JTAG->SWD switch, request, ACK, 32-bit data, data parity; WAIT, FAULT and RESEND flows", problems)


# ---------------------------------------------------------------------------
# PS/2
# ---------------------------------------------------------------------------

def _ps2_bytes(tr: Trace, tag: str, window=False):
    """Bytes (and parity verdicts) that sigrok's ps2 decoder reports.  See check_ps2_decoder_limit for why a frame is given
    to the decoder together with the next frame's first CLK fall."""
    vcd = Workdir.path(tag)
    tr.write_vcd(vcd)
    pd = "ps2:clk=clk:data=data"
    anns = sigrok(vcd, [pd], ["ps2=word:parity-ok:parity-err"])
    return [(int(a.text[6:8], 16) if a.text.startswith("Data:") else a.text) for a in anns]


def _ps2_split(tr: Trace):
    """Cycle windows [first CLK fall of frame k - 10 us, first CLK fall of frame k+1 + 10 us] (frames: 11 falls, gaps > 100 us)."""
    falls = [c for c, v in tr.edges("clk") if v == 0]
    firsts = [falls[0]] + [b for a, b in zip(falls, falls[1:]) if b - a > 5000]
    return [(max(0, a - 500), b + 500) for a, b in zip(firsts, firsts[1:])]


def check_ps2(words=None):
    import test_ps2_iss as T
    w = words or tasm.assemble_file(str(T.FW_PATH))
    events = [0x1C, 0x1C | 1 << 8, 0x1C | 1 << 9, 0x5A | 1 << 10, 0x7E | 1 << 9 | 1 << 8]
    sent = [0xAA, 0x1C, 0xF0, 0x1C, 0xE0, 0x1C, 0x5A, 0xE0, 0xF0, 0x7E]
    with recording() as made:
        m, bus, ps2 = T._boot(w)
        got: list[int] = []

        async def sc():
            got.append(await ps2.recv())
            for ev in events:
                m.push(ev)
                for _ in range({0x0: 1, 0x100: 2, 0x200: 2}.get(ev & 0x300 if not ev & 0x400 else 0, 3 if ev & 0x300 == 0x300 else 1)):
                    got.append(await ps2.recv())
        T._run(m, bus, sc())
    tr = Trace(made[0], {"clk": 0, "data": 1}).pad_end(5000)
    problems = []
    if got != sent or ps2.errors:
        problems.append(f"scenario: model received {[hex(x) for x in got]}, errors {ps2.errors[:1]}")
    wins = _ps2_split(tr)
    seen = []
    for k, (c0, c1) in enumerate(wins):
        r = _ps2_bytes(tr.window(c0, c1), f"ps2_frame{k}")
        seen.append(r)
        if r != [sent[k], "Parity OK"] and r != ["Parity OK", sent[k]] and sorted(map(str, r)) != sorted(map(str, [sent[k], "Parity OK"])):
            problems.append(f"frame {k}: decoded {r}, sent {sent[k]:#04x} with odd parity")
    if len(wins) != len(sent) - 1:
        problems.append(f"{len(wins)} frame windows, expected {len(sent) - 1}")
    return Result("ps2_keyboard", "ps2_keyboard.s", "ps2",
                  f"{len(wins)} device-to-host frames judged of {len(sent)}: " + " ".join(f"{b:02X}" for b in sent[:len(wins)]) + "; the last frame has no following edge",
                  "11-bit frames: start, 8 data bits LSB first, odd parity, stop (each frame in a window ending at the next frame's first CLK fall)", problems)


def check_ps2_decoder_limit(words=None):
    """The third DISAGREEMENT, reduced.  sigrok's ps2 decoder emits a frame only when it has seen a 12th falling CLK edge,
    and it consumes that edge as a dummy bit, so in a stream of consecutive frames the start bit of every frame after the
    first is lost (the next frame decodes as its data bits shifted by one, with a parity error), and the last frame is never
    emitted.  Shown here on an ideal stream written from the IBM PS/2 interface description (no TEMPO involved) and on
    TEMPO's trace; windowing (check_ps2) gives every frame its 12th edge."""
    import test_ps2_iss as T
    data = [0x1C, 0x2D, 0x3E]

    def frame_levels(b):
        bits = [0] + [(b >> i) & 1 for i in range(8)] + [1 - (bin(b).count("1") & 1)] + [1]
        return bits
    us = 50
    ed, t = [(0, 1, 1)], 1000
    for b in data:
        for d in frame_levels(b):
            ed += [(t, 1, 1), (t + 5 * us, d, 1), (t + 20 * us, d, 0), (t + 60 * us, d, 1)]
            t += 80 * us
        t += 40 * us
    # per-cycle (cycle, clk, data) -> VCD
    vcd = Workdir.path("ps2_ideal")
    lines = ["$timescale 20 ns $end", "$scope module t $end", "$var wire 1 ! clk $end", "$var wire 1 \" data $end", "$upscope $end", "$enddefinitions $end", "#0", "1!", "1\""]
    cl, dl = 1, 1
    for c, d, clk in sorted((c, d, k) for c, d, k in ed if c > 0):
        out = []
        if clk != cl:
            cl = clk
            out.append(f"{clk}!")
        if d != dl:
            dl = d
            out.append(f"{d}\"")
        if out:
            lines += [f"#{c}"] + out
    lines.append(f"#{t + 2000}")
    vcd.write_text("\n".join(lines) + "\n")
    a = sigrok(vcd, ["ps2:clk=clk:data=data"], ["ps2=word:parity-ok:parity-err"])
    words_ = [x.text for x in a if x.text.startswith("Data")]
    perr = sum(x.text == "Parity error" for x in a)
    problems = []
    if not words_ or words_[0] != "Data: 1c":
        problems.append(f"first ideal frame decoded {words_[:1]}")
    if words_[1:] == [f"Data: {b:02x}" for b in data[1:]] and not perr:
        problems.append("decoder now frames consecutive ideal frames correctly: the limitation is gone, simplify check_ps2")
    return Result("ps2_decoder_limit", "ps2_keyboard.s", "ps2",
                  f"ideal stream of 3 frames {[hex(b) for b in data]} decoded as {words_} + {perr} parity errors",
                  "KNOWN DECODER LIMITATION reproduced on a TEMPO-independent stream", problems)


# ---------------------------------------------------------------------------
# WS281x
# ---------------------------------------------------------------------------

WS_LEDS = [0x123456, 0xFF0080, 0x000000, 0x00FFFF, 0xA55A3C]          # G<<16 | R<<8 | B


def _ws_expected(leds):
    return ["#%02x%02x%02x" % ((w >> 8) & 255, (w >> 16) & 255, w & 255) for w in leds]


def _ws_run(words, leds=WS_LEDS):
    import test_ws2812_iss as T
    seq = list(leds) + [T.SENT]
    with recording() as made:
        r = T.play(words, preload=seq[:4], feed=seq[4:], feed_period=300, max_cycles=80_000)
    if r.halt is None or r.code != 0:
        raise RuntimeError(f"ws2812 scenario did not finish cleanly (halt {r.halt}, code {r.code})")
    return Trace(made[0], {"din": 10}).pad_end(2000)


def _ws_decode(name, tr):
    vcd = Workdir.path(name)
    tr.write_vcd(vcd)
    rgb = [a.text for a in sigrok(vcd, ["rgb_led_ws281x:din=din"], ["rgb_led_ws281x=rgb"])]
    bits = [a.text for a in sigrok(vcd, ["rgb_led_ws281x:din=din"], ["rgb_led_ws281x=bit"])]
    rst = [a for a in sigrok(vcd, ["rgb_led_ws281x:din=din"], ["rgb_led_ws281x=reset"])]
    return rgb, bits, rst


def check_ws2812_legacy(words=None):
    """The documented second build (T1H 39, PER 63: the legacy WS2812B sheets, duty of a '1' 0.62).  See
    check_ws2812_decoder_duty for why the default build is not judged by payload."""
    import test_ws2812_iss as T
    tr = _ws_run(words or T.LEGACY)
    rgb, bits, rst = _ws_decode("ws2812_legacy", tr)
    exp = _ws_expected(WS_LEDS)
    problems = []
    if rgb != exp:
        problems.append(f"decoded {rgb}, sent {exp}")
    if len(rst) != 1:
        problems.append(f"{len(rst)} reset annotations, 1 latch expected")
    return Result("ws2812_legacy_build", "ws2812.s (T1H 39, PER 63)", "rgb_led_ws281x",
                  f"{len(rgb)} LEDs {' '.join(rgb)}, then RESET", "24-bit GRB words per LED and the latch/reset", problems)


def check_ws2812_decoder_duty(words=None):
    """The fourth DISAGREEMENT, reduced.  sigrok's rgb_led_ws281x calls a bit '1' when high time / bit period is greater than
    0.5.  The shipped build sends '1' as 640 ns high in 1280 ns: duty exactly 0.5, inside every V5/V6 window (T1H 580-1000
    ns, period >= 1250 ns) and the SK6812 one, and the decoder reads every '1' as '0'.  The same happens for an ideal stream
    written here (32 of 64 cycles) and not for 33 of 64.  The firmware follows the datasheet windows (header of ws2812.s);
    the decoder assumes a longer T1H."""
    import test_ws2812_iss as T
    tr = _ws_run(words or T.SHIPPED)
    rgb, bits, rst = _ws_decode("ws2812_default", tr)
    exp = _ws_expected(WS_LEDS)

    def ideal(t1h):
        ed, t = [(0, 0)], 400
        for w in WS_LEDS:
            for i in range(23, -1, -1):
                hi = t1h if (w >> i) & 1 else 18
                ed += [(t, 1), (t + hi, 0)]
                t += 64
        vcd = Workdir.path(f"ws2812_ideal_{t1h}")
        vcd.write_text("\n".join(["$timescale 20 ns $end", "$scope module t $end", "$var wire 1 ! din $end", "$upscope $end", "$enddefinitions $end"]
                                 + [x for c, v in ed for x in (f"#{c}", f"{v}!")] + [f"#{t + 20000}"]) + "\n")
        return [a.text for a in sigrok(vcd, ["rgb_led_ws281x:din=din"], ["rgb_led_ws281x=rgb"])]
    i32, i33 = ideal(32), ideal(33)
    problems = []
    if rgb == exp:
        problems.append("decoder now reads the shipped build correctly: the limitation is gone, judge ws2812 payloads on the default build")
    if i32 == exp:
        problems.append("decoder reads the ideal 32/64 stream correctly, so the fault is not the decoder's")
    if i33 != exp:
        problems.append(f"decoder does not read the ideal 33/64 stream: {i33}")
    return Result("ws2812_decoder_duty", "ws2812.s (default build)", "rgb_led_ws281x",
                  f"default build decoded {rgb[:2]}... (sent {exp[:2]}...); ideal 32/64 -> {i32[:2]}..., ideal 33/64 -> correct",
                  "KNOWN DECODER STRICTNESS (duty > 0.5) reproduced on a TEMPO-independent stream", problems)


# ---------------------------------------------------------------------------
# USB low speed
# ---------------------------------------------------------------------------

USB_PKT = ("usb_packet=packet-out:packet-in:packet-sof:packet-setup:packet-data0:packet-data1:packet-ack:packet-nak:"
           "packet-stall:packet-pre")
USB_BAD_PKT = "usb_packet=sync-err:crc5-err:crc16-err:packet-err:packet-invalid:packet-reserved"
USB_PD = "usb_signalling:dp=dp:dm=dm:signalling=low-speed,usb_packet:signalling=low-speed"


def usb_transactions(anns: list[Ann]):
    """Packet summaries of usb_packet as tuples: ('SETUP'|'IN'|'OUT', addr, ep), ('DATA0'|'DATA1', bytes), ('ACK',), ('NAK',)."""
    out = []
    for a in anns:
        t = a.text
        if m := re.fullmatch(r"(SETUP|IN|OUT) ADDR (\d+) EP (\d+)", t):
            out.append((m[1], int(m[2]), int(m[3])))
        elif m := re.fullmatch(r"(DATA[01]) \[ ?([0-9A-F ]*)\]", t):
            out.append((m[1], bytes(int(x, 16) for x in m[2].split())))
        elif t in ("ACK", "NAK", "STALL"):
            out.append((t,))
        else:
            out.append(("?", t))
    return out


def check_usb_ls(words=None):
    """The enumeration scenario of test_usb_robustness_iss.py (bus reset, GET_DESCRIPTOR, SET_ADDRESS 0x3F, GET_DESCRIPTOR),
    judged by usb_signalling (low speed) stacked with usb_packet."""
    import test_usb_robustness_iss as T
    from tempo_tb.models.usb import UsbLsHostModel
    w = list(words or tasm.assemble_file(str(T.FW_PATH)))
    g = T.BASE

    async def sc(h):
        await h.bus_reset()
        h.once = g["reset"]
        d, _ = await h.control_read(0x00, 0, 0x80, 0x06, 0x0100, 0x0000, 64, g)
        assert d == T.DEVICE_DESC
        await h.bus_reset(gap_bits=g["next_host"])
        h.once = g["reset"]
        assert await h.control_write_no_data(0x00, 0, 0x00, 0x05, 0x003F, 0x0000, g)
        d, _ = await h.control_read(0x3F, 0, 0x80, 0x06, 0x0100, 0x0000, 18, g)
        assert d == T.DEVICE_DESC

    with recording() as made:
        m, h = T._run(w, UsbLsHostModel, {}, sc)
    tr = Trace(made[0], {"dm": 0, "dp": 1}).pad_end(5000)
    anns, bad = decode("usb_ls_device", tr, [USB_PD], [USB_PKT], [USB_BAD_PKT])
    sig_bad = sigrok(Workdir.path("usb_ls_device"), [USB_PD.split(",")[0]], ["usb_signalling=error"])
    sig_cnt = sigrok(Workdir.path("usb_ls_device"), [USB_PD.split(",")[0]], ["usb_signalling=reset"])
    tx = usb_transactions(anns)
    problems = []
    if h.errors:
        problems.append(f"host model errors {h.errors[:1]}")
    setups = [(tx[i], tx[i + 1]) for i in range(len(tx) - 1) if tx[i][0] == "SETUP"]
    want_setup = [((("SETUP", 0, 0)), ("DATA0", bytes([0x80, 6, 0, 1, 0, 0, 0x40, 0]))),
                  ((("SETUP", 0, 0)), ("DATA0", bytes([0x00, 5, 0x3F, 0, 0, 0, 0, 0]))),
                  ((("SETUP", 0x3F, 0)), ("DATA0", bytes([0x80, 6, 0, 1, 0, 0, 0x12, 0])))]
    if setups != want_setup:
        problems.append(f"SETUP transactions {setups}, expected {want_setup}")
    got_desc = b"".join(tx[i + 1][1] for i in range(len(tx) - 1) if tx[i][0] == "IN" and tx[i + 1][0] in ("DATA0", "DATA1"))
    if got_desc != T.DEVICE_DESC * 2:
        problems.append(f"device-to-host data {got_desc.hex()}, expected the 18-byte device descriptor twice")
    if any(t[0] == "?" for t in tx):
        problems.append(f"unclassified packet {[t for t in tx if t[0] == '?'][0]}")
    problems += [f"usb_packet error annotation {a}" for a in bad[:3]]
    problems += [f"usb_signalling error annotation {a}" for a in sig_bad[:3]]
    if len(sig_cnt) != 2:
        problems.append(f"{len(sig_cnt)} bus resets decoded, 2 driven")
    naks = sum(t == ("NAK",) for t in tx)
    return Result("usb_ls_device", "usb_ls_device.s", "usb_signalling + usb_packet",
                  f"{len(tx)} packets: 3 SETUP, descriptor read twice ({len(got_desc)} bytes), SET_ADDRESS 0x3F, {naks} NAK, 2 resets",
                  "SYNC, PID, address, endpoint, CRC5, data bytes, CRC16 (decoder-checked), device-to-host payload, resets", problems)


# ---------------------------------------------------------------------------
# UART <-> I2C bridge: both decoders on one trace
# ---------------------------------------------------------------------------

def check_bridge(words=None):
    """uart_i2c_bridge.s: commands on the UART (pin 19), replies on the UART (pin 10) and the I2C transfers (pins 2, 3),
    all in one trace; sigrok's uart decoder judges both UART lines (115200 8N1, the header) and its i2c decoder the bus."""
    import test_bridge_iss as T
    w = words or T.bridge_words()
    A = T.A
    cmds = [bytes([0x57, A, 4, 0x10, 0xAA, 0xBB, 0xCC]), bytes([0x77, A, 1, 0x10]), bytes([0x52, A, 3]),
            bytes([0x57, 0x51, 0]), bytes([0x57, A | 0x80, 2, 0x20, 0x77]), bytes([0x58, A, 0])]
    with recording() as made:
        r = T.run_cmds(w, cmds)
    exp_reply, _ref = T.expect(cmds)
    problems = []
    if not r.complete or r.got != exp_reply:
        problems.append(f"scenario itself: complete {r.complete}, reply {r.got.hex()} vs {exp_reply.hex()}")
    tr = Trace(made[0], {"scl": 2, "sda": 3, "bridge_tx": 10, "host_tx": 19}).pad_end(2000)
    vcd = Workdir.path("uart_i2c_bridge")
    tr.write_vcd(vcd)
    uart = "uart:baudrate=115200:parity=none:stop_bits=1"
    host = bytes(int(a.text, 16) for a in sigrok(vcd, [uart + ":rx=host_tx"], ["uart=rx-data"]))
    back = bytes(int(a.text, 16) for a in sigrok(vcd, [uart + ":tx=bridge_tx"], ["uart=tx-data"]))
    ubad = sigrok(vcd, [uart + ":rx=host_tx"], ["uart=rx-warnings:rx-parity-err:rx-break"]) + \
        sigrok(vcd, [uart + ":tx=bridge_tx"], ["uart=tx-warnings:tx-parity-err:tx-break"])
    ianns = sigrok(vcd, ["i2c:scl=scl:sda=sda"], [I2C_DATA])
    iwarn = sigrok(vcd, ["i2c:scl=scl:sda=sda"], ["i2c=warnings"])
    if host != b"".join(cmds):
        problems.append(f"UART host-to-bridge decoded {host.hex()}, sent {b''.join(cmds).hex()}")
    if back != exp_reply:
        problems.append(f"UART bridge-to-host decoded {back.hex()}, expected {exp_reply.hex()}")
    a = f"{A:02X}"
    rd = exp_reply[exp_reply.index(0x52) + 1:][:3]            # the R reply: CMD d0 d1 d2 STATUS
    exp_i2c = (["S", f"A{a}w", "ACK"] + [x for b in (0x10, 0xAA, 0xBB, 0xCC) for x in (f"W{b:02X}", "ACK")] + ["P"]
               + ["S", f"A{a}w", "ACK", "W10", "ACK", "Sr", f"A{a}r", "ACK"]
               + [x for i, b in enumerate(rd) for x in (f"R{b:02X}", "ACK" if i < 2 else "NACK")] + ["P"]
               + ["S", "A51w", "NACK", "P"]
               + ["S", f"A{a}w", "ACK", "W20", "ACK", "W77", "ACK", "P"])
    got = i2c_tokens(ianns)
    if got != exp_i2c:
        i = next((k for k, (g, e) in enumerate(zip(got, exp_i2c)) if g != e), min(len(got), len(exp_i2c)))
        problems.append(f"I2C token {i}: decoded {got[i:i + 5]}, expected {exp_i2c[i:i + 5]} ({len(got)} vs {len(exp_i2c)})")
    problems += [f"uart annotation {x}" for x in ubad[:2]] + [f"i2c warning {x}" for x in iwarn[:2]]
    return Result("uart_i2c_bridge", "uart_i2c_bridge.s", "uart (x2) + i2c",
                  f"UART in {len(host)} bytes, out {len(back)} bytes; I2C {got.count('S')} S, {got.count('Sr')} Sr, {got.count('P')} P, {got.count('NACK')} NACK",
                  "command and reply bytes on both UART lines, every I2C transfer, ACK/NACK, no warning, one trace", problems)


# ---------------------------------------------------------------------------
# Registry and main
# ---------------------------------------------------------------------------

CHECKS: dict[str, Callable[[], Result | list[Result]]] = {
    "uart_tx_ser": check_uart_tx_ser,
    "uart_tx_bitbang": check_uart_tx_bitbang,
    "uart_echo": check_uart_echo,
}
for _r in (0, 1, 2):
    CHECKS[f"i2c_master_{('100k', '400k', '1M')[_r]}"] = functools.partial(check_i2c_master, _r)
CHECKS["i2c_master_nack"] = check_i2c_master_nack
CHECKS["i2c_target_400k"] = functools.partial(check_i2c_target, 400)
CHECKS["i2c_target_100k"] = functools.partial(check_i2c_target, 100)
CHECKS["i2c_chip_to_chip"] = check_i2c_c2c
CHECKS["spi_slave"] = check_spi_slave
CHECKS["spi_master"] = check_spi_master
CHECKS["spi_regdev"] = check_spi_regdev
CHECKS["can_node"] = check_can
CHECKS["can_node_two_peers"] = functools.partial(check_can, (0.008, -0.008), 6, name="can_node_two_peers")
for _b in (19200, 10417):
    CHECKS[f"lin_node_{_b}"] = functools.partial(check_lin, _b)
CHECKS["dmx512_tx"] = check_dmx512
CHECKS["dmx512_tx_floors"] = functools.partial(check_dmx512, 4600, 600, 12, name="dmx512_tx_floors")
CHECKS["dmx512_decoder_limit"] = check_dmx512_decoder_limit
CHECKS["onewire_master"] = check_onewire_master
CHECKS["onewire_search"] = check_onewire_search
CHECKS["onewire_decoder_rec"] = check_onewire_decoder_rec
CHECKS["jtag_probe_P10"] = functools.partial(check_jtag, 10)
CHECKS["jtag_probe_P5"] = functools.partial(check_jtag, 5)
CHECKS["jtag_stale_tms"] = check_jtag_stale_tms
CHECKS["swd_probe"] = check_swd
CHECKS["ps2_keyboard"] = check_ps2
CHECKS["ps2_decoder_limit"] = check_ps2_decoder_limit
CHECKS["ws2812_legacy_build"] = check_ws2812_legacy
CHECKS["ws2812_decoder_duty"] = check_ws2812_decoder_duty
CHECKS["usb_ls_device"] = check_usb_ls
CHECKS["uart_i2c_bridge"] = check_bridge
for _b, _f in UART_BAUDS:
    CHECKS[f"uart_baud_{_b}_{_f}"] = functools.partial(check_uart_baud, _b, _f)


def run_all(only: Sequence[str] = ()) -> list[Result]:
    results = []
    for name, fn in CHECKS.items():
        if only and not any(name == o or name.startswith(o) for o in only):
            continue
        t0 = time.time()
        try:
            r = fn()
        except Exception as e:  # a check that cannot run is a failure, shown as such
            r = Result(name, "?", "?", "", "", [f"{type(e).__name__}: {e}"])
        for x in (r if isinstance(r, list) else [r]):
            print(x.line() + f"  ({time.time() - t0:.1f} s)", flush=True)
            results.append(x)
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--only", nargs="*", default=[], help="check names (prefix match)")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--keep", type=Path, help="keep the VCD files in this directory")
    a = ap.parse_args(argv)
    if a.list:
        print("\n".join(CHECKS))
        return 0
    if not have_sigrok():
        print("sigrok-cli not found on PATH (brew install sigrok-cli)", file=sys.stderr)
        return 2
    Workdir.keep = a.keep
    print(sigrok_versions())
    t0 = time.time()
    res = run_all(a.only)
    bad = [r for r in res if not r.ok]
    print(f"{len(res) - len(bad)} of {len(res)} checks pass in {time.time() - t0:.0f} s")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
