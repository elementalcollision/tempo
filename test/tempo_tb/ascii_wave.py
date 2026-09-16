"""ascii_wave: render (cycle, pin, level) event streams as text waveforms,
and diff them against golden files -- "expect tests" in the Hardcaml
spirit (docs/spec/VERIFICATION.md section 4).

    events = pins.events                 # from PinBus, or a model's own log
    text = render(events, pins=[10, 21], names={10: "TX", 21: "BTN"})
    expect("uart_tx_0x55", text)         # compares against
                                          # test/system/expect/uart_tx_0x55.txt
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["render", "expect", "DEFAULT_EXPECT_DIR"]

# test/tempo_tb/ascii_wave.py -> test/system/expect
DEFAULT_EXPECT_DIR = Path(__file__).resolve().parent.parent / "system" / "expect"

_LOW = "_"
_HIGH = "‾"  # '‾' OVERLINE
_RISE = "/"
_FALL = "\\"
_UNKNOWN = "x"


def _levels_at(events_for_pin: list[tuple[int, int]], start: int, end: int, idle: int) -> list[int]:
    """events_for_pin: sorted (cycle, level) pairs. Returns the level at
    every cycle in [start, end)."""
    out = []
    idx = 0
    level = idle
    n = len(events_for_pin)
    for c in range(start, end):
        while idx < n and events_for_pin[idx][0] <= c:
            level = events_for_pin[idx][1]
            idx += 1
        out.append(level)
    return out


def render(
    events,
    pins,
    names: dict | None = None,
    start_cycle: int | None = None,
    end_cycle: int | None = None,
    cycles_per_char: int = 1,
    idle_level: int = 0,
    ruler: bool = True,
    gutter_width: int | None = None,
    ruler_relative: bool = False,
) -> str:
    """Render selected pins' transition history as a text waveform.

    events: iterable of (cycle, pin, level) transitions, e.g. PinBus.events
        or the concatenation of several models' logs.
    pins: ordered list of pin keys (whatever was used as the 2nd element of
        each event tuple: an int pin index, or a name) to render, top to
        bottom.
    names: optional {pin_key: label} for the left-hand gutter; defaults to
        str(pin_key).
    ruler_relative: label the ruler from 0 at start_cycle instead of with
        absolute cycle numbers.
    start_cycle/end_cycle: window to render; default is the full span
        covered by `events`.
    cycles_per_char: downsample factor; each output column covers this many
        cycles (net transition over the bucket is shown as an edge char).
    idle_level: level assumed before the first recorded event for a pin.
    """
    names = names or {}
    by_pin: dict = {}
    for cycle, pin, level in events:
        by_pin.setdefault(pin, []).append((cycle, level))
    for lst in by_pin.values():
        lst.sort(key=lambda t: t[0])

    all_cycles = [c for lst in by_pin.values() for c, _ in lst]
    if start_cycle is None:
        start_cycle = min(all_cycles, default=0)
    if end_cycle is None:
        end_cycle = max(all_cycles, default=start_cycle) + 1
    end_cycle = max(end_cycle, start_cycle + 1)

    gutter_width = gutter_width or max(
        [len(str(names.get(p, p))) for p in pins] + [1]
    )

    lines = []
    if ruler:
        ruler_text = _render_ruler(start_cycle, end_cycle, cycles_per_char,
                                   origin=start_cycle if ruler_relative else 0)
        lines.append(" " * (gutter_width + 2) + ruler_text)

    for pin in pins:
        label = str(names.get(pin, pin)).rjust(gutter_width)
        levels = _levels_at(by_pin.get(pin, []), start_cycle, end_cycle, idle_level)
        row = _render_row(levels, cycles_per_char)
        lines.append(f"{label}: {row}")

    return "\n".join(lines) + "\n"


def _render_ruler(start: int, end: int, cycles_per_char: int, origin: int = 0) -> str:
    """Cycle labels every 10 cycles; `origin` is subtracted from them, so a
    golden file can describe a waveform's shape without depending on how
    many cycles the testbench spent before it (e.g. gate-level X-init)."""
    n_chars = (end - start + cycles_per_char - 1) // cycles_per_char
    chars = [" "] * n_chars
    for i in range(0, n_chars):
        cyc = start + i * cycles_per_char - origin
        if cyc % 10 == 0:
            label = str(cyc)
            for j, ch in enumerate(label):
                if i + j < n_chars:
                    chars[i + j] = ch
    return "".join(chars)


def _render_row(levels: list[int], cycles_per_char: int) -> str:
    if not levels:
        return ""
    chars = []
    prev_last = levels[0]
    for i in range(0, len(levels), cycles_per_char):
        bucket = levels[i:i + cycles_per_char]
        first, last = bucket[0], bucket[-1]
        if first != prev_last:
            chars.append(_RISE if first == 1 else _FALL)
        elif first != last:
            chars.append(_RISE if last == 1 else _FALL)
        else:
            chars.append(_HIGH if last == 1 else _LOW)
        prev_last = last
    return "".join(chars)


def expect(name: str, text: str, expect_dir=None) -> bool:
    """Compare `text` against test/system/expect/<name>.txt.

    - If the golden file is missing and UPDATE_EXPECT=1: create it, return True.
    - If the golden file is missing and UPDATE_EXPECT is not set: write
      <name>.actual and raise AssertionError.
    - If UPDATE_EXPECT=1: overwrite the golden with `text` and return True
      (regenerates goldens on demand).
    - Otherwise compare; on mismatch write <name>.actual and raise
      AssertionError; on match remove any stale .actual and return True.
    """
    d = Path(expect_dir) if expect_dir is not None else DEFAULT_EXPECT_DIR
    d.mkdir(parents=True, exist_ok=True)
    golden_path = d / f"{name}.txt"
    actual_path = d / f"{name}.actual"

    if not text.endswith("\n"):
        text += "\n"

    update = os.environ.get("UPDATE_EXPECT") == "1"

    if update:
        golden_path.write_text(text)
        if actual_path.exists():
            actual_path.unlink()
        return True

    if not golden_path.exists():
        actual_path.write_text(text)
        raise AssertionError(
            f"ascii_wave.expect({name!r}): no golden file at {golden_path}; "
            f"wrote {actual_path}. Re-run with UPDATE_EXPECT=1 to create it."
        )

    golden = golden_path.read_text()
    if golden != text:
        actual_path.write_text(text)
        raise AssertionError(
            f"ascii_wave.expect({name!r}): waveform mismatch\n"
            f"  golden: {golden_path}\n"
            f"  actual: {actual_path}\n"
            f"--- expected ---\n{golden}--- actual ---\n{text}"
        )

    if actual_path.exists():
        actual_path.unlink()
    return True
