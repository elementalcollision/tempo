/*
 * fastiss.c -- tools/tempo/iss.py's Machine in C, for lanes.fastiss.
 *
 * L independent lanes. Each is a Machine started as cosim.common.iss_machine
 * starts it (lanes/iss_vec.py VecISS.load) and driven by VecISS's per-lane
 * harness state machine: RUN (stimulus events applied before each cycle,
 * TIMEOUT at max_cycles), POST (post_cycles more cycles once every started
 * thread has halted), DONE. The lanes' coverage counters are VecISS's
 * (cov_retired[2 * mnemonic + thread], cov_blocked[mnemonic]) and a finished
 * lane reads out as lanes/readout.py's vector.
 *
 * This is a port, not a model: every unit below follows the iss.py code of
 * the same name statement by statement, in its evaluation order. lanes.fastiss
 * compares it at load time and in its tests with iss.py (every state field,
 * every cycle) and with VecISS (readout vectors, status, cycles, coverage).
 *
 * State lives in one buffer the caller owns (no heap; the only globals are
 * constant tables, the decode table among them, built once when the library
 * is loaded), laid out as
 *
 *     fi_hdr_t | int8_t state[L] | int64_t cycles[L] | lane_t lanes[L]
 *
 * with every part 64-byte aligned. The buffer holds no pointers, so it can be
 * copied and compared byte for byte; each lane's stimulus schedule stays in
 * the caller's memory and fi_step is given one address per lane. Every field
 * of a lane is an int64_t holding exactly the value of the Python int it
 * mirrors: TIME and the times copied from it are never masked, the -1
 * sentinels stay negative, flags are 0 or 1. Memory is 1024 uint32 words; a
 * byte address a is bits 8 * (a & 3) of word a >> 2, as iss.py's little-endian
 * bytearray, whatever the host's byte order.
 *
 * Every entry point checks the buffer's whole header (magic, ABI, layout,
 * post_cycles and max_cycles; it holds nothing else execution reads but the
 * coverage counters) and its arguments (pointers present and aligned for
 * their type, counts, lane numbers) and returns a negative FI_E* code rather
 * than touch memory it was not given. A lane's contents are the port's own:
 * only fi_load and fi_step write them (the wrapper's views of them are
 * read-only), and fi_step checks the fields that index memory (the
 * schedule's, the timed-output queue's count) before it steps a lane; the
 * rest of a lane is trusted. The counters the wrapper exposes writable
 * (cycles, coverage) wrap modulo 2**64 as VecISS's numpy int64 arrays do.
 *
 * Build: cc -O2 -shared -fPIC -ffp-contract=off -fvisibility=hidden (there is
 * no floating point). -DFI_MUTANT=k plants test fault k, for the tests that
 * show each check catches what it is meant to: 1 ADD computes SUB, 2 the
 * Manchester violation test is inverted, 3 WAITT is left out of the coverage
 * counters, 4 the readout swaps the LATE bits, 5 the post window is a cycle
 * short; 6 (a signed overflow) and 7 (a read past the schedule) show that the
 * UBSan and ASan builds stop on undefined behaviour and bad reads.
 */
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define EXPORT __attribute__((visibility("default")))

#define FI_ABI 1
#define FI_MAGIC UINT64_C(0x3153534954534146)   /* "FASTISS1" */
#define FI_MAX_LANES (INT64_C(1) << 22)

#define M32 INT64_C(0xFFFFFFFF)
#define MEM_WORDS 1024
#define TOQ_DEPTH 2          /* iss.py TOQ_DEPTH */
#define FIFO_DEPTH 4         /* iss.py HOST_FIFO_DEPTH */
#define LOG_MASK 0xFEFF      /* the logged pads: 0..7, 9..15 (cosim.common.PAD_PINS) */
#define DATA_WORD0 0x300     /* cosim.common.DATA_WORD0 */
#define DATA_WORDS 256
#define VLEN 284             /* lanes/readout.py VLEN */
#define STIM_PIN0 19         /* the packed schedule's pin base (lanes.stim.STIM_PINS[0]) */

#define SER_OP 0x1D
#define CRC_OP 0x1E
#define SYS_OP 0x1F

/* return codes */
enum { FI_OK = 0, FI_EARG = -1, FI_EBUF = -2, FI_ELANE = -3, FI_ESCHED = -4, FI_ECAP = -5 };

/* the lane states (lanes/iss_vec.py IDLE, RUN, POST, DONE, TIMEOUT) */
enum { IDLE = 0, RUN = 1, POST = 2, DONE = 3, TIMEOUT = 4 };

/* schedule formats (fi_load) */
enum { SCHED_NONE = 0, SCHED_PACKED = 1, SCHED_ROWS = 2 };

#if defined(FI_MUTANT)
static inline int mutant(int k) { return FI_MUTANT == k; }
#else
static inline int mutant(int k) { (void)k; return 0; }
#endif

/* ==========================================================================
 * Mnemonics and decode (tools/tempo/isa.py OPCODE_TABLE and decode;
 * lanes/iss_vec.py MNEMONICS and _build_decode_table)
 * ========================================================================== */

enum {
    NOP, ADD, SUB, AND, OR, XOR, SLL, SRL, SRA, SLT, SLTU, ROR, BREV, SEXT, BFE, ADDI, ANDI, ORI, XORI, SLLI,
    SRLI, SRAI, LUI, SLTI, SLTIU, RORI, BEQ, BNE, BLT, BGE, BLTU, BGEU, J, JAL, JR, JALR, DJNZ, BTO, BNTO, BBS,
    BBC, HALT, LW, SW, LB, SB, INP, INT, OUTP, OUTPB, OUTT, OUTTB, SETP, SETPT, CLRP, CLRPT, PINCFG, RDTIME,
    WAITT, WATCH, WAITE, WAITP, SCFG, SPER, SSTART, SOUT, SIN, SSTAT, SSTOP, CRCCFG, CRCINIT, CRCPOLY, CRCFEED,
    CRCRD, PUSH, PUSHNB, POP, POPNB, SIGSET, SIGCLR, WAITSIG, WAITSIGC, IRQ, RDSTAT, RDSTATC,
    N_DEFS,                                   /* the 85 of isa.OPCODE_TABLE, in its order */
    ILL_OP = N_DEFS, ILL_SER, ILL_CRC, ILL_SYS,
    NMN                                       /* 89: iss_vec.MNEMONICS */
};

typedef struct {
    const char *name;
    int8_t opcode, sub, f;                    /* sub, f: -1 for None (any: f matters only in the pairs
                                                 and as SER's unit; findings 25, 26) */
} mndef_t;

static const mndef_t MN_DEFS[NMN] = {
    {"NOP", 0x00, -1, -1}, {"ADD", 0x01, -1, -1}, {"SUB", 0x02, -1, -1}, {"AND", 0x03, -1, -1},
    {"OR", 0x04, -1, -1}, {"XOR", 0x05, -1, -1}, {"SLL", 0x06, -1, -1}, {"SRL", 0x07, -1, -1},
    {"SRA", 0x08, -1, -1}, {"SLT", 0x09, -1, -1}, {"SLTU", 0x0A, -1, -1}, {"ROR", 0x0B, -1, -1},
    {"BREV", 0x0C, -1, -1}, {"SEXT", 0x0D, -1, -1}, {"BFE", 0x0E, -1, -1}, {"ADDI", 0x10, -1, -1},
    {"ANDI", 0x11, -1, -1}, {"ORI", 0x12, -1, -1}, {"XORI", 0x13, -1, -1}, {"SLLI", 0x14, -1, -1},
    {"SRLI", 0x15, -1, -1}, {"SRAI", 0x16, -1, -1}, {"LUI", 0x17, -1, -1}, {"SLTI", 0x18, -1, -1},
    {"SLTIU", 0x19, -1, -1}, {"RORI", 0x1A, -1, -1}, {"BEQ", 0x20, -1, -1}, {"BNE", 0x21, -1, -1},
    {"BLT", 0x22, -1, -1}, {"BGE", 0x23, -1, -1}, {"BLTU", 0x24, -1, -1}, {"BGEU", 0x25, -1, -1},
    {"J", 0x26, -1, -1}, {"JAL", 0x27, -1, -1}, {"JR", 0x28, -1, -1}, {"JALR", 0x29, -1, -1},
    {"DJNZ", 0x2A, -1, -1}, {"BTO", 0x2B, -1, 0}, {"BNTO", 0x2B, -1, 1}, {"BBS", 0x2C, -1, -1},
    {"BBC", 0x2D, -1, -1}, {"HALT", 0x2E, -1, -1}, {"LW", 0x30, -1, -1}, {"SW", 0x31, -1, -1},
    {"LB", 0x32, -1, -1}, {"SB", 0x33, -1, -1}, {"INP", 0x34, -1, -1}, {"INT", 0x35, -1, -1},
    {"OUTP", 0x36, -1, 0}, {"OUTPB", 0x36, -1, 1}, {"OUTT", 0x37, -1, 0}, {"OUTTB", 0x37, -1, 1},
    {"SETP", 0x38, -1, 0}, {"SETPT", 0x38, -1, 1}, {"CLRP", 0x39, -1, 0}, {"CLRPT", 0x39, -1, 1},
    {"PINCFG", 0x3A, -1, -1}, {"RDTIME", 0x3B, -1, -1}, {"WAITT", 0x3C, -1, -1}, {"WATCH", 0x3D, -1, -1},
    {"WAITE", 0x3E, -1, -1}, {"WAITP", 0x3F, -1, -1}, {"SCFG", SER_OP, 0, -1}, {"SPER", SER_OP, 1, -1},
    {"SSTART", SER_OP, 2, -1}, {"SOUT", SER_OP, 3, -1}, {"SIN", SER_OP, 4, -1}, {"SSTAT", SER_OP, 5, -1},
    {"SSTOP", SER_OP, 6, -1}, {"CRCCFG", CRC_OP, 0, -1}, {"CRCINIT", CRC_OP, 1, -1}, {"CRCPOLY", CRC_OP, 2, -1},
    {"CRCFEED", CRC_OP, 3, -1}, {"CRCRD", CRC_OP, 4, -1}, {"PUSH", SYS_OP, 0, 0}, {"PUSHNB", SYS_OP, 0, 1},
    {"POP", SYS_OP, 1, 0}, {"POPNB", SYS_OP, 1, 1}, {"SIGSET", SYS_OP, 2, -1}, {"SIGCLR", SYS_OP, 3, -1},
    {"WAITSIG", SYS_OP, 4, 0}, {"WAITSIGC", SYS_OP, 4, 1}, {"IRQ", SYS_OP, 5, -1}, {"RDSTAT", SYS_OP, 6, 0},
    {"RDSTATC", SYS_OP, 6, 1},
    {"ILL_OP", -1, -1, -1}, {"ILL_SER", -1, -1, -1}, {"ILL_CRC", -1, -1, -1}, {"ILL_SYS", -1, -1, -1},
};

/* key = opcode << 4 | rt << 1 | f -> mnemonic id, by isa.decode's rules: a group opcode selects by
   sub (= rt); a def whose f is None matches either f, otherwise f must equal it; no match is the
   undefined path (ILL_OP for a plain opcode, ILL_<group> for a group opcode) */
static void build_decode(uint8_t dec[1024]) {
    for (int key = 0; key < 1024; key++) {
        int op = key >> 4, rt = (key >> 1) & 7, f = key & 1, id = -1;
        int group = op == SER_OP || op == CRC_OP || op == SYS_OP;
        for (int i = 0; i < N_DEFS && id < 0; i++) {
            const mndef_t *d = &MN_DEFS[i];
            if (d->opcode != op || (group && d->sub != rt))
                continue;
            if (d->f < 0 || d->f == f)
                id = i;
        }
        if (id < 0)
            id = op == SER_OP ? ILL_SER : op == CRC_OP ? ILL_CRC : op == SYS_OP ? ILL_SYS : ILL_OP;
        dec[key] = (uint8_t)id;
    }
}

static inline int decode_key(uint32_t w) { return (int)(((w >> 22) & 0x3F0u) | ((w >> 16) & 0xFu)); }

/* the decode table execute uses (and fi_decode_table returns for the checks): built when the library
   is loaded, never written after, so no buffer a caller hands in can change how a word decodes */
static uint8_t DEC[1024];
__attribute__((constructor)) static void init_decode(void) { build_decode(DEC); }

/* ==========================================================================
 * State (iss.py ThreadState, SerState, Machine; VecISS's harness fields)
 * ========================================================================== */

/* ThreadState's scalar fields in dataclass order (tid, regs, toq and w_cfg are kept apart) */
#define TH_SCALARS(X)                                                                                        \
    X(pc) X(ir) X(ir_valid) X(fetch_pending) X(mem_pending) X(data_pending) X(pend_addr) X(pend_is_load)     \
    X(pend_is_byte) X(pend_rd) X(pend_wdata) X(halted) X(haltcode) X(to_flag) X(late) X(run) X(step_arm)     \
    X(retired) X(int_armed) X(int_just_armed) X(int_t) X(int_ready) X(int_val) X(w_en) X(w_pin) X(w_cond)    \
    X(w_pending) X(w_evt_time) X(w_overrun) X(w_consume) X(w_disable) X(crc_l) X(crc_width) X(crc_poly)      \
    X(crc_refin)

/* SerState's scalar fields in dataclass order (idx and the Optional pend_cfg / pend_period /
   pend_start are kept apart; pend_stop is a plain flag) */
#define SER_SCALARS(X)                                                                                       \
    X(out_pin) X(in_pin) X(clk_pin) X(tx_en) X(rx_en) X(clk_src) X(clk_gen) X(cpol) X(cpha) X(msb_first)     \
    X(linecode) X(diff) X(idle) X(period) X(t0) X(t_next) X(frac) X(running) X(t_half) X(t_q1) X(t_q3)       \
    X(cur_bit_start) X(mid_done) X(rx_q1_done) X(rx_q3_done) X(rx_sample1) X(rx_sample2) X(tx_hold)          \
    X(tx_hold_nbits) X(tx_hold_valid) X(tx_cur_bit) X(tx_line_level) X(tx_started) X(tx_underrun)            \
    X(tx_last_active) X(rx_armed) X(rx_nbits) X(rx_shift) X(rx_count) X(rx_data) X(rx_valid) X(tx_hold_time) \
    X(rx_arm_time) X(rx_pop_time) X(rx_overrun) X(rx_prev_level) X(manch_viol) X(clk_prev) X(clk_level)      \
    X(pend_stop) X(tx_active) X(tx_done) X(tx_pos) X(tx_samp) X(tx_nbits_idx) X(tx_data) X(clk_cell_active)

#define DECL(name) int64_t name;

typedef struct {
    TH_SCALARS(DECL)
    int64_t regs[8];
    int64_t toq_n;                   /* the timed-output FIFO: toq_n entries of (t, val, mask, enqueue TIME) */
    int64_t toq[TOQ_DEPTH][4];
    int64_t w_cfg_v, w_cfg_en, w_cfg_pin, w_cfg_cond;   /* w_cfg: None, or (en, pin, cond) when w_cfg_v */
} th_t;

typedef struct {
    SER_SCALARS(DECL)
    int64_t pend_cfg_v, pend_cfg, pend_period_v, pend_period, pend_start_v, pend_start;   /* None: !_v */
} ser_t;

typedef struct {
    /* Machine */
    int64_t time, slot_phase, pout, dir, od;
    int64_t ext;                     /* _ext_drive as a word: bit i = pad i's external driver */
    int64_t sync0, sync1, pins_tick, pins_prev;
    int64_t prev_drive;              /* _prev_drive as a word (bits 0..7, 9..15) */
    int64_t pin_log_len;             /* len(pin_log) */
    uint64_t pin_hash;               /* lanes.events hash of the logged edges with TIME > time0 */
    int64_t pin_count;
    int64_t illegal, signals, host_flags, irq_mask, scratch, h2c_ovf;
    int64_t c2h[FIFO_DEPTH], c2h_head, c2h_n;     /* the host FIFOs as rings: head, count */
    int64_t h2c[FIFO_DEPTH], h2c_head, h2c_n;
    /* the harness (VecISS) */
    int64_t time0, threads_used, run_cycles, post_count;
    int64_t sched_fmt, sched_n, sched_ptr, horizon;
    th_t th[2];
    ser_t ser[2];
    uint32_t mem[MEM_WORDS];
} lane_t;

typedef struct {
    uint64_t magic;
    int64_t abi, L, post_cycles, max_cycles;
    int64_t size, off_state, off_cycles, off_lanes, lane_size;
    int64_t cov_retired[2 * NMN];    /* [mnemonic * 2 + thread]: completed attempts */
    int64_t cov_blocked[NMN];        /* attempts that did not complete, both threads */
} fi_hdr_t;

static inline int64_t align64(int64_t x) { return (x + 63) & ~INT64_C(63); }

/* a pointer a caller passed is misaligned for its type T (dereferencing it would be undefined) */
#define MISALIGNED(p, T) (((uintptr_t)(p) & (_Alignof(T) - 1)) != 0)

/* post_cycles and max_cycles in the ranges fi_init takes (FastISS's, and VecISS's in practice) */
static inline int cycles_ok(int64_t post_cycles, int64_t max_cycles) {
    return post_cycles >= 0 && post_cycles <= (INT64_C(1) << 31) && max_cycles >= 0 &&
           max_cycles <= (INT64_C(1) << 40);
}

/* the layout for L lanes: {size, off_state, off_cycles, off_lanes}; 0 when L is out of range */
static int layout(int64_t L, int64_t out[4]) {
    if (L < 1 || L > FI_MAX_LANES)
        return 0;
    int64_t off_state = align64((int64_t)sizeof(fi_hdr_t));
    int64_t off_cycles = align64(off_state + L);
    int64_t off_lanes = align64(off_cycles + 8 * L);
    out[0] = off_lanes + L * (int64_t)sizeof(lane_t);
    out[1] = off_state;
    out[2] = off_cycles;
    out[3] = off_lanes;
    return 1;
}

typedef struct {
    fi_hdr_t *h;
    int8_t *state;
    int64_t *cycles;
    lane_t *lanes;
} fi_t;

/* the buffer's parts, or 0 when its header is not a valid one of at most `size` bytes: every field
   but the coverage counters is checked */
static int open_buf(const void *cbuf, int64_t size, fi_t *F) {
    char *buf = (char *)(uintptr_t)cbuf;                  /* read-only callers only read through F */
    if (!buf || ((uintptr_t)buf & 7) || size < (int64_t)sizeof(fi_hdr_t))
        return 0;
    fi_hdr_t *h = (fi_hdr_t *)(void *)buf;
    int64_t lay[4];
    if (h->magic != FI_MAGIC || h->abi != FI_ABI || !layout(h->L, lay) || h->size != lay[0] ||
        h->off_state != lay[1] || h->off_cycles != lay[2] || h->off_lanes != lay[3] ||
        h->lane_size != (int64_t)sizeof(lane_t) || size < h->size || !cycles_ok(h->post_cycles, h->max_cycles))
        return 0;
    F->h = h;
    F->state = (int8_t *)(buf + h->off_state);
    F->cycles = (int64_t *)(void *)(buf + h->off_cycles);
    F->lanes = (lane_t *)(void *)(buf + h->off_lanes);
    return 1;
}

/* ==========================================================================
 * Helpers (iss.py _mask32, isa.sign_extend; Python int semantics)
 * ========================================================================== */

static inline int64_t sext(int64_t v, int bits) {          /* isa.sign_extend(v, bits), bits 1..32 */
    int64_t sb = INT64_C(1) << (bits - 1);
    return ((v & ((INT64_C(1) << bits) - 1)) ^ sb) - sb;
}
static inline int64_t s32(int64_t v) { return sext(v, 32); }

/* += 1 modulo 2**64 (numpy's int64 +=): the cycles and coverage counters are writable from outside */
static inline void inc(int64_t *p) { *p = (int64_t)((uint64_t)*p + 1); }

/* Python's floor >> of an int64 (C's >> of a negative value is implementation-defined) */
static inline int64_t sar(int64_t x, int s) { return x >= 0 ? x >> s : ~((~x) >> s); }

/* isa.sign_extend(now - t, 32) >= 0: "TIME has reached t", modulo 2**32 (half range) */
static inline int reached(int64_t now, int64_t t) {
    return (((uint64_t)now - (uint64_t)t) & UINT64_C(0x80000000)) == 0;
}

/* (v >> p) & 1 of a non-negative Python int, for any shift */
static inline int64_t bit_of(int64_t v, int64_t p) {
    return (p >= 0 && p < 63) ? (v >> p) & 1 : 0;
}

static inline int64_t R(const th_t *t, int64_t r) { return t->regs[r & 7]; }   /* ThreadState.read */
static inline void W(th_t *t, int64_t r, int64_t v) {                           /* ThreadState.write */
    r &= 7;
    if (r != 0)
        t->regs[r] = v & M32;
}

static inline uint64_t mix64(uint64_t x) {                /* lanes/events.py mix64 (splitmix64 finaliser) */
    x ^= x >> 30;
    x *= UINT64_C(0xBF58476D1CE4E5B9);
    x ^= x >> 27;
    x *= UINT64_C(0x94D049BB133111EB);
    x ^= x >> 31;
    return x;
}

static inline int64_t bit_reverse32(int64_t v) {           /* _bit_reverse32 */
    uint32_t x = (uint32_t)(v & M32);
    x = ((x >> 1) & 0x55555555u) | ((x & 0x55555555u) << 1);
    x = ((x >> 2) & 0x33333333u) | ((x & 0x33333333u) << 2);
    x = ((x >> 4) & 0x0F0F0F0Fu) | ((x & 0x0F0F0F0Fu) << 4);
    x = ((x >> 8) & 0x00FF00FFu) | ((x & 0x00FF00FFu) << 8);
    return (int64_t)((x >> 16) | (x << 16));
}

static inline int64_t mask_bits(int64_t width) {           /* (1 << width) - 1, width 0..32 */
    return (INT64_C(1) << width) - 1;
}

static inline int64_t add(int64_t a, int64_t b) {          /* ADD, before the mask */
    if (mutant(6)) {
        int64_t big = INT64_MAX - 1;
        return big + a + b;                               /* overflows for a + b >= 2: UBSan must stop */
    }
    return mutant(1) ? a - b : a + b;
}

/* ==========================================================================
 * Pins (iss.py _ser_override, _raw_pad_vector, pins_q, _apply_pout, irq_line)
 * ========================================================================== */

static inline int irq_line(const lane_t *L) {
    int64_t im = L->irq_mask;
    return ((L->host_flags & im & 0xFF) != 0) || (((im >> 8) & 1) && L->c2h_n > 0) ||
           (((im >> 9) & 1) && (L->th[0].halted || L->th[1].halted));
}

/* the combined {mask, val} of the pins the serializers claim: a unit claims out_pin (and
   out_pin + 1 with diff) while tx_en, clk_pin while clk_gen, running or not; within a unit the
   data pin wins over the clock pin, between units unit 1 wins */
static void ser_override(const lane_t *L, int64_t *mask_out, int64_t *val_out) {
    int64_t mask = 0, val = 0;
    for (int u = 0; u < 2; u++) {
        const ser_t *s = &L->ser[u];
        int64_t m = 0, v = 0;
        int64_t out = s->running ? s->tx_line_level : s->idle;
        int64_t clk = s->running ? s->clk_level : (s->cpol ? 1 : 0);
        if (s->clk_gen && s->clk_pin >= 0 && s->clk_pin < 16) {
            m |= INT64_C(1) << s->clk_pin;
            v = (v & ~(INT64_C(1) << s->clk_pin)) | (clk << s->clk_pin);
        }
        if (s->tx_en && s->diff && s->out_pin >= 0 && s->out_pin < 15) {
            m |= INT64_C(1) << (s->out_pin + 1);
            v = (v & ~(INT64_C(1) << (s->out_pin + 1))) | ((1 - out) << (s->out_pin + 1));
        }
        if (s->tx_en && s->out_pin >= 0 && s->out_pin < 16) {
            m |= INT64_C(1) << s->out_pin;
            v = (v & ~(INT64_C(1) << s->out_pin)) | (out << s->out_pin);
        }
        if (m == 0)
            continue;
        val = (val & ~m) | (v & m);
        mask |= m;
    }
    *mask_out = mask & 0xFFFF;
    *val_out = val & 0xFFFF;
}

/* the pad vector: bit 9 the IRQ line, uio 0..7 gated by DIR / open drain (overrides too),
   uo 10..15 always driven, ui 16..23 external */
static int64_t raw_pad_vector(const lane_t *L) {
    int64_t om, ov;
    ser_override(L, &om, &ov);
    int64_t drive = (L->pout & ~om) | (ov & om);          /* _pin_drive(i) for i < 16 */
    int64_t v = (int64_t)irq_line(L) << 9;
    for (int i = 0; i < 8; i++) {
        int64_t d = (drive >> i) & 1;
        int driving = ((L->od >> i) & 1) ? (d == 0) : (int)((L->dir >> i) & 1);
        v |= (driving ? d : ((L->ext >> i) & 1)) << i;
    }
    v |= drive & 0xFC00;
    v |= L->ext & 0xFF0000;
    return v;
}

static inline int64_t pins_q(const lane_t *L) { return (L->sync1 & 0xFF00FF) | (L->pout & 0xFF00); }

static inline void apply_pout(lane_t *L, int64_t mask, int64_t val) {   /* bits 8, 9 are ignored */
    int64_t eff = mask & ~INT64_C(0x300) & 0xFFFF;
    L->pout = (L->pout & ~eff & 0xFFFF) | (val & eff);
}

/* _log_output_changes: pins 0..7 then 9..15 (the hash order); an edge with TIME > time0 is
   folded into the lanes.events hash */
static void log_output_changes(lane_t *L, int64_t pad) {
    int64_t changed = (pad ^ L->prev_drive) & LOG_MASK;
    L->prev_drive = (L->prev_drive & ~(int64_t)LOG_MASK) | (pad & LOG_MASK);
    while (changed) {
        int pin = __builtin_ctzll((unsigned long long)changed);
        int64_t v = (pad >> pin) & 1;
        L->pin_log_len++;
        if (L->time > L->time0) {
            uint64_t code = (((uint64_t)L->time & UINT64_C(0xFFFFFFFF)) << 16) | ((uint64_t)pin << 8) | (uint64_t)v;
            L->pin_hash = mix64(L->pin_hash ^ code);
            L->pin_count++;
        }
        changed &= changed - 1;
    }
}

/* ==========================================================================
 * Timed outputs (iss.py _queue_timed, _fire_timed)
 * ========================================================================== */

static int queue_timed(lane_t *L, th_t *th, int64_t t, int64_t val, int64_t mask) {
    if (th->toq_n >= TOQ_DEPTH)
        return 0;
    if (reached(L->time, t))
        th->late = 1;
    int64_t *e = th->toq[th->toq_n++];
    e[0] = t & M32;
    e[1] = val & 0xFFFF;
    e[2] = mask & 0xFFFF;
    e[3] = L->time;
    return 1;
}

static void fire_timed(lane_t *L, th_t *th) {
    if (th->toq_n <= 0)
        return;
    const int64_t *e = th->toq[0];
    if (e[3] < L->time && reached(L->time, e[0])) {
        int64_t mask = e[2], val = e[1];
        for (int64_t i = 1; i < th->toq_n; i++)
            memcpy(th->toq[i - 1], th->toq[i], sizeof th->toq[0]);
        th->toq_n--;
        memset(th->toq[th->toq_n], 0, sizeof th->toq[0]);
        apply_pout(L, mask, val);
    }
}

/* ==========================================================================
 * Serializers (iss.py _ser_*)
 * ========================================================================== */

static void ser_latch_targets(ser_t *s, int64_t cell_start) {
    s->cur_bit_start = cell_start;
    s->t_half = (cell_start + (s->period >> 9)) & M32;
    s->t_q1 = (cell_start + (s->period >> 10)) & M32;
    s->t_q3 = (cell_start + ((3 * s->period) >> 10)) & M32;
}

static void ser_advance(ser_t *s) {                       /* the 24.8 accumulator step */
    int64_t combined = (s->t_next << 8) | s->frac;
    combined += s->period;
    s->t_next = (combined >> 8) & M32;
    s->frac = combined & 0xFF;
}

static inline int ser_hold_visible(const lane_t *L, const ser_t *s) {
    return s->tx_hold_valid && s->tx_hold_time < L->time;
}

static inline int rx_active(const lane_t *L, const ser_t *s) {
    return s->rx_armed && s->rx_arm_time < L->time;
}

/* _ser_rx_push_bit: the bit is written in place at index msb_first ? nbits-1-count : count (& 31, as
   Python's & 31 of a negative index), with the msb_first in force now; the register is cleared only by
   the arming SIN, and a completed word is the whole register (tempo_ser.v:249-251, finding 16). A word
   completing in the cycle a SIN popped the result register (rx_pop_time == TIME) finds it still full:
   dropped, overrun set (tempo_ser.v:468, finding 15). */
static void ser_rx_push_bit(const lane_t *L, ser_t *s, int64_t bit) {
    if (!s->rx_armed)
        return;
    int64_t widx = (s->msb_first ? (s->rx_nbits - 1 - s->rx_count) : s->rx_count) & 31;
    s->rx_shift = ((s->rx_shift & ~(INT64_C(1) << widx)) | ((bit & 1) << widx)) & M32;
    s->rx_count += 1;
    if (s->rx_count >= s->rx_nbits) {
        if (!s->rx_valid && s->rx_pop_time != L->time) {
            s->rx_data = s->rx_shift;
            s->rx_valid = 1;
        } else {
            s->rx_overrun = 1;
        }
        s->rx_count = 0;
    }
}

/* _ser_boundary_tx: a timeline boundary's transmit step on the word register of every mode (finding 20),
   not gated by tx_en (finding 19); position tx_pos goes out as bit msb_first ? nbits-1-pos : pos, the
   first bit through load_idx at the load (& 31 of a negative index is 31, as in Python; finding 16) */
static void ser_boundary_tx(const lane_t *L, ser_t *s) {
    int hold_vis = ser_hold_visible(L, s);
    int load = !s->tx_active && hold_vis;
    int64_t bit, will;
    if (load) {
        bit = (s->tx_hold >> ((uint64_t)(s->msb_first ? s->tx_hold_nbits - 1 : 0) & 31)) & 1;
        will = 1;
    } else {
        bit = (s->tx_data >> ((uint64_t)(s->msb_first ? s->tx_nbits_idx - s->tx_pos : s->tx_pos) & 31)) & 1;
        will = s->tx_active && !s->tx_done;
    }
    if (!s->tx_active && !hold_vis && s->tx_started)
        s->tx_underrun = 1;
    if (load) {
        s->tx_data = s->tx_hold;
        s->tx_nbits_idx = s->tx_hold_nbits - 1;
        s->tx_hold_valid = 0;
        s->tx_started = 1;
        s->tx_done = 0;
        s->tx_samp = 0;
        s->tx_active = s->tx_nbits_idx > 0;               /* a 1-bit word is sent by the load alone */
        s->tx_pos = s->tx_active ? 1 : 0;
    } else if (s->tx_active && !s->tx_done && s->tx_pos <= s->tx_nbits_idx) {
        if (s->tx_pos == s->tx_nbits_idx)
            s->tx_active = 0;                             /* its last bit goes out now */
        else
            s->tx_pos += 1;
    }
    s->tx_cur_bit = bit;
    s->tx_last_active = will;
    if (s->linecode == 1) {                               /* NRZI holds the line when no bit goes out */
        if (will && bit == 0)
            s->tx_line_level = 1 - s->tx_line_level;
    } else if (!will) {
        s->tx_line_level = s->idle;
    } else {
        s->tx_line_level = s->linecode == 2 ? 1 - bit : bit;
    }
}

static void ser_mid_tx(ser_t *s) {                        /* the Manchester second half-bit */
    if (!s->tx_last_active)
        s->tx_line_level = s->idle;
    else if (s->linecode == 2)
        s->tx_line_level = s->tx_cur_bit;
    else if (s->linecode == 3)
        s->tx_line_level = 1 - s->tx_cur_bit;
}

static void ser_boundary_rx_simple(const lane_t *L, ser_t *s) {
    int64_t level = bit_of(L->pins_tick, s->in_pin);
    s->rx_prev_level = level;
    ser_rx_push_bit(L, s, level);
}

static void ser_rx_manchester_finish(const lane_t *L, ser_t *s) {
    int viol = mutant(2) ? s->rx_sample1 != s->rx_sample2 : s->rx_sample1 == s->rx_sample2;
    if (viol)
        s->manch_viol = 1;
    ser_rx_push_bit(L, s, s->linecode == 2 ? s->rx_sample2 : 1 - s->rx_sample2);
}

/* _ser_tick_timeline: sub-events on exact equality of the unmasked TIME with the targets
   latched at the last boundary, then the boundary itself */
static void ser_tick_timeline(const lane_t *L, ser_t *s) {
    if (!s->running)
        return;
    int manchester = s->linecode == 2 || s->linecode == 3;
    int rx_on = rx_active(L, s);
    int manchester_rx = manchester && s->rx_en;
    if (manchester_rx && rx_on && L->time == s->t_q1)
        s->rx_sample1 = bit_of(L->pins_tick, s->in_pin);
    if (manchester && L->time == s->t_half)              /* not gated by tx_en (finding 19) */
        ser_mid_tx(s);
    if (manchester_rx && rx_on && L->time == s->t_q3) {
        s->rx_sample2 = bit_of(L->pins_tick, s->in_pin);
        ser_rx_manchester_finish(L, s);
    }
    if (reached(L->time, s->t_next)) {
        ser_latch_targets(s, s->t_next);
        ser_boundary_tx(L, s);
        if (rx_on && !manchester_rx)
            ser_boundary_rx_simple(L, s);
        ser_advance(s);
    }
}

/* _ser_tick_clocked: every update below uses only values computed from the pre-tick state */
static void ser_tick_clocked(const lane_t *L, ser_t *s, int master) {
    int lead, trail;
    if (master) {                                         /* _ser_master_events */
        trail = L->time == s->t_half;                     /* half_ev, before the boundary re-latches it */
        lead = 0;
        if (reached(L->time, s->t_next)) {
            lead = 1;
            ser_latch_targets(s, s->t_next);
            ser_advance(s);
        }
    } else {                                              /* clk_prev: the previous cycle's level */
        int64_t level = bit_of(L->pins_tick, s->clk_pin);
        int64_t cpol = s->cpol ? 1 : 0;
        lead = s->clk_prev == cpol && level != cpol;
        trail = s->clk_prev != cpol && level == cpol;
    }
    int drive_ev = s->cpha ? lead : trail;
    int samp_ev = s->cpha ? trail : lead;

    int hold_vis = ser_hold_visible(L, s);
    int load_idle = !s->tx_active && hold_vis;
    int load_chain = s->tx_active && s->tx_done && drive_ev && hold_vis;
    int go_idle = s->tx_active && s->tx_done && drive_ev && !hold_vis;
    int load_fire = load_idle || load_chain;
    int load_bypass = load_fire && !(load_idle && s->cpha);
    int adv_fire = drive_ev && s->tx_active && !s->tx_done && !load_fire && s->tx_pos <= s->tx_nbits_idx;

    int64_t cont_idx = s->msb_first ? (s->tx_nbits_idx - s->tx_pos) : s->tx_pos;
    int64_t load_idx = s->msb_first ? (s->tx_hold_nbits - 1) : 0;
    int64_t cont_bit = (s->tx_data >> ((uint64_t)cont_idx & 31)) & 1;     /* & 31 of -1 is 31, as in Python */
    int64_t load_bit = (s->tx_hold >> ((uint64_t)load_idx & 31)) & 1;
    int64_t active_bit = load_bypass ? load_bit : cont_bit;
    int tx_will_output = load_bypass || (s->tx_active && !s->tx_done && !go_idle);
    int rx_on = rx_active(L, s);
    /* a receive-only master's clock on the registered arm, rx_armed_q (tempo_ser.v:238, finding 21) */
    int clk_active = s->tx_en ? ((s->tx_active && !go_idle) || load_fire) : (s->rx_en && rx_on);
    int64_t pin_in = bit_of(L->pins_tick, s->in_pin);

    /* register updates */
    if (s->tx_active && !s->tx_done && samp_ev) {
        if (s->tx_samp == s->tx_nbits_idx)
            s->tx_done = 1;
        else
            s->tx_samp += 1;
    }
    if (go_idle) {
        s->tx_active = 0;
        s->tx_done = 0;
        s->tx_samp = 0;
    }
    if (load_fire) {
        s->tx_data = s->tx_hold;
        s->tx_nbits_idx = s->tx_hold_nbits - 1;
        s->tx_hold_valid = 0;
        s->tx_started = 1;
        s->tx_done = 0;
        s->tx_samp = 0;
        s->tx_active = 1;
        s->tx_pos = load_bypass ? 1 : 0;
    } else if (adv_fire) {
        s->tx_pos = (s->tx_pos + 1) & 31;                 /* 5 bits, as tx_pos_q (tempo_ser.v:78, finding 18) */
    }
    if (!master && go_idle)
        s->tx_underrun = 1;                               /* slave only: a master never underruns */
    if (drive_ev) {                                       /* tx_event of a clocked-like unit */
        s->tx_cur_bit = active_bit;
        s->tx_last_active = tx_will_output;
    }
    if (drive_ev || load_fire || go_idle)                 /* not gated by tx_en (finding 19) */
        s->tx_line_level = tx_will_output ? active_bit : s->idle;
    if (master) {
        int64_t cell_was_active = s->clk_cell_active;
        if (lead)
            s->clk_cell_active = clk_active;
        if (lead && clk_active)
            s->clk_level = s->cpol ? 0 : 1;
        else if (trail && cell_was_active)
            s->clk_level = s->cpol ? 1 : 0;
    }
    if (rx_on && samp_ev)
        ser_rx_push_bit(L, s, pin_in);
}

/* _ser_apply_pending: the cycle's SCFG / SPER / SSTART / SSTOP, after the unit's tick */
static void ser_apply_pending(ser_t *s) {
    if (s->pend_cfg_v) {
        int64_t v = s->pend_cfg;
        s->pend_cfg_v = 0;
        s->pend_cfg = 0;
        s->out_pin = v & 0x1F;
        s->in_pin = (v >> 5) & 0x1F;
        s->clk_pin = (v >> 10) & 0x1F;
        s->tx_en = (v >> 15) & 1;
        s->rx_en = (v >> 16) & 1;
        s->clk_src = (v >> 17) & 1;
        s->clk_gen = (v >> 18) & 1;
        s->cpol = (v >> 19) & 1;
        s->cpha = (v >> 20) & 1;
        s->msb_first = (v >> 21) & 1;
        s->linecode = (v >> 22) & 0x3;
        s->diff = (v >> 24) & 1;
        s->idle = (v >> 25) & 1;
    }
    if (s->pend_period_v) {
        s->period = s->pend_period;
        s->pend_period_v = 0;
        s->pend_period = 0;
    }
    if (s->pend_start_v) {
        s->t0 = s->pend_start;
        s->pend_start_v = 0;
        s->pend_start = 0;
        s->t_next = s->t0;
        ser_latch_targets(s, s->t0);
        s->frac = 0;
        s->running = 1;
        s->tx_line_level = s->idle;
        s->clk_level = s->cpol ? 1 : 0;
        s->tx_last_active = 0;      /* tempo_ser.v:281 (finding 20) */
        s->clk_cell_active = 0;
    } else if (s->pend_stop) {
        s->running = 0;
        s->tx_en = 0;
        s->rx_en = 0;
        s->clk_gen = 0;
        s->tx_hold_valid = 0;
        s->tx_started = 0;
        s->tx_underrun = 0;
        s->tx_line_level = s->idle;
        s->clk_level = s->cpol ? 1 : 0;
        s->tx_last_active = 0;      /* tempo_ser.v:269 */
        s->rx_armed = 0;
        s->rx_valid = 0;
        s->rx_overrun = 0;
        s->manch_viol = 0;
        s->tx_active = 0;
        s->tx_done = 0;
        s->tx_samp = 0;
        s->clk_cell_active = 0;
    }
    s->pend_stop = 0;
}

static void tick_serializers(lane_t *L) {
    for (int u = 0; u < 2; u++) {
        ser_t *s = &L->ser[u];
        if (s->running) {
            if (!s->clk_src && !s->clk_gen)
                ser_tick_timeline(L, s);
            else
                ser_tick_clocked(L, s, !s->clk_src);
        }
        /* clkpin_prev_q: every cycle, in every mode, running or not, with the clk_pin in force before this
           cycle's SCFG (tempo_ser.v:264, finding 22) */
        s->clk_prev = bit_of(L->pins_tick, s->clk_pin);
        if (s->pend_cfg_v | s->pend_period_v | s->pend_start_v | s->pend_stop)   /* else a no-op */
            ser_apply_pending(s);
    }
}

/* ==========================================================================
 * Watcher and INT capture (iss.py _tick_watcher, _tick_int)
 * ========================================================================== */

static void tick_watcher(lane_t *L, th_t *th) {
    if (!(th->w_en | th->w_cfg_v | th->w_consume | th->w_disable))
        return;                                           /* nothing would change */
    int64_t level = bit_of(L->pins_tick, th->w_pin);
    int64_t prev = bit_of(L->pins_prev, th->w_pin);
    int64_t cond = th->w_cond;
    int holds;
    if (cond == 0)
        holds = level == 0;
    else if (cond == 1)
        holds = level == 1;
    else if (cond == 2)
        holds = prev == 0 && level == 1;
    else
        holds = prev == 1 && level == 0;
    int event = th->w_en && holds;
    int was_pending = th->w_pending != 0;
    if (th->w_cfg_v) {
        th->w_pending = 0;
        th->w_overrun = 0;
    } else {
        if (th->w_consume)
            th->w_pending = 0;
        else if (event && !was_pending) {
            th->w_pending = 1;
            th->w_evt_time = L->time;
        }
        if (event && was_pending && cond >= 2)
            th->w_overrun = 1;
    }
    if (th->w_cfg_v) {
        th->w_en = th->w_cfg_en;
        th->w_pin = th->w_cfg_pin;
        th->w_cond = th->w_cfg_cond;
        th->w_cfg_v = th->w_cfg_en = th->w_cfg_pin = th->w_cfg_cond = 0;
    } else if (th->w_disable) {
        th->w_en = 0;
    }
    th->w_consume = 0;
    th->w_disable = 0;
}

static void tick_int(lane_t *L, th_t *th) {
    if (th->int_just_armed) {
        th->int_just_armed = 0;
        return;                                           /* never captures on the arming cycle */
    }
    if (th->int_armed && !th->int_ready && reached(L->time, th->int_t)) {
        th->int_val = L->pins_tick;
        th->int_ready = 1;
        th->int_armed = 0;
    }
}

/* ==========================================================================
 * Issue and execute (iss.py _issue, _execute and the handlers)
 * ========================================================================== */

static void issue(th_t *th) {
    if (th->mem_pending) {
        th->data_pending = 1;
        th->mem_pending = 0;
        return;
    }
    if ((th->run || th->step_arm) && !th->halted && !th->ir_valid)
        th->fetch_pending = 1;
}

static inline int64_t crc_value(const th_t *th) {
    return th->crc_width >= 32 ? th->crc_l : (th->crc_l >> (32 - th->crc_width));
}

static inline int64_t crc_align(const th_t *th, int64_t v) {    /* left-align v to the CRC width */
    return th->crc_width >= 32 ? (v & M32) : ((v & mask_bits(th->crc_width)) << (32 - th->crc_width));
}

/* _wait_attempt (WAITE, and WAITP after its first attempt): rs FIELD 0 never times out */
static int wait_attempt(const lane_t *L, th_t *th, int64_t rd, int64_t rs_field, int one_shot) {
    int timeout = rs_field != 0 && reached(L->time, R(th, rs_field));
    if (!(th->w_pending || timeout))
        return 0;
    W(th, rd, th->w_pending ? th->w_evt_time : L->time);     /* the event wins over the timeout */
    th->to_flag = th->w_pending ? 0 : 1;
    th->w_consume = 1;
    th->w_disable = one_shot;
    return 1;
}

static int64_t ser_status(const ser_t *s) {                    /* SSTAT, every mode (finding 20) */
    int64_t busy = s->tx_active != 0;
    int64_t left = s->tx_active ? (s->tx_nbits_idx - s->tx_pos + 1) : 0;
    int64_t rx_left = 0;
    if (s->rx_armed)
        rx_left = s->rx_nbits - s->rx_count > 0 ? s->rx_nbits - s->rx_count : 0;
    return (s->rx_valid ? 1 : 0) | ((int64_t)(s->rx_overrun ? 1 : 0) << 1) | (busy << 2) |
           ((int64_t)(s->tx_hold_valid ? 1 : 0) << 3) | ((int64_t)(s->running ? 1 : 0) << 4) |
           ((int64_t)(s->tx_underrun ? 1 : 0) << 5) | ((int64_t)(s->manch_viol ? 1 : 0) << 6) |
           ((left & 0xFF) << 8) | ((rx_left & 0xFF) << 16);
}

static int64_t rd_status(const lane_t *L, const th_t *th, int tid) {   /* RDSTAT / RDSTATC */
    const th_t *other = &L->th[1 - tid];
    int64_t c2h = L->c2h_n < 4 ? L->c2h_n : 4, h2c = L->h2c_n < 4 ? L->h2c_n : 4;
    int64_t toq = th->toq_n < 2 ? th->toq_n : 2;
    int64_t val = (tid & 1) | (th->to_flag << 1) | ((int64_t)(th->late ? 1 : 0) << 2) |
                  ((int64_t)(th->w_pending ? 1 : 0) << 3) | ((int64_t)(th->w_overrun ? 1 : 0) << 4) |
                  ((c2h & 0x7) << 5) | ((h2c & 0x7) << 8) |
                  ((int64_t)((other->run && !other->halted) ? 1 : 0) << 11) | ((L->signals & 0xFF) << 12) |
                  ((toq & 0x3) << 20);
    return val & M32;
}

static void crc_feed(th_t *th, int64_t rs_val, int64_t n) {    /* CRCFEED */
    int64_t poly_l = th->crc_poly;                  /* left-aligned when written (finding 25) */
    n = n < 1 ? 1 : n > 8 ? 8 : n;                  /* imm[3:0] clamped 0 -> 1, 9..15 -> 8 (finding 25) */
    for (int64_t k = 0; k < n; k++) {
        int64_t i = th->crc_refin ? k : n - 1 - k;
        int64_t bit = bit_of(rs_val, i);
        int64_t msb = (th->crc_l >> 31) & 1;
        int64_t fb = msb ^ bit;
        th->crc_l = (th->crc_l << 1) & M32;
        if (fb)
            th->crc_l ^= poly_l;
    }
}

/* the data slot of LW / LB / SW / SB: no instruction executes this turn */
static void data_phase(lane_t *L, th_t *th) {
    th->data_pending = 0;
    int64_t a = th->pend_addr & 0xFFF;
    uint32_t *word = &L->mem[a >> 2];
    if (th->pend_is_load) {
        int64_t w = *word;
        W(th, th->pend_rd, th->pend_is_byte ? (w >> (8 * (a & 3))) & 0xFF : w);
    } else if (th->pend_is_byte) {
        int sh = 8 * (int)(a & 3);
        *word = (*word & ~(UINT32_C(0xFF) << sh)) | ((uint32_t)(th->pend_wdata & 0xFF) << sh);
    } else {
        *word = (uint32_t)(th->pend_wdata & M32);
    }
}

static void execute(fi_hdr_t *H, lane_t *L, int tid) {
    th_t *th = &L->th[tid];
    if (th->data_pending) {
        data_phase(L, th);
        return;
    }
    uint32_t instr;
    int first;
    if (th->fetch_pending) {
        instr = L->mem[th->pc & 0x3FF];                  /* read at execute time (self-modifying code) */
        th->fetch_pending = 0;
        first = 1;
    } else if (th->ir_valid) {
        instr = (uint32_t)(th->ir & M32);
        first = 0;
    } else {
        return;                                           /* idle turn */
    }

    int mn = DEC[decode_key(instr)];
    const int64_t w = instr;
    const int64_t rd = (w >> 23) & 7, rs = (w >> 20) & 7, rt = (w >> 17) & 7, f = (w >> 16) & 1;
    const int64_t imm = w & 0xFFFF, simm = sext(imm, 16);
    const int64_t a = R(th, rs), b = R(th, rt);
    const int64_t pc = th->pc;
    int64_t npc = (pc + 1) & 0x3FF;
    const int64_t rel = (pc + 1 + simm) & 0x3FF;          /* a taken relative branch */
    ser_t *s = &L->ser[f];                                /* SER ops: f is the unit */
    const int64_t crc_before = crc_value(th) & M32;       /* the CRC unit's u_rd: the value before the op */
    int done = 1;

    switch (mn) {
    /* ---- ALU */
    case NOP: break;
    case ADD: W(th, rd, add(a, b)); break;
    case SUB: W(th, rd, a - b); break;
    case AND: W(th, rd, a & b); break;
    case OR: W(th, rd, a | b); break;
    case XOR: W(th, rd, a ^ b); break;
    case SLL: W(th, rd, (int64_t)((uint64_t)a << (b & 0x1F))); break;
    case SRL: W(th, rd, a >> (b & 0x1F)); break;
    case SRA: W(th, rd, sar(s32(a), (int)(b & 0x1F))); break;
    case SLT: W(th, rd, s32(a) < s32(b)); break;
    case SLTU: W(th, rd, a < b); break;
    case ROR: {                                           /* a << 32 when the amount is 0: masked away */
        int64_t sh = b & 0x1F;
        W(th, rd, (int64_t)(((uint64_t)a >> sh) | ((uint64_t)a << (32 - sh))));
        break;
    }
    case BREV: W(th, rd, bit_reverse32(a)); break;
    case SEXT: {
        int64_t width = (imm & 0x1F) + 1;
        W(th, rd, sext(a & mask_bits(width), (int)width));
        break;
    }
    case BFE: W(th, rd, (a >> (imm & 0x1F)) & mask_bits(((imm >> 5) & 0x1F) + 1)); break;
    case ADDI: W(th, rd, a + simm); break;
    case ANDI: W(th, rd, a & imm); break;
    case ORI: W(th, rd, a | imm); break;
    case XORI: W(th, rd, a ^ imm); break;
    case SLLI: W(th, rd, (int64_t)((uint64_t)a << (imm & 0x1F))); break;
    case SRLI: W(th, rd, a >> (imm & 0x1F)); break;
    case SRAI: W(th, rd, sar(s32(a), (int)(imm & 0x1F))); break;
    case LUI: W(th, rd, imm << 16); break;
    case SLTI: W(th, rd, s32(a) < simm); break;
    case SLTIU: W(th, rd, a < (simm & M32)); break;      /* sign-extended, compared unsigned */
    case RORI: {
        int64_t sh = imm & 0x1F;
        W(th, rd, (int64_t)(((uint64_t)a >> sh) | ((uint64_t)a << (32 - sh))));
        break;
    }

    /* ---- branches */
    case BEQ: if (a == b) npc = rel; break;
    case BNE: if (a != b) npc = rel; break;
    case BLT: if (s32(a) < s32(b)) npc = rel; break;
    case BGE: if (s32(a) >= s32(b)) npc = rel; break;
    case BLTU: if (a < b) npc = rel; break;
    case BGEU: if (a >= b) npc = rel; break;
    case J: npc = imm & 0x3FF; break;
    case JAL: W(th, rd, (pc + 1) & 0x3FF); npc = imm & 0x3FF; break;
    case JR: npc = a & 0x3FF; break;
    case JALR: {                                          /* the target is read before rd is written */
        int64_t target = a & 0x3FF;
        W(th, rd, (pc + 1) & 0x3FF);
        npc = target;
        break;
    }
    case DJNZ: {                                          /* r0: 0 - 1 != 0, so it always branches */
        int64_t v = (R(th, rd) - 1) & M32;
        W(th, rd, v);
        if (v != 0)
            npc = rel;
        break;
    }
    case BTO: if (th->to_flag == 1) npc = rel; break;
    case BNTO: if (th->to_flag == 0) npc = rel; break;
    case BBS:
    case BBC: {
        int64_t bit = (a >> (imm & 0x1F)) & 1;
        if (bit == (mn == BBS ? 1 : 0))
            npc = (pc + 1 + sext((imm >> 5) & 0x7FF, 11)) & 0x3FF;
        break;
    }
    case HALT: th->halted = 1; th->haltcode = imm & 0xFF; break;

    /* ---- memory: the first slot (retired now); the data slot is the next execute turn */
    case LW:
    case LB:
    case SW:
    case SB: {
        int is_byte = mn == LB || mn == SB;
        int64_t addr = ((a + simm) & M32) & 0xFFF;
        th->mem_pending = 1;
        th->pend_is_load = mn == LW || mn == LB;
        th->pend_is_byte = is_byte;
        th->pend_addr = is_byte ? addr : (addr & ~INT64_C(3));
        if (th->pend_is_load)
            th->pend_rd = rd;
        else
            th->pend_wdata = b;
        break;
    }

    /* ---- pins and time */
    case INP: W(th, rd, pins_q(L)); break;
    case INT:
        if (first) {                                      /* arms, and always blocks */
            th->int_t = a;
            th->int_ready = 0;
            th->int_armed = 1;
            th->int_just_armed = 1;
            if (reached(L->time, th->int_t))
                th->late = 1;
            done = 0;
        } else if (th->int_ready) {
            W(th, rd, th->int_val);
            th->int_ready = 0;
        } else {
            done = 0;
        }
        break;
    case OUTP: apply_pout(L, imm, a); break;
    case OUTPB: apply_pout(L, imm, (a & 1) ? 0xFFFF : 0); break;
    case OUTT: done = queue_timed(L, th, b, a, imm); break;
    case OUTTB: done = queue_timed(L, th, b, (a & 1) ? 0xFFFF : 0, imm); break;
    case SETP: apply_pout(L, imm, 0xFFFF); break;
    case SETPT: done = queue_timed(L, th, b, 0xFFFF, imm); break;
    case CLRP: apply_pout(L, imm, 0); break;
    case CLRPT: done = queue_timed(L, th, b, 0, imm); break;
    case PINCFG: L->dir = a & 0xFF; L->od = (a >> 8) & 0xFF; break;
    case RDTIME: W(th, rd, L->time); break;
    case WAITT: done = reached(L->time, (a + simm) & M32); break;
    case WATCH:
        th->w_cfg_v = 1;
        th->w_cfg_en = (imm >> 7) & 1;
        th->w_cfg_pin = imm & 0x1F;
        th->w_cfg_cond = (imm >> 5) & 0x3;
        break;
    case WAITE: done = wait_attempt(L, th, rd, rs, 0); break;
    case WAITP:
        if (first) {                                      /* installs the config, and always blocks */
            th->w_cfg_v = 1;
            th->w_cfg_en = 1;
            th->w_cfg_pin = imm & 0x1F;
            th->w_cfg_cond = (imm >> 5) & 0x3;
            done = 0;
        } else {
            done = wait_attempt(L, th, rd, rs, 1);
        }
        break;

    /* ---- serializers: register writes applied at the end of the cycle's serializer tick */
    case SCFG: s->pend_cfg_v = 1; s->pend_cfg = a & M32; break;
    case SPER: s->pend_period_v = 1; s->pend_period = a & M32; break;
    case SSTART: s->pend_start_v = 1; s->pend_start = a & M32; break;
    case SOUT:
        if (s->tx_hold_valid) {
            done = 0;
        } else {
            s->tx_hold = a & M32;
            s->tx_hold_nbits = (imm & 0x1F) + 1;
            s->tx_hold_valid = 1;
            s->tx_hold_time = L->time;
        }
        break;
    case SIN:
        if (first && !s->rx_armed) {                      /* a retry never re-arms */
            s->rx_armed = 1;
            s->rx_arm_time = L->time;
            s->rx_nbits = (imm & 0x1F) + 1;
            s->rx_shift = 0;
            s->rx_count = 0;
        }
        if (s->rx_valid) {
            W(th, rd, s->rx_data);
            s->rx_valid = 0;
            s->rx_pop_time = L->time;                     /* finding 15: the register is full until the edge */
        } else {
            done = 0;
        }
        break;
    case SSTAT: W(th, rd, ser_status(s)); break;
    case SSTOP: s->pend_stop = 1; break;

    /* ---- CRC, one engine per thread, the value and the polynomial kept left-aligned */
    case CRCCFG: th->crc_width = (a & 0x1F) + 1; th->crc_refin = (a >> 8) & 1; break;
    case CRCINIT: th->crc_l = crc_align(th, a); break;
    case CRCPOLY: th->crc_poly = crc_align(th, a); break;   /* aligned now, as poly_l (finding 25) */
    case CRCFEED: crc_feed(th, a, imm & 0xF); break;
    case CRCRD: W(th, rd, crc_value(th) & M32); break;

    /* ---- host FIFOs, signals, flags */
    case PUSH:
    case PUSHNB:
        if (L->c2h_n >= FIFO_DEPTH) {
            if (mn == PUSHNB)
                th->to_flag = 1;                          /* the word is dropped */
            else
                done = 0;
        } else {
            L->c2h[(L->c2h_head + L->c2h_n) & 3] = a & M32;
            L->c2h_n++;
            if (mn == PUSHNB)
                th->to_flag = 0;
        }
        break;
    case POP:
    case POPNB:
        if (L->h2c_n <= 0) {
            if (mn == POPNB) {
                th->to_flag = 1;
                W(th, rd, 0);
            } else {
                done = 0;
            }
        } else {
            int64_t v = L->h2c[L->h2c_head & 3];
            L->h2c_head = (L->h2c_head + 1) & 3;
            L->h2c_n--;
            W(th, rd, v);
            if (mn == POPNB)
                th->to_flag = 0;
        }
        break;
    case SIGSET: L->signals = (L->signals | (imm & 0xFF)) & 0xFF; break;
    case SIGCLR: L->signals = (L->signals & ~(imm & 0xFF)) & 0xFF; break;
    case WAITSIG:
    case WAITSIGC: {
        int64_t mask = imm & 0xFF;
        if (L->signals & mask) {
            if (mn == WAITSIGC)
                L->signals &= ~mask & 0xFF;
        } else {
            done = 0;
        }
        break;
    }
    case IRQ: L->host_flags = (L->host_flags | (imm & 0xFF)) & 0xFF; break;
    case RDSTAT:
    case RDSTATC:
        W(th, rd, rd_status(L, th, tid));                 /* composed before RDSTATC clears LATE */
        if (mn == RDSTATC)
            th->late = 0;
        break;

    /* ---- undefined encodings: an opcode sets the sticky illegal; a group's sub-opcode has no
       effect but its unit's read data in rd (below) */
    case ILL_OP: L->illegal = 1; break;
    case ILL_SER:
    case ILL_CRC:
    case ILL_SYS: break;
    default: break;                                       /* unreachable: DEC holds ids < NMN */
    }

    /* ---- u_rd (iss.py _execute, UNIT_OPS_WITHOUT_RD): a unit op without a destination of its own
       writes its unit's read data to the rd field when it completes, 0 from TIO, SER and SYS, the
       thread's CRC value before the op from CRC (finding 26); the operands were read above */
    if (done) {
        switch (mn) {
        case OUTP: case OUTPB: case OUTT: case OUTTB: case SETP: case SETPT: case CLRP: case CLRPT:
        case PINCFG: case WAITT: case WATCH:
        case SCFG: case SPER: case SSTART: case SOUT: case SSTOP: case ILL_SER:
        case PUSH: case PUSHNB: case SIGSET: case SIGCLR: case WAITSIG: case WAITSIGC: case IRQ: case ILL_SYS:
            W(th, rd, 0);
            break;
        case CRCCFG: case CRCINIT: case CRCPOLY: case CRCFEED: case ILL_CRC:
            W(th, rd, crc_before);
            break;
        default:
            break;
        }
    }

    if (done) {
        th->ir_valid = 0;
        th->pc = npc;
        th->retired += 1;
        th->step_arm = 0;
        if (!(mutant(3) && mn == WAITT))
            inc(&H->cov_retired[mn * 2 + tid]);
    } else {
        th->ir = w;
        th->ir_valid = 1;
        if (!(mutant(3) && mn == WAITT))
            inc(&H->cov_blocked[mn]);
    }
}

/* ==========================================================================
 * One cycle (iss.py step_cycle, _tick_peripherals)
 * ========================================================================== */

static void step_cycle(fi_hdr_t *H, lane_t *L) {
    int64_t pad = raw_pad_vector(L);        /* the output registers as they stood at the start of the cycle */
    L->pins_tick = pins_q(L);
    int issuer = (int)((L->time + L->slot_phase) & 1);
    issue(&L->th[issuer]);
    execute(H, L, 1 - issuer);
    /* _tick_peripherals */
    fire_timed(L, &L->th[0]);               /* thread order: thread 1 wins overlapping mask bits */
    fire_timed(L, &L->th[1]);
    tick_serializers(L);
    log_output_changes(L, pad);
    for (int t = 0; t < 2; t++) {
        tick_watcher(L, &L->th[t]);
        if (L->th[t].int_armed | L->th[t].int_just_armed)
            tick_int(L, &L->th[t]);
    }
    L->pins_prev = L->pins_tick;
    L->sync1 = L->sync0;
    L->sync0 = pad;
    L->time += 1;
}

/* ==========================================================================
 * The harness (VecISS.load, _step_once, _apply_schedule)
 * ========================================================================== */

/* apply every due stimulus event (t <= TIME) in schedule order; an event past the lane's horizon
   (t > (time0 & M32) + max_cycles) is not there (VecISS drops them when it attaches the schedule) */
static void apply_schedule(lane_t *L, const void *sched) {
    if (mutant(7) && L->sched_n > 0) {                    /* one byte past the schedule: ASan must stop */
        int64_t end = L->sched_n * (L->sched_fmt == SCHED_PACKED ? 4 : 8);
        volatile unsigned char past = ((const unsigned char *)sched)[end];
        (void)past;
    }
    while (L->sched_ptr < L->sched_n) {
        int64_t t, pin, level;
        if (L->sched_fmt == SCHED_PACKED) {               /* t << 4 | (pin - 19) << 1 | level */
            uint32_t e = ((const uint32_t *)sched)[L->sched_ptr];
            t = (int64_t)(e >> 4);
            pin = STIM_PIN0 + (int64_t)((e >> 1) & 7);
            level = e & 1;
        } else {                                          /* t << 8 | pin << 1 | level, t >= 0 */
            int64_t e = ((const int64_t *)sched)[L->sched_ptr];
            t = e >> 8;
            pin = (e >> 1) & 0x1F;
            level = e & 1;
        }
        if (t > L->horizon) {
            L->sched_ptr++;
            continue;
        }
        if (t > L->time)
            break;
        if (level)
            L->ext |= INT64_C(1) << pin;
        else
            L->ext &= ~(INT64_C(1) << pin);
        L->sched_ptr++;
    }
}

/* up to n rounds of VecISS._step_once's per-lane state machine -> the cycles stepped */
static int64_t step_lane(fi_hdr_t *H, lane_t *L, int8_t *state, int64_t *cycles, const void *sched, int64_t n) {
    int64_t k;
    for (k = 0; k < n; k++) {
        if (*state == RUN) {
            if ((L->th[0].halted || !L->th[0].run) && (L->th[1].halted || !L->th[1].run)) {
                *state = H->post_cycles > 0 ? POST : DONE;
                L->post_count = 0;
            } else if (L->run_cycles >= H->max_cycles) {
                *state = TIMEOUT;
            }
        }
        if (*state == RUN) {
            apply_schedule(L, sched);
            L->run_cycles++;
            step_cycle(H, L);
            inc(cycles);
        } else if (*state == POST) {
            step_cycle(H, L);
            inc(cycles);
            L->post_count++;
            if (L->post_count >= H->post_cycles - (mutant(5) ? 1 : 0))
                *state = DONE;
        } else {
            break;
        }
    }
    return k;
}

/* Machine() (iss.py __init__, ThreadState and SerState defaults; the serializer configuration
   all 0, msb_first included, as the RTL's cfg_q: finding 24) */
static void reset_lane(lane_t *L) {
    memset(L, 0, sizeof *L);
    L->ext = 0xFFFFFF;                                    /* weak pull-ups */
    for (int t = 0; t < 2; t++)
        L->th[t].crc_width = 32;
    L->th[1].pc = 0x200;
    for (int u = 0; u < 2; u++) {
        L->ser[u].tx_hold_time = -1;
        L->ser[u].rx_arm_time = -1;
        L->ser[u].rx_pop_time = -1;
    }
}

/* ==========================================================================
 * Exports
 * ========================================================================== */

EXPORT int32_t fi_abi(void) { return FI_ABI; }
EXPORT int32_t fi_nmn(void) { return NMN; }
EXPORT int32_t fi_vlen(void) { return VLEN; }

/* the mnemonic id's name and isa.OPCODE_TABLE entry (sub, f: -1 for None); NULL past the end */
EXPORT const char *fi_mnemonic(int32_t id, int32_t *opcode, int32_t *sub, int32_t *f) {
    if (id < 0 || id >= NMN || MISALIGNED(opcode, int32_t) || MISALIGNED(sub, int32_t) || MISALIGNED(f, int32_t))
        return NULL;
    if (opcode)
        *opcode = MN_DEFS[id].opcode;
    if (sub)
        *sub = MN_DEFS[id].sub;
    if (f)
        *f = MN_DEFS[id].f;
    return MN_DEFS[id].name;
}

EXPORT void fi_decode_table(uint8_t *out) {
    if (out)
        memcpy(out, DEC, sizeof DEC);
}

/* sizes and offsets the wrapper builds its views from: see the names */
static const char *const LAYOUT_NAMES[] = {
    "size", "off_state", "off_cycles", "off_lanes", "lane_size", "hdr.cov_retired", "hdr.cov_blocked",
    "lane.time", "lane.time0", "lane.threads_used", "lane.run_cycles", "lane.post_count", "lane.sched_ptr",
    "lane.sched_n", "lane.mem", "lane.th", "lane.ser", "th_size", "ser_size",
};
#define N_LAYOUT ((int32_t)(sizeof LAYOUT_NAMES / sizeof LAYOUT_NAMES[0]))

EXPORT const char *fi_layout_name(int32_t i) { return (i >= 0 && i < N_LAYOUT) ? LAYOUT_NAMES[i] : NULL; }

EXPORT int32_t fi_layout(int64_t L, int64_t *out, int32_t cap) {
    int64_t lay[4];
    if (!out || MISALIGNED(out, int64_t) || cap < N_LAYOUT || !layout(L, lay))
        return FI_EARG;
    int64_t v[] = {
        lay[0], lay[1], lay[2], lay[3], (int64_t)sizeof(lane_t),
        (int64_t)offsetof(fi_hdr_t, cov_retired), (int64_t)offsetof(fi_hdr_t, cov_blocked),
        (int64_t)offsetof(lane_t, time), (int64_t)offsetof(lane_t, time0), (int64_t)offsetof(lane_t, threads_used),
        (int64_t)offsetof(lane_t, run_cycles), (int64_t)offsetof(lane_t, post_count),
        (int64_t)offsetof(lane_t, sched_ptr), (int64_t)offsetof(lane_t, sched_n), (int64_t)offsetof(lane_t, mem),
        (int64_t)offsetof(lane_t, th), (int64_t)offsetof(lane_t, ser), (int64_t)sizeof(th_t), (int64_t)sizeof(ser_t),
    };
    _Static_assert(sizeof v / sizeof v[0] == sizeof LAYOUT_NAMES / sizeof LAYOUT_NAMES[0], "layout table");
    memcpy(out, v, sizeof v);
    return N_LAYOUT;
}

EXPORT int64_t fi_state_size(int64_t L) {
    int64_t lay[4];
    return layout(L, lay) ? lay[0] : FI_EARG;
}

/* a new state for L lanes, every lane IDLE; post_cycles and max_cycles as VecISS's */
EXPORT int32_t fi_init(void *buf, int64_t size, int64_t L, int64_t post_cycles, int64_t max_cycles) {
    int64_t lay[4];
    if (!buf || ((uintptr_t)buf & 63) || !layout(L, lay) || size < lay[0])
        return FI_EARG;
    if (!cycles_ok(post_cycles, max_cycles))
        return FI_EARG;
    memset(buf, 0, (size_t)lay[0]);
    fi_hdr_t *h = (fi_hdr_t *)buf;
    h->magic = FI_MAGIC;
    h->abi = FI_ABI;
    h->L = L;
    h->post_cycles = post_cycles;
    h->max_cycles = max_cycles;
    h->size = lay[0];
    h->off_state = lay[1];
    h->off_cycles = lay[2];
    h->off_lanes = lay[3];
    h->lane_size = (int64_t)sizeof(lane_t);
    return FI_OK;
}

/* VecISS.load: reset the lane to Machine() and start it as cosim.common.iss_machine does:
   the image (wrapped at 1024 words), irq_mask, the pad baseline, the H2C words, run for the
   started threads, TIME = time0 & M32 with thread 0 issuing on it, and the pad synchronizers and
   pins_prev settled to the pads (align_start, finding 17). words and h2c are already
   32-bit, irq_mask already & 0x3FF. The schedule (nsched events in format sched_fmt) is
   passed to fi_step by address. */
EXPORT int32_t fi_load(void *buf, int64_t size, int64_t lane, const uint32_t *words, int64_t nwords,
                       const uint32_t *h2c, int64_t nh2c, int64_t time0, int64_t threads, int64_t irq_mask,
                       int64_t sched_fmt, int64_t nsched) {
    fi_t F;
    if (!open_buf(buf, size, &F))
        return FI_EBUF;
    if (lane < 0 || lane >= F.h->L)
        return FI_ELANE;
    if (nwords < 0 || (nwords > 0 && (!words || MISALIGNED(words, uint32_t))) || nh2c < 0 || nh2c > FIFO_DEPTH ||
        (nh2c > 0 && (!h2c || MISALIGNED(h2c, uint32_t))) ||
        irq_mask < 0 || irq_mask > 0x3FF || sched_fmt < SCHED_NONE || sched_fmt > SCHED_ROWS || nsched < 0 ||
        (sched_fmt == SCHED_NONE && nsched != 0))
        return FI_EARG;
    lane_t *L = &F.lanes[lane];
    reset_lane(L);
    L->threads_used = threads;
    for (int64_t i = 0; i < nwords; i++)
        L->mem[i & (MEM_WORDS - 1)] = words[i];
    L->irq_mask = irq_mask;
    /* set_input(19..23, 0), set_input(16, 0), set_input(17, 1), set_input(18, 0) */
    L->ext = (0xFFFFFF & ~(INT64_C(0x1F) << 19) & ~(INT64_C(1) << 16) & ~(INT64_C(1) << 18)) | (INT64_C(1) << 17);
    for (int64_t i = 0; i < nh2c; i++)
        L->h2c[i] = h2c[i];
    L->h2c_n = nh2c;
    L->th[0].run = 1;                                     /* CTRL run0 [| run1] | time_rst */
    L->th[0].halted = 0;
    if (threads == 2) {
        L->th[1].run = 1;
        L->th[1].halted = 0;
    }
    L->time = time0 & M32;                                /* align_start(time0) */
    L->slot_phase = time0 & 1;
    /* ... and its settled pad synchronizers (tempo_tio.v:109-139, finding 17): both stages and
       pins_prev hold the pads as they stand, bits [15:8] POUT */
    int64_t settled = raw_pad_vector(L) & 0xFF00FF;
    L->sync0 = settled;
    L->sync1 = settled;
    L->pins_tick = pins_q(L);
    L->pins_prev = pins_q(L);
    L->time0 = time0;
    L->sched_fmt = sched_fmt;
    L->sched_n = nsched;
    L->sched_ptr = 0;
    L->horizon = (time0 & M32) + F.h->max_cycles;
    L->run_cycles = 0;
    L->post_count = 0;
    F.cycles[lane] = 0;
    F.state[lane] = RUN;
    return FI_OK;
}

/* VecISS.step(n): up to n rounds of the lane state machine on every RUN / POST lane (lane after
   lane: lanes never interact, and the coverage counters are sums). sched_addr[lane] is the address
   of the lane's schedule. -> lane-cycles stepped, or FI_E* with nothing stepped: every RUN / POST
   lane is checked before any is stepped. */
EXPORT int64_t fi_step(void *buf, int64_t size, const uint64_t *sched_addr, int64_t naddr, int64_t n) {
    fi_t F;
    if (!open_buf(buf, size, &F))
        return FI_EBUF;
    if (!sched_addr || MISALIGNED(sched_addr, uint64_t) || naddr != F.h->L || n < 0)
        return FI_EARG;
    for (int64_t l = 0; l < F.h->L; l++) {
        int8_t st = F.state[l];
        if (st != RUN && st != POST)
            continue;
        const lane_t *L = &F.lanes[l];
        if (L->th[0].toq_n < 0 || L->th[0].toq_n > TOQ_DEPTH || L->th[1].toq_n < 0 || L->th[1].toq_n > TOQ_DEPTH)
            return FI_EBUF;                               /* the queue's count indexes toq[] */
        const void *sched = (const void *)(uintptr_t)sched_addr[l];
        if (L->sched_fmt < SCHED_NONE || L->sched_fmt > SCHED_ROWS || L->sched_n < 0 || L->sched_ptr < 0 ||
            L->sched_ptr > L->sched_n || (L->sched_fmt == SCHED_NONE && L->sched_n != 0) ||
            (L->sched_n > 0 && (!sched || ((uintptr_t)sched & (L->sched_fmt == SCHED_ROWS ? 7 : 3)))))
            return FI_ESCHED;
    }
    int64_t total = 0;
    for (int64_t l = 0; l < F.h->L; l++) {
        int8_t st = F.state[l];
        if (st != RUN && st != POST)
            continue;
        total += step_lane(F.h, &F.lanes[l], &F.state[l], &F.cycles[l],
                           (const void *)(uintptr_t)sched_addr[l], n);
    }
    return total;
}

/* lanes/readout.py to_vector(VecISS.result(lane), threads) for each lane: out[n][VLEN]. STATUS is
   the host's read after draining C2H and a first STATUS read: the C2H level, h2c_ovf 0, and the
   IRQ line with C2H empty. */
EXPORT int32_t fi_readout(const void *buf, int64_t size, const int64_t *lanes, int64_t n, uint32_t *out) {
    fi_t F;
    if (!open_buf(buf, size, &F))
        return FI_EBUF;
    if (n < 0 || (n > 0 && (!lanes || !out || MISALIGNED(lanes, int64_t) || MISALIGNED(out, uint32_t))))
        return FI_EARG;
    for (int64_t r = 0; r < n; r++)
        if (lanes[r] < 0 || lanes[r] >= F.h->L)
            return FI_ELANE;
    for (int64_t r = 0; r < n; r++) {
        const lane_t *L = &F.lanes[lanes[r]];
        const th_t *t0 = &L->th[0], *t1 = &L->th[1];
        uint32_t *v = out + r * VLEN;
        memset(v, 0, VLEN * sizeof *v);
        int two = L->threads_used == 2;
        for (int i = 0; i < 7; i++) {
            v[i] = (uint32_t)(t0->regs[i + 1] & M32);
            v[7 + i] = two ? (uint32_t)(t1->regs[i + 1] & M32) : 0;
        }
        v[14] = (uint32_t)(L->pout & M32);
        v[15] = (uint32_t)(((L->od & 0xFF) << 8) | (L->dir & 0xFF));
        v[16] = (uint32_t)(t0->haltcode & M32);
        v[17] = two ? (uint32_t)(t1->haltcode & M32) : 0;
        v[18] = (uint32_t)(L->host_flags & 0xFF);
        int64_t im = L->irq_mask;
        int64_t irq = ((L->host_flags & im & 0xFF) != 0) || (((im >> 9) & 1) && (t0->halted || t1->halted));
        int64_t late0 = mutant(4) ? t1->late : t0->late, late1 = mutant(4) ? t0->late : t1->late;
        int64_t st = (t0->halted ? 1 : 0) | ((int64_t)(t1->halted ? 1 : 0) << 1) | ((int64_t)(t0->run ? 1 : 0) << 2) |
                     ((int64_t)(t1->run ? 1 : 0) << 3) | (((L->h2c_n < 4 ? L->h2c_n : 4) & 7) << 4) |
                     ((int64_t)(L->illegal ? 1 : 0) << 12) | ((int64_t)(late0 ? 1 : 0) << 13) |
                     ((int64_t)(late1 ? 1 : 0) << 14) | (irq << 15) | ((L->host_flags & 0xFF) << 16) |
                     ((L->signals & 0xFF) << 24);
        v[19] = (uint32_t)(st & M32);
        int64_t cn = L->c2h_n;
        v[20] = (uint32_t)(cn & M32);
        for (int i = 0; i < 4; i++)
            v[21 + i] = i < cn ? (uint32_t)(L->c2h[(L->c2h_head + i) & 3] & M32) : 0;
        v[25] = (uint32_t)(L->pin_hash & UINT64_C(0xFFFFFFFF));
        v[26] = (uint32_t)(L->pin_hash >> 32);
        v[27] = (uint32_t)(L->pin_count & M32);
        memcpy(v + 28, L->mem + DATA_WORD0, DATA_WORDS * sizeof(uint32_t));
    }
    return FI_OK;
}

/* ==========================================================================
 * The flat state: every field of machine_snapshot, memory aside, in one fixed order; the
 * wrapper compares it with a Machine every cycle and builds VecISS's snapshot() from it.
 * Groups: 0 the machine, 1 / 2 thread 0 / 1, 3 / 4 serializer unit 0 / 1. The FIFOs and the
 * timed-output queue as a count and zero-padded slots; w_cfg and the pending serializer
 * registers as a valid flag and zeroed values when not valid; ext_drive and prev_drive as
 * 24-bit words; pin_hash as two 32-bit halves.
 * ========================================================================== */

typedef struct {
    int64_t *v;
    int32_t *grp;
    const char **name;
    int64_t n, cap;
} flat_t;

static void put(flat_t *f, int32_t g, const char *name, int64_t x) {
    if (f->n < f->cap) {
        if (f->v)
            f->v[f->n] = x;
        if (f->grp)
            f->grp[f->n] = g;
        if (f->name)
            f->name[f->n] = name;
    }
    f->n++;
}

static void put_fifo(flat_t *f, const char *const names[5], const int64_t *ring, int64_t head, int64_t n) {
    put(f, 0, names[0], n);
    for (int i = 0; i < FIFO_DEPTH; i++)
        put(f, 0, names[1 + i], i < n ? ring[(head + i) & 3] : 0);
}

static void flatten(flat_t *f, const lane_t *L) {
    static const char *const c2h[5] = {"c2h#n", "c2h#0", "c2h#1", "c2h#2", "c2h#3"};
    static const char *const h2c[5] = {"h2c#n", "h2c#0", "h2c#1", "h2c#2", "h2c#3"};
    static const char *const regs[8] = {"regs#0", "regs#1", "regs#2", "regs#3",
                                        "regs#4", "regs#5", "regs#6", "regs#7"};
    static const char *const toq[TOQ_DEPTH][4] = {{"toq#0.t", "toq#0.val", "toq#0.mask", "toq#0.enq"},
                                                  {"toq#1.t", "toq#1.val", "toq#1.mask", "toq#1.enq"}};
    put(f, 0, "time", L->time);
    put(f, 0, "slot_phase", L->slot_phase);
    put(f, 0, "pout", L->pout);
    put(f, 0, "dir", L->dir);
    put(f, 0, "od", L->od);
    put(f, 0, "ext_drive", L->ext & 0xFFFFFF);
    put(f, 0, "sync0", L->sync0);
    put(f, 0, "sync1", L->sync1);
    put(f, 0, "pins_tick", L->pins_tick);
    put(f, 0, "pins_prev", L->pins_prev);
    put(f, 0, "prev_drive", L->prev_drive & 0xFFFFFF);
    put(f, 0, "pin_log_len", L->pin_log_len);
    put(f, 0, "pin_hash#lo", (int64_t)(L->pin_hash & UINT64_C(0xFFFFFFFF)));
    put(f, 0, "pin_hash#hi", (int64_t)(L->pin_hash >> 32));
    put(f, 0, "pin_count", L->pin_count);
    put(f, 0, "illegal", L->illegal);
    put(f, 0, "signals", L->signals);
    put(f, 0, "host_flags", L->host_flags);
    put(f, 0, "irq_mask", L->irq_mask);
    put(f, 0, "scratch", L->scratch);
    put(f, 0, "h2c_ovf", L->h2c_ovf);
    put_fifo(f, c2h, L->c2h, L->c2h_head, L->c2h_n);
    put_fifo(f, h2c, L->h2c, L->h2c_head, L->h2c_n);
    for (int t = 0; t < 2; t++) {
        const th_t *th = &L->th[t];
        int32_t g = 1 + t;
#define PUT_TH(name) put(f, g, #name, th->name);
        TH_SCALARS(PUT_TH)
#undef PUT_TH
        for (int i = 0; i < 8; i++)
            put(f, g, regs[i], th->regs[i]);
        put(f, g, "toq#n", th->toq_n);
        for (int j = 0; j < TOQ_DEPTH; j++)
            for (int i = 0; i < 4; i++)
                put(f, g, toq[j][i], j < th->toq_n ? th->toq[j][i] : 0);
        put(f, g, "w_cfg#v", th->w_cfg_v);
        put(f, g, "w_cfg#en", th->w_cfg_v ? th->w_cfg_en : 0);
        put(f, g, "w_cfg#pin", th->w_cfg_v ? th->w_cfg_pin : 0);
        put(f, g, "w_cfg#cond", th->w_cfg_v ? th->w_cfg_cond : 0);
    }
    for (int u = 0; u < 2; u++) {
        const ser_t *s = &L->ser[u];
        int32_t g = 3 + u;
#define PUT_SER(name) put(f, g, #name, s->name);
        SER_SCALARS(PUT_SER)
#undef PUT_SER
        put(f, g, "pend_cfg#v", s->pend_cfg_v);
        put(f, g, "pend_cfg#val", s->pend_cfg_v ? s->pend_cfg : 0);
        put(f, g, "pend_period#v", s->pend_period_v);
        put(f, g, "pend_period#val", s->pend_period_v ? s->pend_period : 0);
        put(f, g, "pend_start#v", s->pend_start_v);
        put(f, g, "pend_start#val", s->pend_start_v ? s->pend_start : 0);
    }
}

static const lane_t ZERO_LANE = {0};

/* the flat state's (group, name) entries -> their number (all of them are written when cap allows) */
EXPORT int64_t fi_flat_names(int32_t *grp, const char **names, int64_t cap) {
    if (MISALIGNED(grp, int32_t) || MISALIGNED(names, const char *))
        return FI_EARG;
    flat_t f = {NULL, grp, names, 0, cap < 0 ? 0 : cap};
    flatten(&f, &ZERO_LANE);
    return f.n;
}

/* one lane's flat state into out[cap] -> its length, or FI_E* (FI_ECAP when cap is too small) */
EXPORT int64_t fi_flat(const void *buf, int64_t size, int64_t lane, int64_t *out, int64_t cap) {
    fi_t F;
    if (!open_buf(buf, size, &F))
        return FI_EBUF;
    if (lane < 0 || lane >= F.h->L)
        return FI_ELANE;
    if (!out || MISALIGNED(out, int64_t) || cap < 0)
        return FI_EARG;
    flat_t f = {out, NULL, NULL, 0, cap};
    flatten(&f, &F.lanes[lane]);
    return f.n > cap ? FI_ECAP : f.n;
}
