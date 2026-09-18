"""H2C/C2H FIFO, signal, and host-flag ops; HALT codes; host CSR semantics
(HOST.md section 2): CTRL run/step/reset/time_rst/resume, PC0/PC1, STATUS,
FLAGS (W1C), IRQ_MASK, SCRATCH, H2C_FREE, debug register reads."""

import pytest

from tools.tempo import asm, iss


def test_push_pop_blocking_and_full_empty_nonblocking():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        li      r1, 11
        push    r1
        li      r2, 22
        push    r2
        li      r3, 33
        push    r3
        li      r4, 44
        pushnb  r4          ; C2H depth 4: room for exactly one more
        pushnb  r5          ; now full -> TO=1, nothing pushed
        rdstat  r6
        halt    0
    """))
    m.threads[0].run = True
    assert m.run_until_halted(2000)
    assert m.c2h == [11, 22, 33, 44]
    assert m.threads[0].to_flag == 1


def test_popnb_empty_sets_to_and_zero():
    m = iss.Machine()
    m.load_words(asm.assemble("popnb r1\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert m.threads[0].to_flag == 1
    assert m.regs(0)[1] == 0


def test_host_push_core_pop_and_core_push_host_pop():
    m = iss.Machine()
    m.load_words(asm.assemble("pop r1\naddi r2, r1, 5\npush r2\nhalt 0\n"))
    assert m.push(100)
    m.threads[0].run = True
    assert m.run_until_halted(2000)
    assert m.regs(0)[1] == 100
    assert m.pop() == 105
    assert m.pop() is None


def test_host_push_full_sets_overflow_and_drops():
    m = iss.Machine()
    for i in range(4):
        assert m.push(i)
    assert m.push(99) is False  # dropped, FIFO full
    status = m.read_csr(0x03)
    assert (status >> 11) & 1 == 1  # h2c_ovf sticky
    status2 = m.read_csr(0x03)
    assert (status2 >> 11) & 1 == 0  # cleared by reading STATUS


def test_sigset_sigclr_waitsig_waitsigc():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        sigset  0b101
        waitsig 0b100
        rdstat  r1
        waitsigc 0b101
        rdstat  r2
        halt    0
    """))
    m.threads[0].run = True
    assert m.run_until_halted(2000)
    sig1 = (m.regs(0)[1] >> 12) & 0xFF
    sig2 = (m.regs(0)[2] >> 12) & 0xFF
    assert sig1 == 0b101       # WAITSIG doesn't clear
    assert sig2 == 0           # WAITSIGC cleared the bits it waited on


def test_cross_thread_signal_handshake():
    m = iss.Machine()
    m.load_words(asm.assemble("waitsig 1\nhalt 11\n"), 0)
    m.load_words(asm.assemble("sigset 1\nhalt 22\n"), iss.MEM_WORDS // 2)
    m.threads[1].pc = iss.MEM_WORDS // 2
    m.threads[0].run = True
    m.threads[1].run = True
    assert m.run_until_halted(5000)
    assert m.haltcode(0) == 11 and m.haltcode(1) == 22


def test_irq_sets_host_flags_and_status_and_line():
    m = iss.Machine()
    m.load_words(asm.assemble("irq 0b1010\nhalt 0\n"))
    m.write_csr(0x0C, 0xFF)  # unmask host flags into irq
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    status = m.read_csr(0x03)
    assert (status >> 16) & 0xFF == 0b1010
    assert (status >> 15) & 1 == 1
    m.write_csr(0x0B, 0b1010)  # W1C clear
    assert m.read_csr(0x0B) == 0
    assert m.irq_line() is False


def test_irq_mask_c2h_and_halted_bits():
    m = iss.Machine()
    m.load_words(asm.assemble("li r1,1\npush r1\nhalt 0\n"))
    m.threads[0].run = True
    m.write_csr(0x0C, 1 << 8)  # C2H-non-empty -> irq
    assert m.run_until_halted(1000)
    assert m.irq_line() is True
    m.pop()
    assert m.irq_line() is False
    m.write_csr(0x0C, 1 << 9)  # any-halted -> irq
    assert m.irq_line() is True  # thread0 already halted


@pytest.mark.parametrize("code", [0, 1, 42, 255])
def test_halt_codes(code):
    m = iss.Machine()
    m.load_words(asm.assemble(f"halt {code}\n"))
    m.threads[0].run = True
    assert m.run_until_halted(100)
    assert m.haltcode(0) == code


def test_rdstat_bits():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        li     r1, 5
        push   r1
        sigset 0b11
        rdstat r2
        halt   0
    """))
    m.threads[0].run = True
    assert m.run_until_halted(2000)
    v = m.regs(0)[2]
    assert v & 1 == 0                 # thread id
    assert (v >> 5) & 0x7 == 1        # C2H fill level
    assert (v >> 12) & 0xFF == 0b11   # signal flags


def test_rdstatc_clears_sticky_late():
    m = iss.Machine()
    m.load_words(asm.assemble("""
        rdtime r3
        li     r4, 0xFF
        outt   r4, r3, 0xFF00   ; already-due target -> LATE
        rdstat  r1
        rdstatc r2
        rdstat  r5
        halt   0
    """))
    m.threads[0].run = True
    assert m.run_until_halted(1000)
    assert (m.regs(0)[1] >> 2) & 1 == 1
    assert (m.regs(0)[2] >> 2) & 1 == 1  # still shows set at the moment of the clearing read
    assert (m.regs(0)[5] >> 2) & 1 == 0  # cleared afterwards
    assert m.threads[0].late is False


# ---- host CSR semantics ----

def test_ctrl_run_step_reset_time_rst_clr_illegal():
    m = iss.Machine()
    m.load_words(asm.assemble("addi r1,r0,1\naddi r1,r1,1\naddi r1,r1,1\nhalt 0\n"))
    m.write_csr(0x02, 1 << 4)  # step0 pulse
    m.run(4)
    assert m.regs(0)[1] == 1
    assert m.threads[0].step_arm is False

    m.write_csr(0x02, 0b1)  # run0
    assert m.run_until_halted(1000)
    assert m.regs(0)[1] == 3

    m.write_csr(0x02, 1 << 8)  # rst0
    assert m.regs(0)[1] == 0 and m.pc(0) == 0 and m.threads[0].run is False

    m.time = 12345
    m.write_csr(0x02, 1 << 16)  # time_rst
    assert m.time == 0

    m.illegal = True
    m.write_csr(0x02, 1 << 17)  # clr_illegal
    assert m.illegal is False


def test_ctrl_resume_pulse_clears_halted():
    m = iss.Machine()
    m.load_words(asm.assemble("halt 3\naddi r1,r1,1\nhalt 4\n"))
    m.write_csr(0x02, 1)
    assert m.run_until_halted(100)
    assert m.haltcode(0) == 3
    m.write_csr(0x02, 1)  # re-write run=1 pulses resume
    assert m.run_until_halted(100)
    assert m.haltcode(0) == 4


def test_pc0_writable_only_when_not_running():
    m = iss.Machine()
    m.load_words(asm.assemble(".org 5\nhalt 7\n"))
    m.write_csr(0x04, 5)
    assert m.read_csr(0x04) == 5
    m.threads[0].run = True
    m.write_csr(0x04, 99)  # ignored: thread is running
    assert m.pc(0) == 5
    assert m.run_until_halted(100)
    assert m.haltcode(0) == 7


def test_pc1_sets_reset_vector_and_current_pc():
    m = iss.Machine()
    m.load_words(asm.assemble(".org 20\nhalt 9\n"))
    m.write_csr(0x05, 20)
    assert m.threads[1].pc == 20
    m.write_csr(0x02, 1 << 9)  # rst1: re-applies pc_init_1
    assert m.threads[1].pc == 20
    m.write_csr(0x02, 0b10)  # run1
    assert m.run_until_halted(100)
    assert m.haltcode(1) == 9


def test_scratch_and_h2c_free():
    m = iss.Machine()
    m.write_csr(0x0E, 0xCAFEBABE)
    assert m.read_csr(0x0E) == 0xCAFEBABE
    assert m.read_csr(0x0F) == 4
    m.push(1)
    m.push(2)
    assert m.read_csr(0x0F) == 2


def test_debug_register_reads():
    m = iss.Machine()
    m.load_words(asm.assemble("li r3, 77\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(100)
    assert m.read_csr(0x10 + 3) == 77
    assert m.read_csr(0x10 + 0) == 0  # r0 always 0


def test_id_and_version_csrs():
    m = iss.Machine()
    assert m.read_csr(0x00) == 0x504D4554
    assert m.read_csr(0x01) == 0x00000001


def test_pins_pout_pincfg_csrs():
    m = iss.Machine()
    m.load_words(asm.assemble("li r1, 0x55\npincfg r1\nli r2, 0x1234\noutp r2, 0xFFFF\nhalt 0\n"))
    m.threads[0].run = True
    assert m.run_until_halted(100)
    assert m.read_csr(0x0A) == 0x55  # DIR=0x55, OD=0
    assert m.read_csr(0x09) == (0x1234 & ~0x300)


# ---- undefined encodings (ISA.md 3; tempo_core.v is_unit_op) ----

def test_undefined_opcode_sets_illegal_and_executes_as_nop():
    m = iss.Machine()
    m.load_words([asm.assemble("addi r1, r0, 5\n")[0], 0x0F << 26 | 0x00123456, asm.assemble("halt 0\n")[0]])
    m.threads[0].run = True
    assert m.run_until_halted(100)
    assert m.illegal is True
    assert m.regs(0)[1] == 5


def test_undefined_sub_opcode_completes_unflagged_and_writes_unit_read_data():
    # SER 0x1D sub 7, CRC 0x1E subs 5..7 and SYS 0x1F sub 7: the unit accepts the
    # request and completes it in one slot, the core does not flag it, and rd
    # receives the unit's read data as for every unit op: 0 from SER and SYS,
    # the thread's CRC value from CRC (tempo_ser_block/sys/crc_block u_rd).
    for op, sub, expect in ((0x1D, 7, 0), (0x1E, 5, 0x2F), (0x1E, 6, 0x2F), (0x1E, 7, 0x2F), (0x1F, 7, 0)):
        m = iss.Machine()
        word = (op << 26) | (1 << 23) | (2 << 20) | (sub << 17) | 0x1ABCD   # rd = r1
        m.load_words(asm.assemble("li r3, 7\ncrccfg r3\nli r3, 0x2F\ncrcinit r3\naddi r1, r0, 5\n")
                     + [word] + asm.assemble("halt 0\n"))
        m.threads[0].run = True
        assert m.run_until_halted(100), (op, sub)
        assert m.illegal is False, (op, sub)
        assert m.regs(0)[1] == expect, (op, sub, m.regs(0)[1])
