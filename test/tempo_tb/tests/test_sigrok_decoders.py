"""sigrok decoders (libsigrokdecode, written by others) judge the pad traces of TEMPO firmware: pytest wrapper of
scripts/sigrok_check.py.  The traces come from the ISS; see docs/SIGROK.md.

These checks run LOCALLY and are not in CI: they need `sigrok-cli` (brew install sigrok-cli), and the whole module is
skipped, with that reason, when it is not on PATH.

  test_decoder_check[...]    one test per check of the script; the payload the decoder reports must equal what the
                             scenario sent, with no decoder error or warning annotation
  test_planted_fault_*       firmware faults the decoders must catch: each planted fault makes a check fail
                             (among them the JTAG defect this cross-check found, fixed in jtag_probe.s on 2026-11-12)

Run: pytest test/tempo_tb/tests/test_sigrok_decoders.py -q
"""
from __future__ import annotations

import importlib.util
import pathlib
import shutil
import sys

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("sigrok-cli") is None,
    reason="sigrok-cli is not on PATH (brew install sigrok-cli): the sigrok decoder checks run locally, not in CI")

_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "sigrok_check.py"
_spec = importlib.util.spec_from_file_location("sigrok_check", _SCRIPT)
sc = importlib.util.module_from_spec(_spec)
sys.modules["sigrok_check"] = sc
_spec.loader.exec_module(sc)

KNOWN_DEFECT: dict[str, str] = {}     # none open; jtag_stale_tms was fixed in jtag_probe.s on 2026-11-12


def _ids():
    out = []
    for name in sc.CHECKS:
        if name in KNOWN_DEFECT:
            out.append(pytest.param(name, marks=pytest.mark.xfail(strict=True, reason=KNOWN_DEFECT[name])))
        else:
            out.append(name)
    return out


@pytest.mark.parametrize("name", _ids())
def test_decoder_check(name):
    r = sc.CHECKS[name]()
    for x in (r if isinstance(r, list) else [r]):
        print(x.line())
        assert x.ok, x.problems


def _fails(result_fn):
    """True if the check reports a problem (or cannot complete: a firmware that hangs fails the scenario too)."""
    try:
        r = result_fn()
    except (AssertionError, TimeoutError) as e:     # a rig's own verdict that the scenario could not complete;
        return True, [f"scenario could not complete: {e}"]   # any other exception type is a broken test and propagates
    return (not r.ok), r.problems


def test_planted_fault_uart_bit_time():
    """uart_tx_ser with a 27 % longer bit time: the uart decoder (115200) decodes other bytes or flags framing."""
    w = sc.mutant_words("uart_tx_ser.s", "        li      r1, UART_115200\n", "        li      r1, UART_115200 + 30000\n")
    assert sc.check_uart_tx_ser(sc.fw_words("uart_tx_ser.s")).ok
    failed, why = _fails(lambda: sc.check_uart_tx_ser(w))
    assert failed, "the planted bit-time fault went undetected"


def test_planted_fault_uart_parity():
    """uart_baud 8O1 with the odd-parity inversion removed: the bridge sends even parity, the decoder says parity error."""
    w = sc.mutant_words("uart_baud.s", "        xor     r2, r2, r4              ; odd parity: inverted\n", "        nop\n")
    assert sc.check_uart_baud(230400, "8O1").ok
    failed, why = _fails(lambda: sc.check_uart_baud(230400, "8O1", words=w))
    assert failed and any("parity" in p.lower() or "decoded" in p for p in why), why


def test_planted_fault_can_crc_polynomial():
    """can_node with a wrong CRC-15 polynomial: the frames' CRC no longer matches the one recomputed from the decoded bits
    (or the peers reject the frames and the run cannot complete): either way the check fails."""
    w = sc.mutant_words("can_node.s", "        li      r1, 0x4599\n", "        li      r1, 0x4598\n", count=2)
    failed, why = _fails(lambda: sc.check_can((0.0,), 2, words=w, name="can_fault"))
    assert failed


def test_planted_fault_spi_cpol_ignored():
    """spi_slave that ignores CPOL: with the decoder told CPOL 1 the MISO bytes are wrong."""
    w = sc.mutant_words("spi_slave.s", "        lui     r2, %hi(S_CPOL)", "        li      r2, 0")
    failed, why = _fails(lambda: sc.check_spi_slave(w))
    assert failed


def test_planted_fault_i2c_target_ack_missing():
    """i2c_target that never pulls SDA low for the ACK (mutant `ack_missing` of test_i2c_target_iss.py): the i2c decoder sees
    NACK where the controller model's transfers expect ACK."""
    w = sc.mutant_words("i2c_target.s", "        clrpt   r4, SDA_M              ; ACK (first: it is the time-critical part)", "        nop")
    assert sc.check_i2c_target(400).ok
    failed, why = _fails(lambda: sc.check_i2c_target(400, words=w))
    assert failed


def test_planted_fault_jtag_stale_tms():
    """The defect this cross-check found on 2026-11-12, planted again: scan_common clearing TMS words 0..W-1 only (the
    loop bound of sc_zero_tms as it was) leaves the TAP outside Run-Test/Idle after a scan that follows a longer one."""
    assert sc.check_jtag_stale_tms().ok
    assert sc.check_jtag_stale_tms(n=129).ok
    old = sc.mutant_words("jtag_probe.s", "        bltu    r4, r6, sc_zero_done", "        bgeu    r6, r4, sc_zero_done")
    r = sc.check_jtag_stale_tms(words=old)
    assert not r.ok, "the old loop bound went undetected"
