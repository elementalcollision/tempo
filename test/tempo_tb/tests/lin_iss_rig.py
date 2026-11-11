"""ISS rig shared by the LIN firmware tests (test_lin_iss.py).  A helper module, not collected (like fake_pins.py).

The firmware (fw/examples/lin_node.s) runs on tools.tempo.iss.Machine -- unmodified, read only through its public
surface (load_words, push/pop, step_cycle, mem, read_word/write_word, threads, _uio_driving/_pin_drive/_ext_drive), the
pattern of test_can_iss.py -- on the bus of tempo_tb.models.lin.LinBusModel: a LIN transceiver's TXD/RXD interface
(uio[0] = TXD, ui_in[3] = RXD) in front of a wired-AND bus whose master is the independent waveform generator of the
peer model.  Time is in cycles of the 50 MHz clock.

  IssBus     PinBus-shaped adapter over one Machine
  Rig        one Machine running the firmware, its bus and LinBusModel, a C2H drain, and frame helpers
  call_sub   run one firmware subroutine in isolation (white box: label addresses from the assembler's symbol table)
"""
from __future__ import annotations

import pathlib
import sys
from functools import lru_cache

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.tempo import asm as tasm
from tools.tempo import iss

from tempo_tb.models import lin as L

FW = REPO_ROOT / "fw" / "examples" / "lin_node.s"
TX_PIN, RX_PIN = 0, 19

# memory map and status codes of the firmware header (duplicated here on purpose: the tests check the header's contract,
# they do not read it from the assembler)
BUF, FTAB = 0xC00, 0xE00
V_NOMT, V_TBRK, V_S, V_P, V_HALF, V_PID, V_FLAGS = 0xF00, 0xF04, 0xF08, 0xF0C, 0xF10, 0xF14, 0xF18
V_ID, V_N, V_ENT, V_EPID = 0xF1C, 0xF20, 0xF24, 0xF28
CNT = 0xF80
ST = dict(RXOK=0, TXOK=1, CHK=2, FRAMING=3, SHORT=4, BITERR=5, SYNC=6, PARITY=7, PIDFRM=8, WAKEUP=9, IGN=10, CMD=11,
          DROP=12)
ST_NAME = {v: k for k, v in ST.items()}
NOMT = 2604                                  # the default nominal bit time (19200 bit/s)
CMD_WAKEUP = 1


def ent(n, publish=False, enhanced=False):
    """A frame table entry: [3:0] length, [4] publish, [5] enhanced checksum."""
    return (n & 15) | (0x10 if publish else 0) | (0x20 if enhanced else 0)


def token(status, fid=0, n=0):
    return (n << 12) | (ST[status] << 8) | fid


def untoken(w):
    return ST_NAME.get((w >> 8) & 15, (w >> 8) & 15), w & 0xFF, (w >> 12) & 15


_SYMS: dict[tuple, dict] = {}


def _assemble(lines) -> tuple[int, ...]:
    a = tasm.Assembler()
    a.assemble_lines(lines)
    words = tuple(a.words)
    _SYMS[words] = dict(a.symbols)
    return words


@lru_cache(maxsize=None)
def file_words(path: str = str(FW)) -> tuple[int, ...]:
    p = pathlib.Path(path).resolve()
    return _assemble(tasm._flatten_text(p.read_text(), str(p), p.parent, tasm.REPO_ROOT, (p,)))


@lru_cache(maxsize=None)
def text_words(text: str) -> tuple[int, ...]:
    return _assemble(tasm._flatten_text(text, "<variant>", REPO_ROOT, REPO_ROOT, ()))


def symbols(words=None) -> dict:
    """Label -> byte address of the shipped firmware, or of the variant that assembled to `words`."""
    w = file_words() if words is None else tuple(words)
    return _SYMS[w]


def patched_text(equs: dict | None = None, edits=()) -> str:
    """The source text behind patched(): `.equ NAME, value` lines replaced (exactly one match each) and/or exact-text
    edits (old, new; exactly one match each)."""
    import re
    text = FW.read_text()
    for k, v in (equs or {}).items():
        text, n = re.subn(rf"^\.equ {k},\s*\S+", f".equ {k}, {v}", text, flags=re.M)
        assert n == 1, f".equ {k}: {n} matches"
    for old, new in edits:
        assert text.count(old) == 1, f"{old.splitlines()[0]!r}: {text.count(old)} matches"
        text = text.replace(old, new, 1)
    return text


def patched(equs: dict | None = None, edits=()) -> tuple[int, ...]:
    """The firmware with `.equ NAME, value` lines replaced (exactly one match each) and/or exact-text edits
    (old, new; exactly one match each) -- build-time variants and mutants."""
    return text_words(patched_text(equs, edits))


class _Tick:
    def __await__(self):
        yield "tick"


class IssBus:
    """`resolved/set_input/watch/.cycle/async wait_cycle()` over an iss.Machine (the adapter of test_can_iss.py)."""

    def __init__(self, m):
        self.m = m
        self.cycle = 0
        self._drive: dict[int, int | None] = {}

    def set_input(self, pin, value):
        self._drive[pin] = value

    def watch(self, *pins):
        pass

    def _ext(self, pin):
        v = self._drive.get(pin)
        return 1 if v is None else v

    def resolved(self, pin):
        if pin < 8 and self.m._uio_driving(pin):
            return self.m._pin_drive(pin)
        return self._ext(pin)

    async def wait_cycle(self):
        await _Tick()
        return self.cycle

    def tick(self):
        m = self.m
        for pin in self._drive:
            m._ext_drive[pin] = self._ext(pin)
        m.step_cycle()
        self.cycle += 1


class Rig:
    """The firmware on a fresh machine with a LinBusModel on its pins.

    `table` = {frame id: entry} and `bufs` = {frame id: bytes} are written into the data memory before thread 0
    starts (what the host does through the host port); `nomt` patches V_NOMT; `words` defaults to the shipped
    firmware.  The C2H FIFO is drained at once (`tokens` = (cycle, word)).  `boot` clocks run before the rig
    returns, so the node is hunting for a break.  Frame helpers place a master frame `lead` cycles ahead."""

    def __init__(self, words=None, *, table=None, bufs=None, nomt=None, boot=3000, thread1=None, time0=0,
                 clear_table=False, d_tx=1, d_rx=1, start=True, drain=True, extra=(), words_patch=None):
        self.m = iss.Machine()
        self.m.load_words(list(words if words is not None else file_words()))
        m = self.m
        for base_word, w in extra:                 # more code or data (a second thread's program)
            m.load_words(list(w), base_word)
        self.drain = drain
        if clear_table:
            for i in range(64):
                m.write_word(FTAB + 4 * i, 0)
        for fid, e in (table or {}).items():
            m.write_word(FTAB + 4 * fid, e)
        for fid, d in (bufs or {}).items():
            for i, b in enumerate(bytes(d)[:8]):
                m.mem[BUF + 8 * fid + i] = b
        if nomt is not None:
            m.write_word(V_NOMT, nomt)
        self.bus = IssBus(m)
        self.lb = L.LinBusModel(self.bus, TX_PIN, RX_PIN, d_tx=d_tx, d_rx=d_rx)
        self.coro = self.lb.run()
        self.coro.send(None)
        for pin in list(self.bus._drive):
            m._ext_drive[pin] = self.bus._ext(pin)
        m.align_start(time0)
        self.tokens: list[tuple[int, int]] = []
        self.thread1 = thread1
        if start:
            m.threads[0].run = True
            if thread1 is not None:
                m.threads[1].pc = thread1
                m.threads[1].run = True
        self.tick(boot)

    # ---- time ----
    @property
    def cycle(self) -> int:
        return self.bus.cycle

    def tick(self, n: int = 1) -> None:
        bus, coro, m = self.bus, self.coro, self.m
        for _ in range(n):
            bus.tick()
            coro.send(None)
            if self.drain and m.c2h:
                while (w := m.pop()) is not None:
                    self.tokens.append((bus.cycle, w))

    def frame_at(self, t0: float, bit: float, fid: int, **kw) -> "Frame":
        """Place a master frame with its break starting at cycle t0 (no run)."""
        b = L.build_frame(t0, bit, fid, **kw)
        self.lb.add(b.wave)
        return Frame(self, b, bit, fid, None)

    def run_until(self, cycle: int) -> None:
        self.tick(max(0, int(cycle) - self.bus.cycle))

    def take(self) -> list[int]:
        """The token words received since the last take()."""
        out = [w for _, w in self.tokens]
        self.tokens = []
        return out

    # ---- memory ----
    def word(self, addr: int) -> int:
        return self.m.read_word(addr)

    def counters(self) -> dict:
        return {ST_NAME[i]: self.m.read_word(CNT + 4 * i) for i in range(13)}

    def buf(self, fid: int, n: int = 8) -> bytes:
        return bytes(self.m.mem[BUF + 8 * fid: BUF + 8 * fid + n])

    def set_table(self, fid: int, e: int) -> None:
        self.m.write_word(FTAB + 4 * fid, e)

    def set_buf(self, fid: int, d: bytes) -> None:
        for i, b in enumerate(bytes(d)[:8]):
            self.m.mem[BUF + 8 * fid + i] = b

    def tx_released(self) -> bool:
        """The node's TXD pad is recessive (the transmitter is off the bus)."""
        return self.bus.resolved(TX_PIN) == 1

    @property
    def late(self) -> bool:
        return bool(self.m.threads[0].late)

    # ---- frames ----
    def frame(self, bit: float, fid: int, *, lead: int = 3000, tail_bits: float = 0.0, n_resp: int | None = None,
              **kw) -> "Frame":
        """Place a master frame, run to its end plus `tail_bits` bit times (a slave response needs
        1 + 10 (N+1) bit times after the PID), return the Frame record.  n_resp = the number of response fields
        to decode from the bus (checksum included)."""
        f = self.frame_at(self.bus.cycle + lead, bit, fid, **kw)
        self.run_until(f.built.marks["frame_end"] + tail_bits * bit)
        f.tokens = self.take()
        f.n_resp = n_resp
        return f


class Frame:
    def __init__(self, rig: Rig, built, bit: float, fid: int, n_resp):
        self.rig, self.built, self.bit, self.fid = rig, built, bit, fid
        self.tokens: list[int] = []
        self.n_resp = n_resp

    def response(self, n_data: int, t_to: float | None = None) -> dict:
        """Decode the slave's response from the bus (everything the master saw after the PID)."""
        return L.response_report(self.rig.lb.bus_wave(), self.built.marks["pid_end"], self.bit, n_data, t_to)


# ---------------------------------------------------------------------------------------------------------------------
# White-box: one subroutine at a time
# ---------------------------------------------------------------------------------------------------------------------

def call_sub(label: str, regs: dict | None = None, mem: dict | None = None, words=None, sym=None,
             max_cycles: int = 20000) -> tuple[list[int], iss.Machine]:
    """Run the firmware subroutine `label` (return with r7) in isolation on a fresh machine: registers `regs`
    ({n: value}) and memory words `mem` ({byte address: value}) are set first, a HALT stub is the return address.
    Returns (r0..r7 after the return, the machine)."""
    words = list(words if words is not None else file_words())
    sym = sym if sym is not None else symbols(words)
    stub = 0x3FF                                         # word address of a HALT 0 (past all code and data)
    m = iss.Machine()
    m.load_words(words)
    m.write_word(stub * 4, tasm.assemble("halt 0")[0])
    for a, v in (mem or {}).items():
        m.write_word(a, v)
    th = m.threads[0]
    th.pc = sym[label] >> 2
    for n, v in (regs or {}).items():
        th.write(n, v)
    th.write(7, stub)
    m.align_start(0)
    th.run = True
    for _ in range(max_cycles):
        if m.halted(0):
            break
        m.step_cycle()
    else:
        raise TimeoutError(label)
    return m.regs(0), m
