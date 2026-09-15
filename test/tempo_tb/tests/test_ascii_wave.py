"""Unit tests for tempo_tb.ascii_wave: rendering and golden-file compare."""

import pytest

from tempo_tb import ascii_wave


def _square_wave_events(pin, period, n_edges, start=0):
    events = []
    level = 0
    cycle = start
    for _ in range(n_edges):
        events.append((cycle, pin, level))
        level ^= 1
        cycle += period
    return events


def test_render_basic_square_wave():
    events = _square_wave_events(pin=1, period=4, n_edges=6)
    text = ascii_wave.render(events, pins=[1], names={1: "CLK"}, ruler=False)
    lines = text.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("CLK: ")
    row = lines[0].split(": ", 1)[1]
    # events span cycles [0, 20]; render()'s default window is
    # [min(cycle), max(cycle)+1) -> 21 columns at 1 cycle/char.
    assert len(row) == 21
    # levels visit 0,1,0,1,0,1 -> three rising and two falling transitions
    assert row.count("/") == 3
    assert row.count("\\") == 2
    # the rising edge at cycle 4 (index 4) is the first level change
    assert row[4] == "/"


def test_render_multi_pin_alignment():
    events = [(0, "a", 0), (2, "a", 1), (5, "a", 0), (0, "b", 1), (3, "b", 0)]
    text = ascii_wave.render(events, pins=["a", "b"], ruler=False)
    lines = text.splitlines()
    assert len(lines) == 2
    # both rows must be the same width (aligned columns)
    widths = [len(line.split(": ", 1)[1]) for line in lines]
    assert widths[0] == widths[1]


def test_expect_creates_golden_with_update_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("UPDATE_EXPECT", "1")
    text = "hello\nwaveform\n"
    assert ascii_wave.expect("demo_golden", text, expect_dir=tmp_path) is True
    golden = tmp_path / "demo_golden.txt"
    assert golden.exists()
    assert golden.read_text() == text


def test_expect_matches_existing_golden(tmp_path, monkeypatch):
    monkeypatch.delenv("UPDATE_EXPECT", raising=False)
    golden = tmp_path / "demo_match.txt"
    golden.write_text("same\ntext\n")
    assert ascii_wave.expect("demo_match", "same\ntext\n", expect_dir=tmp_path) is True
    assert not (tmp_path / "demo_match.actual").exists()


def test_expect_mismatch_writes_actual_and_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("UPDATE_EXPECT", raising=False)
    golden = tmp_path / "demo_mismatch.txt"
    golden.write_text("expected\n")
    with pytest.raises(AssertionError):
        ascii_wave.expect("demo_mismatch", "actual\n", expect_dir=tmp_path)
    actual = tmp_path / "demo_mismatch.actual"
    assert actual.exists()
    assert actual.read_text() == "actual\n"


def test_expect_missing_golden_without_update_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("UPDATE_EXPECT", raising=False)
    with pytest.raises(AssertionError):
        ascii_wave.expect("demo_missing", "text\n", expect_dir=tmp_path)
    assert (tmp_path / "demo_missing.actual").exists()
    assert not (tmp_path / "demo_missing.txt").exists()


def test_expect_default_dir_is_test_system_expect():
    assert ascii_wave.DEFAULT_EXPECT_DIR.parts[-2:] == ("system", "expect")


def test_uart_frame_golden_waveform():
    """A representative render+expect round trip against a real repo-tracked
    golden file (test/system/expect/unit_ascii_uart_frame.txt), regenerated
    with UPDATE_EXPECT=1 when this test's shape intentionally changes."""
    # One synthetic UART frame at pin 5: idle high, start bit, 0x55 (LSB
    # first: 1,0,1,0,1,0,1,0), stop bit -- 10 bit times of 4 cycles each.
    bits = [0] + [(0x55 >> i) & 1 for i in range(8)] + [1]
    events = []
    cycle = 0
    prev = 1
    for b in bits:
        if b != prev:
            events.append((cycle, 5, b))
            prev = b
        cycle += 4
    text = ascii_wave.render(events, pins=[5], names={5: "TX"}, ruler=False)
    ascii_wave.expect("unit_ascii_uart_frame", text)
