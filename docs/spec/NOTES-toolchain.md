# Toolchain implementation notes

Records ambiguities found while implementing `tools/tempo/` against
`ISA.md`, `ARCH.md`, and `HOST.md`, the reading picked for each, and the
one confirmed spec bug (now fixed upstream in ISA.md v0.1.1/v0.1.2). This
file is additive documentation only; the spec files themselves were not
modified.

## 1. Opcode field width vs. the v0.1 opcode map (spec bug, now fixed)

**Found while building `isa.py`.** ISA.md section 2's encoding diagram
gives `op` exactly 6 bits (`ir[31:26]`), confirmed independently by
`src/tempo_defs.vh`'s `IR_OP(ir) = ir[31:26]`, by ARCH.md section 3's
`tempo_core` port `output reg [5:0] u_op`, and by `tempo_top.v`'s
`wire [5:0] u_op`. The v0.1 opcode map, however, assigned 0x40-0x56 to the
serializer/CRC/host-FIFO groups. A 6-bit field holds only 64 values; groups
1-4 (NOP through WAITP, 0x00-0x3F) alone already use 57 of them (7 gaps:
0x0F, 0x1B-0x1F, 0x2F -- 0x0F is `MOV`, itself explicitly "not a distinct
opcode"). The 19 opcode-groups documented at 0x40-0x56 cannot be renumbered
into that leftover space, or into any 6-bit encoding at all: 76 distinct
opcode identities do not fit in 64 slots even with zero gaps between
groups. `tempo_top.v`'s own dispatch (`sel_ser = (u_op >= 6'h40) && ...`)
inherits the same impossibility and cannot be synthesized as written.

This was reported during development; the spec was fixed in **ISA.md
v0.1.1** (see `CHANGELOG.md`) with three GROUP opcodes -- `0x1D` = SER
(f = unit index), `0x1E` = CRC, `0x1F` = SYS (f = the blocking/clearing
variant where one exists) -- using the `rt` field (which none of these
instructions needs as a register index) as a 3-bit sub-opcode
(`op.sub` in the table, `u_sub[2:0]` on the unit bus). `isa.py` implements
exactly this (`SER_OP`/`CRC_OP`/`SYS_OP`, `InstrDef.sub`). The other 57
opcodes are untouched and match `tempo_defs.vh` bit-for-bit. **ISA.md
v0.1.2** additionally added `OUTPB`/`OUTTB` (opcodes 0x36/0x37, f=1): same
as `OUTP`/`OUTT` but broadcast bit 0 of `rs` to every masked pin instead of
taking each pin's own bit -- also implemented.

## 2. `WAITP`'s unused enable bit

`WATCH` and `WAITP` share the same `{enable[7], cond[6:5], pin[4:0]}` imm
layout, but `WAITP` is a one-shot: ARCH.md section 6 says hardware forces
`enable=1` internally on arm regardless of bit 7's value, so `WAITP` never
exposes `enable` as an operand. The bit is therefore genuinely unused for
`WAITP`, and `isa.py` encodes it as `0`, per the general "fields not used
by an instruction are encoded as 0" rule (ISA.md section 2) -- not `1`. An
earlier draft of this encoder forced it to `1` "for clarity"; that was
inconsistent with `encode_raw()`'s packed-immediate spelling of `WAITP`
(`waitp rd, rs, imm`, ISA.md section 6 addendum) and broke disasm/asm
round-tripping, so it was corrected to match the general rule.

## 3. `MOV` is a pure assembler pseudo, not opcode 0x0F

The v0.1 opcode map lists `0x0F | MOV rd, rs` but immediately qualifies it
as "assembler only; not a distinct opcode" -- and `tempo_defs.vh` has no
`OP_MOV`. `isa.py`'s `OPCODE_TABLE` therefore has no `MOV` entry at all;
`0x0F` decodes as an undefined/illegal opcode (NOP + illegal flag), and
`mov rd, rs` is purely an `asm.py` pseudo-instruction expanding to
`ADD rd, rs, r0` (ISA.md section 6).

## 4. Address model: `.org` in words, labels as byte addresses

ISA.md's assembly syntax section says directives include `.org N` without
specifying units; the coordinator clarified `.org N` takes a **word**
address (consistent with PC being word-addressed). Implemented as
`byte_cursor = N*4`.

Labels themselves store **byte** addresses internally (`asm.py`'s
docstring calls this the "universal address currency"), matching
ISA.md 1.3's byte-addressed memory model and letting a label be used
directly as an `LW`/`SW`/`LB`/`SB` pointer via `li r1, mylabel`. Branch
offsets and `J`/`JAL` targets are word-addressed per the ISA, so `asm.py`
converts a label's byte address to word units (and, for branches, to a
`PC+1`-relative offset) automatically wherever an instruction's encoding
calls for it -- this is invisible from the source side; a branch/jump
operand is always written as a plain address expression (usually just a
label).

`.align N` (word count) pads with zero bytes to the next `N`-word
boundary, consistent with the same word-centric convention.

## 5. `.string` has no implicit terminator

`.string "..."` writes exactly the given bytes (with `\n`/`\t`/`\0`/`\\`/
`\'`/`\"` escapes) and nothing else -- no implicit NUL. A following
directive continues writing immediately after those bytes; use `.align`
first if word alignment is wanted (verified in
`tools/tempo/tests/test_asm.py::test_string_with_no_align_overlaps_next_word_by_design`,
which is a deliberate, documented behavior, not a bug).

## 6. `li`'s pseudo-op sizing across passes

`li rd, imm` must be 1 instruction when the value fits `ADDI` (signed 16)
or `ORI` (unsigned 16), else `LUI`+`ORI` (task spec / ISA.md section 6).
Because this is a two-pass assembler, pass 1 must already know how many
words `li` occupies to compute every later label's address, but a
forward-referenced expression's value isn't known until all symbols exist.
Resolution: pass 1 evaluates the expression eagerly against whatever
symbols are already defined at that point (so `.equ`s defined earlier in
the file size optimally); if the expression contains a symbol not yet
defined (a genuine forward reference), pass 1 conservatively reserves 2
words. Pass 2 (which has every symbol) is *forced* to honor pass 1's word
count exactly, even if the now-fully-resolved value would technically fit
in fewer words -- otherwise pass 2 could silently emit fewer words than
pass 1 reserved space for, leaving a stray zero word and desynchronizing
every later address from what pass 1 already committed labels to (this
was a real bug caught by
`test_asm.py::test_li_forward_reference_conservative_two_words` during
development, fixed via `_li_words(..., force_words=...)`).

## 7. Friendly vs. packed operand forms

Per the coordinator's addendum to ISA.md section 6, several instructions
accept both a fully-decomposed "friendly" form and a single packed
immediate (matching how ISA.md's own encoding notes describe the imm
layout): `bfe rd,rs,pos,width` / `bfe rd,rs,imm`; `watch pin,cond`
(enable=1 implied) / `watch pin,cond,enable` / `watch imm`;
`waitp rd,rs,pin,cond` / `waitp rd,rs,imm`. `isa.py` exposes the
decomposed operands as the canonical `encode()`/`decode()` contract (and
`disasm.py` always prints the decomposed form, since it round-trips
unambiguously); `asm.py` additionally recognizes the packed spelling via
`isa.encode_raw()`, which takes a pre-packed `imm16` directly.

## 8. Memory syntax is mandatory for `LW`/`SW`/`LB`/`SB`

The task spec gives bracket/paren syntax (`lw r1, [r2 + 8]`,
`lw r1, 8(r2)`) for these four mnemonics and no plain comma-separated
alternative; `asm.py` requires exactly 2 operands (register, memory) for
them and parses `[rs]` / `[rs +/- imm]` / `imm(rs)`, matching
`disasm.py`'s output exactly so disassembly round-trips.

## 9. `J`/`JAL` target range

`target` is `uimm16` in the raw field, but `PC` is only 10 bits (1024-word
memory, ISA.md 1.2/1.3). `asm.py` validates a resolved target's word
address against `0..1023` (the real constraint) rather than the full
16-bit field range; `isa.py`'s decode masks a raw word's target to the low
10 bits on read, mirroring "hardware ignores" bits it doesn't use.

## 10. Disassembling undefined opcodes

An undefined opcode/sub-opcode decodes to `illegal=True` (hardware: NOP +
illegal flag). Since reassembling the literal mnemonic `NOP` would not
reproduce the original (illegal) word, `disasm.py` instead emits
`.word 0x........` with an explanatory comment for these -- byte-exact
round-trip via `asm.py`'s `.word` directive, and honest about there being
no canonical mnemonic for a word that was never a valid instruction.
A word with f = 1 outside the f pairs is not undefined either: the RTL
reads f only for the pairs (`BTO`/`BNTO`, `OUTP`/`OUTPB`, `OUTT`/`OUTTB`,
`SETP`/`SETPT`, `CLRP`/`CLRPT`, `PUSH`/`PUSHNB`, `POP`/`POPNB`,
`WAITSIG`/`WAITSIGC`, `RDSTAT`/`RDSTATC`) and as SER's unit, so every other
mnemonic (the CRC members since VERIFICATION.md section 8 entry 25, the
other 55 since entry 26) has `f_value` None and decodes with either f;
`disasm.py` prints the mnemonic, which reassembles with f = 0, as for any
other non-zero unused field (a non-zero rd on a unit op without a
destination included, which the hardware writes with the unit's read data,
entry 26). `encode` still writes f = 0, so no assembled word changed.

## 11. ISS scope decisions

* **Host memory/CSR access is modeled as an instantaneous side channel**
  (`Machine.read_word`/`write_word`/`read_csr`/`write_csr`/`push`/`pop`),
  not routed through a cycle-accurate arbiter with the 16-cycle steal rule
  (ISA.md 1.3). The two hardware threads never actually contend for the
  memory port in this model (their issue cycles never coincide by
  construction of the NT=2 barrel, confirmed by the cost-model tests), so
  the only place host-vs-core arbitration could matter is a host memory
  transaction landing on a cycle a thread also wants -- relevant to
  RTL-level timing verification, not to the golden functional/timing model
  this ISS provides for firmware bring-up. Documented here rather than
  silently assumed.
* **RDSTAT's "other thread running" bit** reflects the raw host `run` CSR
  bit for that thread (matching `STATUS.run0/run1`'s own semantics)
  rather than "run AND NOT halted".
* **CSR debug register reads (`T0_R0..R7`/`T1_R0..R7`)** are always live in
  this ISS, without gating on "thread not running" (HOST.md notes real
  hardware may restrict this to when the thread is halted, and reads 0 if
  a `DEBUG_REGS` build parameter is off) -- a deliberate simplification
  for a fast, always-inspectable golden model; RTL-accurate gating belongs
  in the cocotb tests against real hardware timing, not here.
* **CRC state survives a thread reset** (ARCH.md section 5: "CRC
  unaffected"), unlike every other per-thread peripheral state (armed
  samples, watcher, timed-output FIFO), which a `treset` pulse clears.
* **Manchester sub-bit timing** (`_ser_tick_timeline`) is computed from a
  frozen snapshot of the *current* bit's start time
  (`SerState.cur_bit_start`), not from the live `t_next` accumulator --
  `t_next` advances to the *next* boundary the instant the current one
  fires, so quarter/mid/three-quarter offsets computed from it after that
  point would describe the wrong (upcoming) bit period. This was a real
  bug caught during development (Manchester RX never advanced past 0
  received bits until fixed).

## 12. Expression grammar precedence

ISA.md lists the supported operators (`+ - * / << >> & | ^ ~ ()`) without
specifying precedence. `asm.py` uses standard C precedence (lowest to
highest: `|`, `^`, `&`, `<< >>`, `+ -`, `* /`, unary `- ~ +`), the most
common convention for a bit-manipulation-heavy assembly language and the
one that makes expressions like `W_EN|(W_HIGH<<5)|SCL` (from the
coordinator's example set) parse as most authors would expect without
parentheses. Integer division (`/`) truncates toward zero (not Python's
floor division), matching typical C/assembler expectations for negative
operands.

## Suspected firmware bug found while checking `fw/examples/`

Not part of this toolchain's own deliverables (`fw/examples/` was
explicitly out of scope to modify), but found while verifying every file
there assembles: **`fw/examples/i2c_master.s` fails to assemble.**
`.equ TMO, 50000` (a 1 ms clock-stretch timeout, presumably in cycles) is
used directly as an `ADDI` immediate at five call sites (lines 97, 116,
128, 149, 173: `addi r4, r3, TMO`). `ADDI`'s immediate is a signed 16-bit
field (max 32767, ISA.md section 3); 50000 does not fit, and the
assembler correctly rejects it ("fail loudly on out-of-range
immediates"). This is a genuine firmware issue, not an assembler
limitation -- a load-then-add (`li r6, TMO` / `add r4, r3, r6`) would fix
all five sites. Left unmodified per instructions; reported here and in
the final summary for the firmware author.
