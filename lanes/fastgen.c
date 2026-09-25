/*
 * fastgen.c -- test/cosim/gen.py's program generator, lanes.pipeline.make_program's
 * one- and two-thread composition, and tools/tempo/asm.py's encoding of the lines
 * gen.py emits, in C.  lanes/fastgen.py compiles and loads this file (ctypes); the
 * Python code remains the reference and every result here must equal it:
 *
 *   make_program(seed, length, ops, h2c_words, threads, stim)  ->  the same image
 *   (words), thread-0 length, category counts ("uses", "t1:" prefix for thread 1)
 *   and H2C words as lanes.pipeline.make_program, or the same AssertionError
 *   (FG_ERR_N0 / FG_ERR_IMAGE), or FG_UNSUPPORTED when the reference would raise
 *   anything else or this port cannot reproduce it exactly (the caller falls back).
 *
 * Layers:
 *   1. MT19937 and CPython 3.12 random.Random semantics (seeding from an int of
 *      any size and sign, random, getrandbits, _randbelow, randint, randrange,
 *      choice, choices with weights, sample, shuffle).
 *   2. Gen, statement by statement: every draw in the order Python evaluates it
 *      (arguments, f-string fields, list displays and | operands left to right;
 *      conditional expressions draw only on the path taken).  A generator emits
 *      structured lines (op + operands), which are formatted as gen.py's exact
 *      text on request (the strongest check while porting) and encoded directly.
 *   3. The encoder: asm.py's words for exactly these lines, two passes per thread
 *      (pass-1 sizing of li, including the forward `li rX, (LABEL >> 2)` = 2 words
 *      rule; labels at word addresses; PC+1-relative and absolute targets), and
 *      the `.org 0x200` two-thread layout.
 *
 * Errors never write out of bounds: every buffer has an explicit capacity and a
 * program too long for it returns FG_UNSUPPORTED (a program that long could not
 * be assembled into the 1024-word memory anyway); the only recursion (a TO
 * branch inside a TO branch's body) is capped at MAXDEPTH levels the same way.  Errors inside generation or
 * encoding unwind with siglongjmp to the API entry (sigsetjmp(jb, 0): no
 * signal-mask syscall; the error code travels in fg_jmp_t.code, so that
 * sigsetjmp only appears as C11 7.13.1.1p4 allows); no heap is used.
 */
#include <setjmp.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define FG_ABI 1
#define MEM_WORDS 1024
#define T1_ORG 0x200
#define DATA_WORD0 0x300
#define MAXLINES 6144          /* per generator; a 1024-word program has at most ~2050 lines */
#define MAXLIST 64             /* ser_units / sig_bits / wait_bits entries */
#define MAXDEPTH 48            /* _to_branch nesting (5 seen in 40,000 programs); deeper: FG_UNSUPPORTED */
#define FG_H2C_MAX 4096
#define FIFO_DEPTH 4

enum {
    FG_OK = 0,
    FG_UNSUPPORTED = 1,        /* the reference raises something else, or not reproducible here */
    FG_ERR_N0 = 2,             /* make_program: thread 0 program too long for the .org 0x200 layout */
    FG_ERR_IMAGE = 3,          /* make_program: program image overlaps the data area */
    FG_TEXT_OVERFLOW = 4,      /* the text buffer is too small */
    FG_RAISES = 5              /* rng script: the Python call raises (ValueError, IndexError) */
};

#if defined(_WIN32)
#define FG_EXPORT __declspec(dllexport)
#else
#define FG_EXPORT __attribute__((visibility("default")))
#endif

/* ========================================================================== */
/* 1. MT19937 and CPython's random.Random                                     */
/* ========================================================================== */

#define MT_N 624
#define MT_M 397

typedef struct {
    uint32_t mt[MT_N];
    int32_t index;
} mt_t;

/* where errors unwind to: `if (sigsetjmp(j.jb, 0) != 0) ... j.code ...` at an
 * API entry (code is volatile: set after the sigsetjmp, read after the jump) */
typedef struct {
    sigjmp_buf jb;
    volatile int code;
} fg_jmp_t;

typedef struct {
    mt_t mt;
    fg_jmp_t *jb;              /* where a raising call unwinds to */
    int fail_code;             /* the code it unwinds with */
} rng_t;

__attribute__((noreturn)) static void fg_fail(fg_jmp_t *jb, int code)
{
    jb->code = code;
    siglongjmp(jb->jb, 1);
}

static void mt_init_genrand(mt_t *s, uint32_t seed)
{
    s->mt[0] = seed;
    for (int i = 1; i < MT_N; i++)
        s->mt[i] = 1812433253U * (s->mt[i - 1] ^ (s->mt[i - 1] >> 30)) + (uint32_t)i;
    s->index = MT_N;
}

/* CPython _randommodule.c init_by_array (key_length >= 1) */
static void mt_init_by_array(mt_t *s, const uint32_t *key, size_t klen)
{
    uint32_t *mt = s->mt;
    mt_init_genrand(s, 19650218U);
    size_t i = 1, j = 0, k = (MT_N > klen ? MT_N : klen);
    for (; k; k--) {
        mt[i] = (mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >> 30)) * 1664525U)) + key[j] + (uint32_t)j;
        i++;
        j++;
        if (i >= MT_N) {
            mt[0] = mt[MT_N - 1];
            i = 1;
        }
        if (j >= klen)
            j = 0;
    }
    for (k = MT_N - 1; k; k--) {
        mt[i] = (mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >> 30)) * 1566083941U)) - (uint32_t)i;
        i++;
        if (i >= MT_N) {
            mt[0] = mt[MT_N - 1];
            i = 1;
        }
    }
    mt[0] = 0x80000000U;
}

/* init_genrand(19650218), the start of every init_by_array (filled when the
 * library loads) */
static uint32_t GENRAND_19650218[MT_N];

__attribute__((constructor)) static void fg_init_tables(void)
{
    mt_t s;
    mt_init_genrand(&s, 19650218U);
    memcpy(GENRAND_19650218, s.mt, sizeof s.mt);
}

/* init_by_array on n <= 4 states at once, each key 1..MT_N words: the same
 * arithmetic as mt_init_by_array, but the states' serial dependency chains
 * (~1250 steps each, most of the seeding cost) interleave */
static void mt_init_by_array_n(mt_t *const *s, const uint32_t *const *key, const size_t *klen, int n)
{
    /* always four lanes (unused ones seed a scratch state), each carrying
     * mt[i - 1] in a register so the chain does not go through memory */
    mt_t scratch;
    static const uint32_t zero = 0;
    uint32_t *m[4];
    const uint32_t *kk[4];
    size_t kl[4], j[4] = {0, 0, 0, 0};
    uint32_t p[4];
    for (int t = 0; t < 4; t++) {
        mt_t *st = t < n ? s[t] : &scratch;
        m[t] = st->mt;
        kk[t] = t < n ? key[t] : &zero;
        kl[t] = t < n ? klen[t] : 1;
        memcpy(m[t], GENRAND_19650218, sizeof GENRAND_19650218);
        st->index = MT_N;
        p[t] = m[t][0];
    }
    size_t i = 1;
    for (size_t k = MT_N; k; k--) {
        for (int t = 0; t < 4; t++) {
            p[t] = (m[t][i] ^ ((p[t] ^ (p[t] >> 30)) * 1664525U)) + kk[t][j[t]] + (uint32_t)j[t];
            m[t][i] = p[t];
            if (++j[t] >= kl[t])
                j[t] = 0;
        }
        i++;
        if (i >= MT_N) {
            for (int t = 0; t < 4; t++)
                m[t][0] = p[t];             /* mt[0] = mt[N - 1]; the next step reads it as mt[i - 1] */
            i = 1;
        }
    }
    for (size_t k = MT_N - 1; k; k--) {
        for (int t = 0; t < 4; t++) {
            p[t] = (m[t][i] ^ ((p[t] ^ (p[t] >> 30)) * 1566083941U)) - (uint32_t)i;
            m[t][i] = p[t];
        }
        i++;
        if (i >= MT_N) {
            for (int t = 0; t < 4; t++)
                m[t][0] = p[t];
            i = 1;
        }
    }
    for (int t = 0; t < n; t++)
        s[t]->mt[0] = 0x80000000U;
}

/* several random.Random(key) at once (keys of any length; klen 0 means [0]) */
static void mt_seed_many(mt_t *const *s, const uint32_t *const *key, const size_t *klen, int n)
{
    static const uint32_t zero = 0;
    mt_t *ms[4];
    const uint32_t *mk[4];
    size_t ml[4];
    int m = 0;
    for (int t = 0; t < n; t++) {
        if (klen[t] > MT_N) {
            mt_init_by_array(s[t], key[t], klen[t]);    /* a key longer than the state: the plain loop */
            continue;
        }
        ms[m] = s[t];
        mk[m] = klen[t] ? key[t] : &zero;
        ml[m] = klen[t] ? klen[t] : 1;
        if (++m == 4) {
            mt_init_by_array_n(ms, mk, ml, m);
            m = 0;
        }
    }
    if (m)
        mt_init_by_array_n(ms, mk, ml, m);
}

/* abs(x) of an int64 as a seeding key: 1 or 2 words */
static size_t key_i64(uint32_t key[2], int64_t x)
{
    uint64_t u = x < 0 ? (uint64_t)0 - (uint64_t)x : (uint64_t)x;
    key[0] = (uint32_t)u;
    key[1] = (uint32_t)(u >> 32);
    return key[1] ? 2 : 1;
}

static void mt_regen(mt_t *s)
{
    static const uint32_t mag01[2] = {0x0U, 0x9908b0dfU};
    uint32_t y, *mt = s->mt;
    int kk;
    for (kk = 0; kk < MT_N - MT_M; kk++) {
        y = (mt[kk] & 0x80000000U) | (mt[kk + 1] & 0x7fffffffU);
        mt[kk] = mt[kk + MT_M] ^ (y >> 1) ^ mag01[y & 1U];
    }
    for (; kk < MT_N - 1; kk++) {
        y = (mt[kk] & 0x80000000U) | (mt[kk + 1] & 0x7fffffffU);
        mt[kk] = mt[kk + (MT_M - MT_N)] ^ (y >> 1) ^ mag01[y & 1U];
    }
    y = (mt[MT_N - 1] & 0x80000000U) | (mt[0] & 0x7fffffffU);
    mt[MT_N - 1] = mt[MT_M - 1] ^ (y >> 1) ^ mag01[y & 1U];
    s->index = 0;
}

static inline uint32_t mt_u32(mt_t *s)
{
    if (s->index >= MT_N)
        mt_regen(s);
    uint32_t y = s->mt[s->index++];
    y ^= (y >> 11);
    y ^= (y << 7) & 0x9d2c5680U;
    y ^= (y << 15) & 0xefc60000U;
    y ^= (y >> 18);
    return y;
}

__attribute__((noreturn)) static void rng_raise(rng_t *r) { fg_fail(r->jb, r->fail_code); }

/* getrandbits(k), 0 <= k <= 64: k == 0 draws nothing; k <= 32 keeps the top k
 * bits of one word; otherwise the first word is the least significant one */
static inline uint64_t rng_bits(rng_t *r, int k)
{
    if (k <= 0)
        return 0;
    if (k <= 32)
        return mt_u32(&r->mt) >> (32 - k);
    uint64_t lo = mt_u32(&r->mt);
    uint64_t hi = mt_u32(&r->mt) >> (64 - k);
    return lo | (hi << 32);
}

/* random(): two words, the first gives the high 27 bits */
static inline double rng_random(rng_t *r)
{
    uint32_t a = mt_u32(&r->mt) >> 5;
    uint32_t b = mt_u32(&r->mt) >> 6;
    return (a * 67108864.0 + b) * (1.0 / 9007199254740992.0);
}

/* _randbelow_with_getrandbits(n): k = n.bit_length() (not that of n - 1), retry
 * while r >= n; n == 1 still draws.  n == 0 never returns in 3.12: raise here. */
static inline uint64_t rng_below(rng_t *r, uint64_t n)
{
    if (n == 0)
        rng_raise(r);
    int k = 64 - __builtin_clzll(n);
    if (k <= 32) {
        int sh = 32 - k;
        uint32_t x;
        do
            x = mt_u32(&r->mt) >> sh;
        while (x >= n);
        return x;
    }
    uint64_t x;
    do
        x = rng_bits(r, k);
    while (x >= n);
    return x;
}

/* randint(a, b) = randrange(a, b + 1): ValueError (no draw) when b < a */
static inline int64_t rng_randint(rng_t *r, int64_t a, int64_t b)
{
    if (b < a)
        rng_raise(r);
    uint64_t width = (uint64_t)b - (uint64_t)a + 1u;
    if (width == 0)             /* a 2**64-wide range: beyond this port */
        rng_raise(r);
    return (int64_t)((uint64_t)a + rng_below(r, width));
}

/* choice(seq) -> index: IndexError (no draw) on an empty sequence */
static inline int64_t rng_choice(rng_t *r, int64_t n)
{
    if (n <= 0)
        rng_raise(r);
    return (int64_t)rng_below(r, (uint64_t)n);
}

/* choices(population, cum_weights=cum)[0] as choices(weights=...) computes it:
 * total = cum[-1] + 0.0, x = random() * total, bisect_right(cum, x, 0, n - 1).
 * |cum| <= 2**53, so the float/int comparisons are exact in double. */
static int rng_choices_cum(rng_t *r, const int64_t *cum, int n)
{
    if (n <= 0)
        rng_raise(r);
    double total = (double)cum[n - 1];
    if (!(total > 0.0))
        rng_raise(r);
    double x = rng_random(r) * total;
    int lo = 0, hi = n - 1;
    while (lo < hi) {
        int mid = (lo + hi) / 2;
        if (x < (double)cum[mid])
            hi = mid;
        else
            lo = mid + 1;
    }
    return lo;
}

/* sample(range(n), k) -> k indices; CPython's setsize rule (integer form) picks
 * the pool branch (n <= setsize) or the rejection-set branch */
static int64_t sample_setsize(int64_t k)
{
    int64_t ss = 21;
    if (k > 5) {
        int64_t p = 1;
        while (p < 3 * k)
            p *= 4;
        ss += p;
    }
    return ss;
}

#define SAMPLE_MAX 4096

/* pool: scratch for the pool branch, poolcap entries (the caller checks n fits) */
static void rng_sample(rng_t *r, int64_t n, int64_t k, int64_t *res, int64_t *pool, int64_t poolcap)
{
    if (k < 0 || k > n)
        rng_raise(r);
    if (n <= sample_setsize(k)) {
        if (n > poolcap)
            rng_raise(r);
        for (int64_t i = 0; i < n; i++)
            pool[i] = i;
        for (int64_t i = 0; i < k; i++) {
            int64_t j = (int64_t)rng_below(r, (uint64_t)(n - i));
            res[i] = pool[j];
            pool[j] = pool[n - i - 1];
        }
    } else {
        for (int64_t i = 0; i < k; i++) {
            int64_t j;
            for (;;) {
                j = (int64_t)rng_below(r, (uint64_t)n);
                int64_t t = 0;
                while (t < i && res[t] != j)
                    t++;
                if (t == i)
                    break;
            }
            res[i] = j;
        }
    }
}

/* ========================================================================== */
/* 2. Lines and the op table (text form and encoding of each emitted shape)    */
/* ========================================================================== */

enum {
    S_RD, S_RS, S_RT,          /* register -> bits 25:23 / 22:20 / 19:17 */
    S_U,                       /* serializer unit 0/1 -> bit 16 */
    S_S16, S_U16, S_U8, S_U5,  /* imm16 ranges */
    S_NB,                      /* 1..32 -> v - 1 */
    S_N8,                      /* 1..8 -> v */
    S_POS, S_WID,              /* bfe: pos 0..31 | (width 1..32 - 1) << 5 */
    S_PIN, S_COND,             /* watch P, C: pin | cond << 5 | 0x80 */
    S_RAW,                     /* packed imm16 0..65535 */
    S_BIT,                     /* bbs/bbc bit 0..31 */
    S_MEM,                     /* [rB + N]: two values, rs = B, imm = N (simm16) */
    S_L16, S_L11, S_LT         /* label: PC+1-relative simm16 / 11-bit, absolute word */
};

enum {
    OP_NOP, OP_ADD, OP_SUB, OP_AND, OP_OR, OP_XOR, OP_SLL, OP_SRL, OP_SRA, OP_SLT, OP_SLTU, OP_ROR,
    OP_BREV, OP_SEXT, OP_BFE, OP_ADDI, OP_ANDI, OP_ORI, OP_XORI, OP_SLLI, OP_SRLI, OP_SRAI, OP_LUI,
    OP_SLTI, OP_SLTIU, OP_RORI, OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU, OP_BZ, OP_BNZ,
    OP_J, OP_CALL, OP_RET, OP_JALR, OP_DJNZ, OP_BTO, OP_BNTO, OP_BBS, OP_BBC, OP_HALT, OP_LW,
    OP_SW, OP_LB, OP_SB, OP_INP, OP_INT, OP_OUTP, OP_OUTPB, OP_OUTT, OP_OUTTB, OP_SETP, OP_SETPT,
    OP_CLRP, OP_CLRPT, OP_PINCFG, OP_RDTIME, OP_WAITT, OP_WATCH1, OP_WATCH2, OP_WAITE, OP_WAITP,
    OP_SCFG, OP_SPER, OP_SSTART, OP_SOUT, OP_SIN, OP_SSTAT, OP_SSTOP, OP_CRCCFG, OP_CRCINIT,
    OP_CRCPOLY, OP_CRCFEED, OP_CRCRD, OP_PUSH, OP_PUSHNB, OP_POP, OP_POPNB, OP_SIGSET, OP_SIGCLR,
    OP_WAITSIG, OP_WAITSIGC, OP_IRQ, OP_RDSTAT, OP_RDSTATC,
    OP_LI,                     /* li rX, N          (a = X, b = N) */
    OP_LILAB,                  /* li rX, (LAB >> 2) (a = X, b = label number) */
    OP_WORD,                   /* .word 0x%08x      (a = word) */
    OP_LABEL,                  /* LAB:              (a = label number) */
    NOPS
};

typedef struct {
    const char *name;
    uint32_t base;             /* opcode << 26 | sub << 17 | f << 16 (+ fixed registers) */
    uint8_t n;
    uint8_t s[4];
} opdef_t;

#define R3 {S_RD, S_RS, S_RT}
static const opdef_t OPDEF[NOPS] = {
    [OP_NOP] = {"nop", 0x00000000u, 0, {0}},
    [OP_ADD] = {"add", 0x04000000u, 3, R3},
    [OP_SUB] = {"sub", 0x08000000u, 3, R3},
    [OP_AND] = {"and", 0x0c000000u, 3, R3},
    [OP_OR] = {"or", 0x10000000u, 3, R3},
    [OP_XOR] = {"xor", 0x14000000u, 3, R3},
    [OP_SLL] = {"sll", 0x18000000u, 3, R3},
    [OP_SRL] = {"srl", 0x1c000000u, 3, R3},
    [OP_SRA] = {"sra", 0x20000000u, 3, R3},
    [OP_SLT] = {"slt", 0x24000000u, 3, R3},
    [OP_SLTU] = {"sltu", 0x28000000u, 3, R3},
    [OP_ROR] = {"ror", 0x2c000000u, 3, R3},
    [OP_BREV] = {"brev", 0x30000000u, 2, {S_RD, S_RS}},
    [OP_SEXT] = {"sext", 0x34000000u, 3, {S_RD, S_RS, S_U5}},
    [OP_BFE] = {"bfe", 0x38000000u, 4, {S_RD, S_RS, S_POS, S_WID}},
    [OP_ADDI] = {"addi", 0x40000000u, 3, {S_RD, S_RS, S_S16}},
    [OP_ANDI] = {"andi", 0x44000000u, 3, {S_RD, S_RS, S_U16}},
    [OP_ORI] = {"ori", 0x48000000u, 3, {S_RD, S_RS, S_U16}},
    [OP_XORI] = {"xori", 0x4c000000u, 3, {S_RD, S_RS, S_U16}},
    [OP_SLLI] = {"slli", 0x50000000u, 3, {S_RD, S_RS, S_U5}},
    [OP_SRLI] = {"srli", 0x54000000u, 3, {S_RD, S_RS, S_U5}},
    [OP_SRAI] = {"srai", 0x58000000u, 3, {S_RD, S_RS, S_U5}},
    [OP_LUI] = {"lui", 0x5c000000u, 2, {S_RD, S_U16}},
    [OP_SLTI] = {"slti", 0x60000000u, 3, {S_RD, S_RS, S_S16}},
    [OP_SLTIU] = {"sltiu", 0x64000000u, 3, {S_RD, S_RS, S_S16}},
    [OP_RORI] = {"rori", 0x68000000u, 3, {S_RD, S_RS, S_U5}},
    [OP_BEQ] = {"beq", 0x80000000u, 3, {S_RS, S_RT, S_L16}},
    [OP_BNE] = {"bne", 0x84000000u, 3, {S_RS, S_RT, S_L16}},
    [OP_BLT] = {"blt", 0x88000000u, 3, {S_RS, S_RT, S_L16}},
    [OP_BGE] = {"bge", 0x8c000000u, 3, {S_RS, S_RT, S_L16}},
    [OP_BLTU] = {"bltu", 0x90000000u, 3, {S_RS, S_RT, S_L16}},
    [OP_BGEU] = {"bgeu", 0x94000000u, 3, {S_RS, S_RT, S_L16}},
    [OP_BZ] = {"bz", 0x80000000u, 2, {S_RS, S_L16}},           /* BEQ rs, r0 */
    [OP_BNZ] = {"bnz", 0x84000000u, 2, {S_RS, S_L16}},         /* BNE rs, r0 */
    [OP_J] = {"j", 0x98000000u, 1, {S_LT}},
    [OP_CALL] = {"call", 0x9f800000u, 1, {S_LT}},              /* JAL r7, target */
    [OP_RET] = {"ret", 0xa0700000u, 0, {0}},                   /* JR r7 */
    [OP_JALR] = {"jalr", 0xa4000000u, 2, {S_RD, S_RS}},
    [OP_DJNZ] = {"djnz", 0xa8000000u, 2, {S_RD, S_L16}},
    [OP_BTO] = {"bto", 0xac000000u, 1, {S_L16}},
    [OP_BNTO] = {"bnto", 0xac010000u, 1, {S_L16}},
    [OP_BBS] = {"bbs", 0xb0000000u, 3, {S_RS, S_BIT, S_L11}},
    [OP_BBC] = {"bbc", 0xb4000000u, 3, {S_RS, S_BIT, S_L11}},
    [OP_HALT] = {"halt", 0xb8000000u, 1, {S_U8}},
    [OP_LW] = {"lw", 0xc0000000u, 2, {S_RD, S_MEM}},
    [OP_SW] = {"sw", 0xc4000000u, 2, {S_RT, S_MEM}},
    [OP_LB] = {"lb", 0xc8000000u, 2, {S_RD, S_MEM}},
    [OP_SB] = {"sb", 0xcc000000u, 2, {S_RT, S_MEM}},
    [OP_INP] = {"inp", 0xd0000000u, 1, {S_RD}},
    [OP_INT] = {"int", 0xd4000000u, 2, {S_RD, S_RS}},
    [OP_OUTP] = {"outp", 0xd8000000u, 2, {S_RS, S_U16}},
    [OP_OUTPB] = {"outpb", 0xd8010000u, 2, {S_RS, S_U16}},
    [OP_OUTT] = {"outt", 0xdc000000u, 3, {S_RS, S_RT, S_U16}},
    [OP_OUTTB] = {"outtb", 0xdc010000u, 3, {S_RS, S_RT, S_U16}},
    [OP_SETP] = {"setp", 0xe0000000u, 1, {S_U16}},
    [OP_SETPT] = {"setpt", 0xe0010000u, 2, {S_RT, S_U16}},
    [OP_CLRP] = {"clrp", 0xe4000000u, 1, {S_U16}},
    [OP_CLRPT] = {"clrpt", 0xe4010000u, 2, {S_RT, S_U16}},
    [OP_PINCFG] = {"pincfg", 0xe8000000u, 1, {S_RS}},
    [OP_RDTIME] = {"rdtime", 0xec000000u, 1, {S_RD}},
    [OP_WAITT] = {"waitt", 0xf0000000u, 2, {S_RS, S_S16}},
    [OP_WATCH1] = {"watch", 0xf4000000u, 1, {S_RAW}},
    [OP_WATCH2] = {"watch", 0xf4000000u, 2, {S_PIN, S_COND}},
    [OP_WAITE] = {"waite", 0xf8000000u, 2, {S_RD, S_RS}},
    [OP_WAITP] = {"waitp", 0xfc000000u, 3, {S_RD, S_RS, S_RAW}},
    [OP_SCFG] = {"scfg", 0x74000000u, 2, {S_U, S_RS}},
    [OP_SPER] = {"sper", 0x74020000u, 2, {S_U, S_RS}},
    [OP_SSTART] = {"sstart", 0x74040000u, 2, {S_U, S_RS}},
    [OP_SOUT] = {"sout", 0x74060000u, 3, {S_U, S_RS, S_NB}},
    [OP_SIN] = {"sin", 0x74080000u, 3, {S_RD, S_U, S_NB}},
    [OP_SSTAT] = {"sstat", 0x740a0000u, 2, {S_RD, S_U}},
    [OP_SSTOP] = {"sstop", 0x740c0000u, 1, {S_U}},
    [OP_CRCCFG] = {"crccfg", 0x78000000u, 1, {S_RS}},
    [OP_CRCINIT] = {"crcinit", 0x78020000u, 1, {S_RS}},
    [OP_CRCPOLY] = {"crcpoly", 0x78040000u, 1, {S_RS}},
    [OP_CRCFEED] = {"crcfeed", 0x78060000u, 2, {S_RS, S_N8}},
    [OP_CRCRD] = {"crcrd", 0x78080000u, 1, {S_RD}},
    [OP_PUSH] = {"push", 0x7c000000u, 1, {S_RS}},
    [OP_PUSHNB] = {"pushnb", 0x7c010000u, 1, {S_RS}},
    [OP_POP] = {"pop", 0x7c020000u, 1, {S_RD}},
    [OP_POPNB] = {"popnb", 0x7c030000u, 1, {S_RD}},
    [OP_SIGSET] = {"sigset", 0x7c040000u, 1, {S_U8}},
    [OP_SIGCLR] = {"sigclr", 0x7c060000u, 1, {S_U8}},
    [OP_WAITSIG] = {"waitsig", 0x7c080000u, 1, {S_U8}},
    [OP_WAITSIGC] = {"waitsigc", 0x7c090000u, 1, {S_U8}},
    [OP_IRQ] = {"irq", 0x7c0a0000u, 1, {S_U8}},
    [OP_RDSTAT] = {"rdstat", 0x7c0c0000u, 1, {S_RD}},
    [OP_RDSTATC] = {"rdstatc", 0x7c0d0000u, 1, {S_RD}},
    [OP_LI] = {"li", 0, 0, {0}},
    [OP_LILAB] = {"li", 0, 0, {0}},
    [OP_WORD] = {".word", 0, 0, {0}},
    [OP_LABEL] = {"", 0, 0, {0}},
};
#undef R3

typedef struct {
    int32_t op;
    int64_t a, b, c, d;
} line_t;

/* ========================================================================== */
/* 3. Gen                                                                      */
/* ========================================================================== */

enum {
    CAT_ALU_RR, CAT_ALU_RI, CAT_SHIFT, CAT_LUI, CAT_LI, CAT_BREV, CAT_SEXT, CAT_BFE, CAT_NOP,
    CAT_MEM, CAT_PINS, CAT_TIME, CAT_TIMED, CAT_FIFO, CAT_CRC, CAT_CRC_LIGHT, CAT_SER,
    CAT_SER_SLAVE, CAT_SIG, CAT_WATCH, CAT_ILLEGAL, NCAT
};

/* gen_kwargs flags (lanes/fastgen.py FLAG_BITS mirrors these) */
enum {
    F_PINS = 1 << 0, F_TIME = 1 << 1, F_MEM = 1 << 2, F_FIFO = 1 << 3, F_CRC = 1 << 4,
    F_SER = 1 << 5, F_SER_RX = 1 << 6, F_SER_SLAVE = 1 << 7, F_SIG = 1 << 8, F_TIMED = 1 << 9,
    F_WATCH = 1 << 10, F_ILLEGAL = 1 << 11
};

/* Gen's constructor arguments (lanes/fastgen.py _Opts mirrors this layout) */
typedef struct {
    int64_t length;
    int64_t h2c_words;
    int64_t quota_pop, quota_push;     /* fifo_quota, when quota != 0 */
    int64_t ser_units[MAXLIST];
    int32_t flags;
    int32_t stim, phase_exact, blocking_fifo;
    int32_t quota;                     /* fifo_quota is not None */
    int32_t n_units, n_sig, n_wait;
    int32_t handshake_bit;             /* -1: None */
    int32_t sig_bits[MAXLIST];
    int32_t wait_bits[MAXLIST];
} fg_opts_t;

typedef struct {
    rng_t r;
    fg_opts_t o;
    int ser_slave;                     /* ser_slave and len(ser_units) == 2 */
    /* simple()'s category lists: [0] in the body, [1] in a subroutine (no fifo) */
    int ncats[2];
    int cats[2][NCAT];
    int64_t cum[2][NCAT];
    /* generation state */
    int nlabel, depth, in_sub, used_timed;
    int called_mask;                   /* A1: bit i set if subs[i] was reached by call_() */
    int64_t h2c_left, c2h_used, pop_left, push_left, loop_mult;
    uint64_t sig_known;
    int regs[6], nregs;                /* gen.REGS (loop() removes its counter) */
    int64_t uses[NCAT];
    int uses_order[NCAT], nuses;
    int nlines;
    line_t lines[MAXLINES];
} gen_t;

static const int ALU_RR_OPS[11] = {OP_ADD, OP_SUB, OP_AND, OP_OR, OP_XOR, OP_SLL, OP_SRL, OP_SRA,
                                   OP_SLT, OP_SLTU, OP_ROR};
static const int ALU_RI_OPS[6] = {OP_ADDI, OP_ANDI, OP_ORI, OP_XORI, OP_SLTI, OP_SLTIU};
static const int SHIFT_I_OPS[4] = {OP_SLLI, OP_SRLI, OP_SRAI, OP_RORI};
/* BRANCH + ["bbs", "bbc", "bz", "bnz", "j"] */
static const int BRANCH11[11] = {OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU,
                                 OP_BBS, OP_BBC, OP_BZ, OP_BNZ, OP_J};
static const int SER_OUT_PINS[14] = {0, 1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 13, 14, 15};
static const int SER_IN_PINS[19] = {0, 1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 13, 14, 15, 19, 20, 21, 22, 23};
static const int CONST_LOW_PINS[10] = {8, 9, 19, 20, 21, 22, 23, 24, 27, 31};
static const int CONST_LOW_PINS_STIM[5] = {8, 9, 24, 27, 31};
static const int WATCH_PINS[29] = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
                                   19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31};
static const int UO_PINS[6] = {10, 11, 12, 13, 14, 15};
static const int WAIT_TIMEOUTS[13] = {-4, 0, 1, 2, 3, 4, 5, 6, 8, 12, 16, 24, 40};
static const int UNDEF_OPS[4] = {0x0F, 0x1B, 0x1C, 0x2F};
static const int UNDEF_SUBS[5][2] = {{0x1D, 7}, {0x1E, 5}, {0x1E, 6}, {0x1E, 7}, {0x1F, 7}};

#define DATA_BASE 0xC00
#define DATA_WORDS 256
#define INP_MASK 0xFFFF

static inline double rnd(gen_t *g) { return rng_random(&g->r); }
static inline int64_t ri(gen_t *g, int64_t a, int64_t b) { return rng_randint(&g->r, a, b); }
static inline int64_t gb(gen_t *g, int k) { return (int64_t)rng_bits(&g->r, k); }
static inline int64_t ch(gen_t *g, int64_t n) { return rng_choice(&g->r, n); }

static void emit(gen_t *g, int op, int64_t a, int64_t b, int64_t c, int64_t d)
{
    if (g->nlines >= MAXLINES)
        fg_fail(g->r.jb, FG_UNSUPPORTED);
    line_t *l = &g->lines[g->nlines++];
    l->op = op;
    l->a = a;
    l->b = b;
    l->c = c;
    l->d = d;
}

#define E0(op) emit(g, (op), 0, 0, 0, 0)
#define E1(op, a) emit(g, (op), (a), 0, 0, 0)
#define E2(op, a, b) emit(g, (op), (a), (b), 0, 0)
#define E3(op, a, b, c) emit(g, (op), (a), (b), (c), 0)
#define E4(op, a, b, c, d) emit(g, (op), (a), (b), (c), (d))

static int new_label(gen_t *g)
{
    if (g->nlabel >= MAXLINES)
        fg_fail(g->r.jb, FG_UNSUPPORTED);
    return ++g->nlabel;
}

/* reg(exclude=(ex,)): choice over REGS minus ex, REGS order kept; ex = -1: none */
static int reg_ex(gen_t *g, int ex)
{
    int cand[6], n = 0;
    for (int i = 0; i < g->nregs; i++)
        if (g->regs[i] != ex)
            cand[n++] = g->regs[i];
    return cand[ch(g, n)];
}

#define REG() reg_ex(g, -1)

/* sig_mask(bits): k = randint(1, len(bits)) first, then sample(bits, k) */
static int64_t sig_mask(gen_t *g, const int32_t *bits, int n)
{
    int64_t k = ri(g, 1, n);
    int64_t idx[MAXLIST], pool[MAXLIST];
    rng_sample(&g->r, n, k, idx, pool, MAXLIST);
    uint64_t m = 0;
    for (int64_t i = 0; i < k; i++)
        m |= (uint64_t)1 << bits[idx[i]];
    return (int64_t)m;
}

static int64_t imm16s(gen_t *g)
{
    int64_t v = ri(g, -32768, 32767);
    const int64_t c[7] = {0, 1, -1, 2, 0x7FFF, -0x8000, v};
    return c[ch(g, 7)];
}

static int64_t imm16u(gen_t *g)
{
    int64_t v = ri(g, 0, 0xFFFF);
    const int64_t c[5] = {0, 1, 0xFFFF, 0x8000, v};
    return c[ch(g, 5)];
}

static int64_t word_(gen_t *g)
{
    int64_t v = gb(g, 32);
    const int64_t c[5] = {0, -1, 0x12345678, 0x80000000LL, v};
    return c[ch(g, 5)];
}

static void block(gen_t *g, int64_t n);

static void cat_alu_rr(gen_t *g)
{
    int op = ALU_RR_OPS[ch(g, 11)];
    int rd = REG();
    int rs = REG();
    int rt = REG();
    double c = rnd(g);
    if (c < 0.04) {
        rd = 0;
    } else if (c < 0.08) {
        rs = 0;
    } else if ((op == OP_SRA || op == OP_SRL || op == OP_ROR || op == OP_SLT || op == OP_SLTU) && c < 0.45) {
        int64_t n = ri(g, 1, (int64_t)1 << 31);
        E2(OP_LI, rs, -n);
    }
    E3(op, rd, rs, rt);
}

static void cat_alu_ri(gen_t *g)
{
    int op = ALU_RI_OPS[ch(g, 6)];
    int64_t imm = (op == OP_ANDI || op == OP_ORI || op == OP_XORI) ? imm16u(g) : imm16s(g);
    int a = REG();
    int b = REG();
    E3(op, a, b, imm);
}

static void cat_shift(gen_t *g)
{
    int op = SHIFT_I_OPS[ch(g, 4)];
    int a = REG();
    int b = REG();
    int64_t n = ri(g, 0, 31);
    E3(op, a, b, n);
}

static void cat_lui(gen_t *g)
{
    int a = REG();
    E2(OP_LUI, a, imm16u(g));
}

static void cat_li(gen_t *g)
{
    int a = REG();
    E2(OP_LI, a, word_(g));
}

static void cat_brev(gen_t *g)
{
    int a = REG();
    int b = REG();
    E2(OP_BREV, a, b);
}

static void cat_sext(gen_t *g)
{
    int a = REG();
    int b = REG();
    int64_t n = ri(g, 0, 31);
    E3(OP_SEXT, a, b, n);
}

static void cat_bfe(gen_t *g)
{
    int64_t pos = ri(g, 0, 31);
    int a = REG();
    int b = REG();
    int64_t w = ri(g, 1, 32 - pos);
    E4(OP_BFE, a, b, pos, w);
}

static void cat_nop(gen_t *g) { E0(OP_NOP); }

static void cat_mem(gen_t *g)
{
    int base = REG();
    int64_t off = ri(g, 0, DATA_WORDS - 17) * 4;
    E2(OP_LI, base, DATA_BASE + ri(g, 0, 15) * 4);
    int64_t lane = ri(g, 0, 3);
    if (rnd(g) < 0.5) {
        if (rnd(g) < 0.6) {
            int r = reg_ex(g, base);
            E3(OP_SW, r, base, off);
        } else {
            int r = reg_ex(g, base);
            E3(OP_SB, r, base, off + lane);
        }
    } else {
        if (rnd(g) < 0.05) {
            E3(OP_LW, 0, base, off);
        } else if (rnd(g) < 0.6) {
            int r = reg_ex(g, base);
            E3(OP_LW, r, base, off);
        } else {
            int r = reg_ex(g, base);
            E3(OP_LB, r, base, off + lane);
        }
    }
}

static void keep_pins(gen_t *g, int rd)
{
    if (g->o.stim && rnd(g) < 0.4)
        E4(OP_BFE, rd, rd, 19, 5);
    else
        E3(OP_ANDI, rd, rd, INP_MASK);
}

static void cat_pins(gen_t *g)
{
    int64_t m = gb(g, 16);
    double c = rnd(g);
    if (c < 0.3) {
        E1(OP_SETP, m);
    } else if (c < 0.6) {
        E1(OP_CLRP, m);
    } else if (c < 0.75) {
        int r = REG();
        E2(OP_OUTP, r, m);
    } else if (c < 0.8) {
        int r = REG();
        E2(OP_OUTPB, r, m);
    } else if (c < 0.9) {
        int rd = REG();
        E1(OP_INP, rd);
        keep_pins(g, rd);
    } else {
        int r = REG();
        E1(OP_PINCFG, r);
    }
}

static void cat_time(gen_t *g)
{
    int rt = REG();
    E1(OP_RDTIME, rt);
    E2(OP_WAITT, rt, ri(g, 0, 40));
    if (!g->o.phase_exact)
        E2(OP_LI, rt, 0);
}

static void cat_timed(gen_t *g)
{
    int rt = REG();
    int rs = reg_ex(g, rt);
    int64_t k = g->o.phase_exact ? ri(g, 0, 48) : ri(g, 8, 48);
    int64_t m = gb(g, 16);
    E1(OP_RDTIME, rt);
    E3(OP_ADDI, rt, rt, k);
    double c = rnd(g);
    if (c < 0.3) {
        E2(OP_SETPT, rt, m);
    } else if (c < 0.6) {
        E2(OP_CLRPT, rt, m);
    } else if (c < 0.78) {
        E3(OP_OUTT, rs, rt, m);
    } else if (c < 0.85) {
        E3(OP_OUTTB, rs, rt, m);
    } else {
        E2(OP_INT, rs, rt);
        keep_pins(g, rs);
        return;
    }
    g->used_timed = 1;
}

static void to_branch(gen_t *g)
{
    if (g->depth >= MAXDEPTH)                   /* keeps the C stack bounded; the Python path decides */
        fg_fail(g->r.jb, FG_UNSUPPORTED);
    int lab = new_label(g);
    E1(ch(g, 2) == 0 ? OP_BTO : OP_BNTO, lab);
    g->depth += 1;
    block(g, ri(g, 1, 2));
    g->depth -= 1;
    E1(OP_LABEL, lab);
}

static void cat_fifo(gen_t *g)
{
    if (g->o.quota) {
        int push = rnd(g) < 0.5;
        int64_t left = push ? g->push_left : g->pop_left;
        if (left < g->loop_mult) {
            int r = REG();
            E1(OP_RDSTAT, r);
            return;
        }
        int blocking = g->depth == 0 && rnd(g) < 0.6;
        if (push) {
            g->push_left -= g->loop_mult;
            int r = REG();
            E1(blocking ? OP_PUSH : OP_PUSHNB, r);
        } else {
            g->pop_left -= g->loop_mult;
            int r = REG();
            E1(blocking ? OP_POP : OP_POPNB, r);
        }
        if (!blocking && rnd(g) < 0.4)
            to_branch(g);
        return;
    }
    if (rnd(g) < 0.5) {
        int rs = REG();
        if (g->o.blocking_fifo && g->depth == 0 && g->c2h_used < FIFO_DEPTH && rnd(g) < 0.6) {
            E1(OP_PUSH, rs);
            g->c2h_used += 1;
        } else {
            E1(OP_PUSHNB, rs);
            g->c2h_used = FIFO_DEPTH;
            if (rnd(g) < 0.4)
                to_branch(g);
        }
    } else {
        int rd = REG();
        if (g->o.blocking_fifo && g->depth == 0 && g->h2c_left > 0 && rnd(g) < 0.6) {
            E1(OP_POP, rd);
            g->h2c_left -= 1;
        } else {
            E1(OP_POPNB, rd);
            g->h2c_left = 0;
            if (rnd(g) < 0.4)
                to_branch(g);
        }
    }
}

static void cat_crc(gen_t *g)
{
    int ra = REG();
    int rb = reg_ex(g, ra);
    int64_t width = ri(g, 1, 32);
    int64_t refin = ri(g, 0, 1);
    E2(OP_LI, ra, (width - 1) | (refin << 8));
    E1(OP_CRCCFG, ra);
    E2(OP_LI, ra, gb(g, (int)width));
    E1(OP_CRCPOLY, ra);
    E2(OP_LI, ra, gb(g, (int)width));
    E1(OP_CRCINIT, ra);
    for (int64_t i = 0, n = ri(g, 1, 4); i < n; i++) {
        E2(OP_LI, rb, gb(g, 32));
        E2(OP_CRCFEED, rb, ri(g, 1, 8));
    }
    int r = REG();
    E1(OP_CRCRD, r);
}

static void cat_crc_light(gen_t *g)
{
    if (rnd(g) < 0.6) {
        int r = REG();
        E2(OP_CRCFEED, r, ri(g, 1, 8));
    } else {
        int r = REG();
        E1(OP_CRCRD, r);
    }
}

static void cat_ser(gen_t *g)
{
    int64_t u = g->o.ser_units[ch(g, g->o.n_units)];
    int ra = REG();
    int rb = reg_ex(g, ra);
    int out_pin = SER_OUT_PINS[ch(g, 14)];
    double cd = rnd(g);
    int diff = (cd < 0.2 && out_pin < 15 && out_pin + 1 != 8 && out_pin + 1 != 9 && out_pin + 1 < 16) ? 1 : 0;
    int64_t clk_gen = ri(g, 0, 1);
    int clk_cand[14], nclk = 0;
    for (int i = 0; i < 14; i++)
        if (SER_OUT_PINS[i] != out_pin && SER_OUT_PINS[i] != out_pin + 1)
            clk_cand[nclk++] = SER_OUT_PINS[i];
    int clk_pin = clk_cand[ch(g, nclk)];
    int64_t linecode = ri(g, 0, 3);
    int rx_en = (g->o.flags & F_SER_RX) && rnd(g) < 0.6;
    int in_pin;
    if (rx_en && out_pin < 8 && rnd(g) < 0.7)
        in_pin = out_pin;
    else
        in_pin = SER_IN_PINS[ch(g, 19)];
    int64_t cfg = out_pin | (in_pin << 5) | (clk_pin << 10) | (1 << 15) | ((int64_t)rx_en << 16) | (clk_gen << 18);
    cfg |= ri(g, 0, 1) << 19;
    cfg |= ri(g, 0, 1) << 20;
    cfg |= ri(g, 0, 1) << 21;
    cfg |= (linecode << 22) | ((int64_t)diff << 24);
    cfg |= ri(g, 0, 1) << 25;
    int64_t per = ri(g, linecode >= 2 ? 0x400 : 0x200, 0x600);
    E2(OP_LI, ra, cfg);
    E2(OP_SCFG, u, ra);
    E2(OP_LI, ra, per);
    E2(OP_SPER, u, ra);
    if (rx_en && in_pin < 8) {
        E2(OP_LI, ra, 0x00FF);
        E1(OP_PINCFG, ra);
    }
    E1(OP_RDTIME, ra);
    E3(OP_ADDI, ra, ra, 8);
    E2(OP_SSTART, u, ra);
    int64_t bits = 0;
    for (int64_t i = 0, n = ri(g, 1, 2); i < n; i++) {
        int64_t nb = ri(g, 1, 32);
        E2(OP_LI, rb, gb(g, 32));
        E3(OP_SOUT, u, rb, nb);
        bits += nb;
    }
    if (rx_en) {
        int64_t nb_rx = ri(g, 1, 32);
        int r = reg_ex(g, ra);
        E3(OP_SIN, r, u, nb_rx);
        bits += nb_rx;
    }
    int64_t wait = (bits + 2) * ((per >> 8) + 1) + 32;
    E1(OP_RDTIME, ra);
    E2(OP_WAITT, ra, wait);
    int r = REG();
    E2(OP_SSTAT, r, u);
    if (rnd(g) < 0.6)
        E1(OP_SSTOP, u);
}

static void cat_ser_slave(gen_t *g)
{
    int64_t m_u = ri(g, 0, 1);
    int64_t s_u = 1 - m_u;
    int64_t abc[3], pool[8];
    rng_sample(&g->r, 8, 3, abc, pool, 8);
    int64_t a = abc[0], b = abc[1], c = abc[2];
    int64_t cpol_m = ri(g, 0, 1);
    int64_t cpha_m = ri(g, 0, 1);
    int64_t cpol_s, cpha_s;
    if (rnd(g) < 0.7) {
        cpol_s = cpol_m;
        cpha_s = cpha_m;
    } else {
        cpol_s = ri(g, 0, 1);
        cpha_s = ri(g, 0, 1);
    }
    int ra = REG();
    int rb = reg_ex(g, ra);
    int64_t cfg_s = c | (b << 5) | (a << 10) | (1 << 15) | (1 << 16) | (1 << 17) | (cpol_s << 19) | (cpha_s << 20);
    cfg_s |= ri(g, 0, 1) << 21;
    int64_t cfg_m = b | (c << 5) | (a << 10) | (1 << 15) | (1 << 16) | (1 << 18) | (cpol_m << 19) | (cpha_m << 20);
    cfg_m |= ri(g, 0, 1) << 21;
    int64_t per = ri(g, 0x200, 0x600);
    E1(OP_SSTOP, s_u);
    E1(OP_SSTOP, m_u);
    E2(OP_LI, ra, 0x00FF);
    E1(OP_PINCFG, ra);
    E2(OP_LI, ra, cfg_s);
    E2(OP_SCFG, s_u, ra);
    E2(OP_SSTART, s_u, 0);
    int64_t nb_s = ri(g, 1, 32);
    E2(OP_LI, rb, gb(g, 32));
    E3(OP_SOUT, s_u, rb, nb_s);
    E2(OP_LI, ra, cfg_m);
    E2(OP_SCFG, m_u, ra);
    E2(OP_LI, ra, per);
    E2(OP_SPER, m_u, ra);
    E1(OP_RDTIME, ra);
    E3(OP_ADDI, ra, ra, 16);
    E2(OP_SSTART, m_u, ra);
    int64_t total = 0;
    for (int64_t i = 0, n = ri(g, 1, 2); i < n; i++) {
        int64_t nb = ri(g, i == 0 ? 3 : 1, 32);
        E2(OP_LI, rb, gb(g, 32));
        E3(OP_SOUT, m_u, rb, nb);
        total += nb;
    }
    int64_t nb_rx = ri(g, 1, total - 2 < 32 ? total - 2 : 32);
    int r1 = reg_ex(g, ra);
    E3(OP_SIN, r1, s_u, nb_rx);
    int64_t nb_m = ri(g, 1, 32);
    int r2 = reg_ex(g, ra);
    E3(OP_SIN, r2, m_u, nb_m);
    int64_t wait = (total + nb_m + 4) * ((per >> 8) + 1) + 32;
    E1(OP_RDTIME, ra);
    E2(OP_WAITT, ra, wait);
    int r3 = REG();
    E2(OP_SSTAT, r3, s_u);
    int r4 = REG();
    E2(OP_SSTAT, r4, m_u);
    E1(OP_SSTOP, s_u);
    E1(OP_SSTOP, m_u);
}

static void cat_sig(gen_t *g)
{
    double c = rnd(g);
    if (c < 0.35) {
        int64_t m = sig_mask(g, g->o.sig_bits, g->o.n_sig);
        E1(OP_SIGSET, m);
        if (g->depth == 0)
            g->sig_known |= (uint64_t)m;
    } else if (c < 0.55 && !g->in_sub) {
        int64_t m = sig_mask(g, g->o.sig_bits, g->o.n_sig);
        E1(OP_SIGCLR, m);
        g->sig_known &= ~(uint64_t)m;
    } else if (c < 0.8 && !g->in_sub) {
        if (g->o.n_wait > 0 && rnd(g) < 0.3) {
            E1(OP_WAITSIG, sig_mask(g, g->o.wait_bits, g->o.n_wait));
            return;
        }
        int clear = rnd(g) < 0.5;
        int op = clear ? OP_WAITSIGC : OP_WAITSIG;
        int64_t m;
        if (g->depth == 0 && g->sig_known) {
            int32_t known[MAXLIST];
            int nk = 0;
            for (int i = 0; i < g->o.n_sig; i++)
                if ((g->sig_known >> g->o.sig_bits[i]) & 1)
                    known[nk++] = g->o.sig_bits[i];
            m = sig_mask(g, known, nk);
            E1(op, m);
        } else {
            m = sig_mask(g, g->o.sig_bits, g->o.n_sig);
            E1(OP_SIGSET, m);
            E1(op, m);
        }
        if (clear)
            g->sig_known &= ~(uint64_t)m;
        else if (g->depth == 0)
            g->sig_known |= (uint64_t)m;
    } else if (c < 0.9) {
        E1(OP_IRQ, ri(g, 1, 255));
    } else {
        int op = ch(g, 2) == 0 ? OP_RDSTAT : OP_RDSTATC;
        int r = REG();
        E1(op, r);
    }
}

static void cat_illegal(gen_t *g)
{
    int64_t word;
    if (rnd(g) < 0.5) {
        int64_t op = UNDEF_OPS[ch(g, 4)];
        word = (op << 26) | gb(g, 26);
    } else {
        int64_t k = ch(g, 5);
        int64_t op = UNDEF_SUBS[k][0], sub = UNDEF_SUBS[k][1];
        int64_t rd = rnd(g) < 0.2 ? 0 : REG();
        word = (op << 26) | (rd << 23);
        word |= gb(g, 3) << 20;
        word |= (sub << 17);
        word |= gb(g, 17);
    }
    E1(OP_WORD, word);
}

static void wait_timeout(gen_t *g, int rt)
{
    E1(OP_RDTIME, rt);
    E3(OP_ADDI, rt, rt, WAIT_TIMEOUTS[ch(g, 13)]);
}

static void watch_filler(gen_t *g, int64_t n)
{
    for (int64_t i = 0; i < n; i++) {
        switch (ch(g, 4)) {
        case 0: cat_nop(g); break;
        case 1: cat_alu_rr(g); break;
        case 2: cat_alu_ri(g); break;
        default: cat_shift(g); break;
        }
    }
}

static void watch_const(gen_t *g)
{
    int p = g->o.stim ? CONST_LOW_PINS_STIM[ch(g, 5)] : CONST_LOW_PINS[ch(g, 10)];
    int rd = REG();
    if (rnd(g) < 0.5) {
        E2(OP_WATCH2, p, 0);
        watch_filler(g, ri(g, 0, 2));
        E2(OP_WAITE, rd, 0);
        if (rnd(g) < 0.5) {
            int r = REG();
            E2(OP_WAITE, r, 0);
        }
    } else {
        E3(OP_WAITP, rd, 0, p | (0 << 5));
    }
    if (rnd(g) < 0.5) {
        int r = REG();
        E1(OP_RDSTAT, r);
    }
}

static void watch_own(gen_t *g)
{
    int uio = rnd(g) < 0.3;
    int64_t p = uio ? ri(g, 0, 7) : UO_PINS[ch(g, 6)];
    int rt = REG();
    int rd = reg_ex(g, rt);
    if (uio) {
        E2(OP_LI, rt, 255);
        E1(OP_PINCFG, rt);
    }
    int64_t level = ri(g, 0, 1);
    E1(level ? OP_SETP : OP_CLRP, (int64_t)1 << p);
    double c = rnd(g);
    int64_t cond;
    if (c < 0.7)
        cond = level == 0 ? 2 : 3;          /* W_RISE : W_FALL */
    else if (c < 0.85)
        cond = level == 0 ? 1 : 0;          /* W_HIGH : W_LOW */
    else
        cond = ri(g, 0, 3);
    int one_shot = rnd(g) < 0.3;
    if (!one_shot)
        E2(OP_WATCH2, p, cond);
    for (int64_t i = 0, n = ri(g, 1, 3); i < n; i++) {
        level = 1 - level;
        int64_t mask = (int64_t)1 << p;
        if (rnd(g) < 0.2)
            mask |= gb(g, 16);
        if (rnd(g) < 0.3) {
            E1(OP_RDTIME, rt);
            E3(OP_ADDI, rt, rt, ri(g, 2, 12));
            E2(level ? OP_SETPT : OP_CLRPT, rt, mask);
            g->used_timed = 1;
        } else {
            E1(level ? OP_SETP : OP_CLRP, mask);
        }
        watch_filler(g, ri(g, 0, 2));
    }
    wait_timeout(g, rt);
    if (one_shot) {
        E3(OP_WAITP, rd, rt, p | (cond << 5));
    } else {
        E2(OP_WAITE, rd, rt);
        if (rnd(g) < 0.3) {
            wait_timeout(g, rt);
            int r = reg_ex(g, rt);
            E2(OP_WAITE, r, rt);
        }
    }
    if (rnd(g) < 0.5) {
        int r = REG();
        E1(OP_RDSTAT, r);
    }
}

static void watch_any(gen_t *g)
{
    int64_t p = WATCH_PINS[ch(g, 29)];
    int64_t cond = ri(g, 0, 3);
    int rt = REG();
    int rd = reg_ex(g, rt);
    int one_shot = rnd(g) < 0.3;
    if (!one_shot) {
        if (rnd(g) < 0.15)
            E1(OP_WATCH1, p | (cond << 5));
        else
            E2(OP_WATCH2, p, cond);
    }
    for (int64_t i = 0, n = ri(g, 0, 3); i < n; i++) {
        if ((g->o.flags & F_PINS) && rnd(g) < 0.6)
            cat_pins(g);
        else
            watch_filler(g, 1);
    }
    wait_timeout(g, rt);
    if (one_shot)
        E3(OP_WAITP, rd, rt, p | (cond << 5));
    else
        E2(OP_WAITE, rd, rt);
    if (rnd(g) < 0.5) {
        int r = REG();
        E1(OP_RDSTAT, r);
    }
}

static void cat_watch(gen_t *g)
{
    double c = rnd(g);
    if (c < 0.25)
        watch_const(g);
    else if (c < 0.65)
        watch_own(g);
    else
        watch_any(g);
}

static void simple(gen_t *g)
{
    int s = g->in_sub ? 1 : 0;
    int cat = g->cats[s][rng_choices_cum(&g->r, g->cum[s], g->ncats[s])];
    if (g->uses[cat]++ == 0)
        g->uses_order[g->nuses++] = cat;
    switch (cat) {
    case CAT_ALU_RR: cat_alu_rr(g); break;
    case CAT_ALU_RI: cat_alu_ri(g); break;
    case CAT_SHIFT: cat_shift(g); break;
    case CAT_LUI: cat_lui(g); break;
    case CAT_LI: cat_li(g); break;
    case CAT_BREV: cat_brev(g); break;
    case CAT_SEXT: cat_sext(g); break;
    case CAT_BFE: cat_bfe(g); break;
    case CAT_NOP: cat_nop(g); break;
    case CAT_MEM: cat_mem(g); break;
    case CAT_PINS: cat_pins(g); break;
    case CAT_TIME: cat_time(g); break;
    case CAT_TIMED: cat_timed(g); break;
    case CAT_FIFO: cat_fifo(g); break;
    case CAT_CRC: cat_crc(g); break;
    case CAT_CRC_LIGHT: cat_crc_light(g); break;
    case CAT_SER: cat_ser(g); break;
    case CAT_SER_SLAVE: cat_ser_slave(g); break;
    case CAT_SIG: cat_sig(g); break;
    case CAT_WATCH: cat_watch(g); break;
    default: cat_illegal(g); break;
    }
}

static void block(gen_t *g, int64_t n)
{
    for (int64_t i = 0; i < n; i++)
        simple(g);
}

static void forward_branch(gen_t *g)
{
    int lab = new_label(g);
    int op = BRANCH11[ch(g, 11)];
    if (op == OP_J) {
        E1(OP_J, lab);
    } else if (op == OP_BBS || op == OP_BBC) {
        int r = REG();
        int64_t bit = ri(g, 0, 31);
        E3(op, r, bit, lab);
    } else if (op == OP_BZ || op == OP_BNZ) {
        int r = REG();
        E2(op, r, lab);
    } else {
        int a = REG();
        int b = REG();
        E3(op, a, b, lab);
    }
    g->depth += 1;
    block(g, ri(g, 1, 4));
    g->depth -= 1;
    E1(OP_LABEL, lab);
}

static void loop_(gen_t *g)
{
    int cnt = REG();
    int lab = new_label(g);
    int64_t n = ri(g, 1, 5);
    E2(OP_LI, cnt, n);
    E1(OP_LABEL, lab);
    int saved[6], nsaved = g->nregs;
    memcpy(saved, g->regs, sizeof saved);
    g->depth += 1;
    g->loop_mult = n;
    int k = 0;                                   /* REGS.remove(cnt): the first occurrence */
    while (k < g->nregs && g->regs[k] != cnt)
        k++;
    for (; k + 1 < g->nregs; k++)
        g->regs[k] = g->regs[k + 1];
    g->nregs -= 1;
    block(g, ri(g, 1, 3));
    memcpy(g->regs, saved, sizeof saved);
    g->nregs = nsaved;
    g->depth -= 1;
    g->loop_mult = 1;
    E2(OP_DJNZ, cnt, lab);
}

static void call_(gen_t *g, const int *subs, int nsubs)
{
    if (nsubs == 0)
        return;
    int idx = (int)ch(g, nsubs);
    int sub = subs[idx];
    g->called_mask |= 1 << idx;
    if (rnd(g) < 0.3) {
        int rx = REG();
        E2(OP_LILAB, rx, sub);
        E2(OP_JALR, 7, rx);
    } else {
        E1(OP_CALL, sub);
    }
}

static void generate(gen_t *g)
{
    int subs[2];
    int nsubs = (int)ri(g, 0, 2);
    for (int i = 0; i < nsubs; i++)
        subs[i] = new_label(g);
    if (g->o.handshake_bit >= 0)
        E1(OP_SIGSET, (int64_t)1 << g->o.handshake_bit);
    int64_t body = g->o.length;
    while (body > 0) {
        double k = rnd(g);
        if (k < 0.65) {
            simple(g);
            body -= 1;
        } else if (k < 0.80) {
            forward_branch(g);
            body -= 3;
        } else if (k < 0.92) {
            loop_(g);
            body -= 3;
        } else {
            call_(g, subs, nsubs);
            body -= 1;
        }
    }
    int drain_emitted = g->used_timed;
    if (drain_emitted) {
        int rt = REG();
        E1(OP_RDTIME, rt);
        E2(OP_WAITT, rt, 64);
    }
    int halt_index = g->nlines;
    E1(OP_HALT, ri(g, 0, 255));
    /* A1: simple() doesn't gate timed/watch on in_sub, so a subroutine can
     * queue a timed output too, but subroutine bodies are only generated
     * here, after the check above and after HALT is already emitted. Track
     * each sub's own used_timed and, once we know whether a *called* one
     * queued anything, splice a drain before the already-emitted HALT.
     * Fixed register (r1, not REG()) so this draws nothing extra and can't
     * perturb any later random content -- mirrors gen.py's Gen.generate(). */
    int sub_timed[2] = {0, 0};
    for (int i = 0; i < nsubs; i++) {
        E1(OP_LABEL, subs[i]);
        g->in_sub = 1;
        g->depth += 1;
        int outer_timed = g->used_timed;
        g->used_timed = 0;
        block(g, ri(g, 1, 4));
        sub_timed[i] = g->used_timed;
        g->used_timed = outer_timed || g->used_timed;
        g->depth -= 1;
        g->in_sub = 0;
        E0(OP_RET);
    }
    if (!drain_emitted) {
        int need = 0;
        for (int i = 0; i < nsubs; i++)
            if ((g->called_mask & (1 << i)) && sub_timed[i])
                need = 1;
        if (need) {
            if (g->nlines + 2 > MAXLINES)
                fg_fail(g->r.jb, FG_UNSUPPORTED);
            memmove(&g->lines[halt_index + 2], &g->lines[halt_index],
                    (size_t)(g->nlines - halt_index) * sizeof(line_t));
            g->lines[halt_index] = (line_t){OP_RDTIME, 1, 0, 0, 0};
            g->lines[halt_index + 1] = (line_t){OP_WAITT, 1, 64, 0, 0};
            g->nlines += 2;
        }
    }
}

/* Gen.__init__ (no draws); the options were validated by the caller */
static void gen_init(gen_t *g, const fg_opts_t *o, fg_jmp_t *jb)
{
    g->o = *o;
    g->r.jb = jb;
    g->r.fail_code = FG_UNSUPPORTED;
    g->ser_slave = (o->flags & F_SER_SLAVE) && o->n_units == 2;
    for (int s = 0; s < 2; s++) {
        static const int base_cat[9] = {CAT_ALU_RR, CAT_ALU_RI, CAT_SHIFT, CAT_LUI, CAT_LI,
                                        CAT_BREV, CAT_SEXT, CAT_BFE, CAT_NOP};
        static const int base_w[9] = {30, 20, 8, 6, 6, 4, 4, 4, 1};
        int n = 0;
        int64_t acc = 0;
#define ADD(c, w) (g->cats[s][n] = (c), acc += (w), g->cum[s][n] = acc, n++)
        for (int i = 0; i < 9; i++)
            ADD(base_cat[i], base_w[i]);
        if (o->flags & F_MEM) ADD(CAT_MEM, 10);
        if (o->flags & F_PINS) ADD(CAT_PINS, 5);
        if (o->flags & F_TIME) ADD(CAT_TIME, 3);
        if (o->flags & F_TIMED) ADD(CAT_TIMED, 4);
        if ((o->flags & F_FIFO) && s == 0) ADD(CAT_FIFO, 5);
        if (o->flags & F_CRC) {
            ADD(CAT_CRC, 3);
            ADD(CAT_CRC_LIGHT, 2);
        }
        if (o->flags & F_SER) ADD(CAT_SER, 3);
        if (g->ser_slave) ADD(CAT_SER_SLAVE, 2);
        if (o->flags & F_SIG) ADD(CAT_SIG, 4);
        if (o->flags & F_WATCH) ADD(CAT_WATCH, 4);
        if (o->flags & F_ILLEGAL) ADD(CAT_ILLEGAL, 1);
#undef ADD
        g->ncats[s] = n;
    }
    g->nlabel = 0;
    g->depth = 0;
    g->in_sub = 0;
    g->used_timed = 0;
    g->called_mask = 0;
    g->h2c_left = o->h2c_words;
    g->c2h_used = 0;
    if (o->quota) {
        g->pop_left = o->quota_pop;
        g->push_left = o->quota_push;
    } else {
        g->pop_left = 0;
        g->push_left = 0;
    }
    g->loop_mult = 1;
    g->sig_known = 0;
    for (int i = 0; i < 6; i++)
        g->regs[i] = i + 1;
    g->nregs = 6;
    memset(g->uses, 0, sizeof g->uses);
    g->nuses = 0;
    g->nlines = 0;
}

/* options a generator can take without leaving int64 / 64-bit masks */
static int opts_ok(const fg_opts_t *o)
{
    const int64_t lim = (int64_t)1 << 62;
    if (o->length <= -lim || o->length >= lim || o->h2c_words <= -lim || o->h2c_words >= lim)
        return 0;
    if (o->quota && (o->quota_pop <= -lim || o->quota_pop >= lim || o->quota_push <= -lim || o->quota_push >= lim))
        return 0;
    if (o->n_units < 0 || o->n_units > MAXLIST || o->n_sig < 0 || o->n_sig > MAXLIST ||
        o->n_wait < 0 || o->n_wait > MAXLIST)
        return 0;
    for (int i = 0; i < o->n_units; i++)
        if (o->ser_units[i] <= -lim || o->ser_units[i] >= lim)
            return 0;
    for (int i = 0; i < o->n_sig; i++)
        if (o->sig_bits[i] < 0 || o->sig_bits[i] > 62)
            return 0;
    for (int i = 0; i < o->n_wait; i++)
        if (o->wait_bits[i] < 0 || o->wait_bits[i] > 62)
            return 0;
    if (o->handshake_bit < -1 || o->handshake_bit > 62)
        return 0;
    return 1;
}

/* ========================================================================== */
/* 4. Text (gen.py's exact output)                                             */
/* ========================================================================== */

typedef struct {
    char *p;
    int64_t n, cap;
    int over;
} sbuf_t;

static void sb_put(sbuf_t *b, const char *s, size_t len)
{
    if (b->over || b->p == NULL || (int64_t)len > b->cap - b->n) {
        b->over = 1;
        return;
    }
    memcpy(b->p + b->n, s, len);
    b->n += (int64_t)len;
}

static void sb_str(sbuf_t *b, const char *s) { sb_put(b, s, strlen(s)); }

static void sb_int(sbuf_t *b, int64_t v)
{
    char t[24];
    int i = 24;
    uint64_t u = v < 0 ? (uint64_t)0 - (uint64_t)v : (uint64_t)v;
    do {
        t[--i] = (char)('0' + (int)(u % 10));
        u /= 10;
    } while (u);
    if (v < 0)
        t[--i] = '-';
    sb_put(b, t + i, (size_t)(24 - i));
}

static void sb_hex8(sbuf_t *b, uint32_t v)
{
    static const char hx[] = "0123456789abcdef";
    char t[10] = {'0', 'x'};
    for (int i = 0; i < 8; i++)
        t[2 + i] = hx[(v >> (28 - 4 * i)) & 0xF];
    sb_put(b, t, 10);
}

static void sb_reg(sbuf_t *b, int64_t r)
{
    sb_put(b, "r", 1);
    sb_int(b, r);
}

static void sb_label(sbuf_t *b, const char *prefix, int64_t n)
{
    sb_str(b, prefix);
    sb_int(b, n);
}

/* "; generated by test/cosim/gen.py\n" + "\n".join(lines) + "\n" */
static void format_gen(sbuf_t *b, const gen_t *g, const char *prefix)
{
    sb_str(b, "; generated by test/cosim/gen.py\n");
    for (int i = 0; i < g->nlines && !b->over; i++) {
        const line_t *l = &g->lines[i];
        if (l->op == OP_LABEL) {
            sb_label(b, prefix, l->a);
            sb_put(b, ":\n", 2);
            continue;
        }
        sb_put(b, "        ", 8);
        if (l->op == OP_LI) {
            sb_str(b, "li ");
            sb_reg(b, l->a);
            sb_put(b, ", ", 2);
            sb_int(b, l->b);
        } else if (l->op == OP_LILAB) {
            sb_str(b, "li ");
            sb_reg(b, l->a);
            sb_put(b, ", (", 3);
            sb_label(b, prefix, l->b);
            sb_str(b, " >> 2)");
        } else if (l->op == OP_WORD) {
            sb_str(b, ".word ");
            sb_hex8(b, (uint32_t)l->a);
        } else {
            const opdef_t *d = &OPDEF[l->op];
            const int64_t v[4] = {l->a, l->b, l->c, l->d};
            int vi = 0;
            sb_str(b, d->name);
            for (int s = 0; s < d->n; s++) {
                sb_put(b, s ? ", " : " ", s ? 2 : 1);
                int64_t x = v[vi++];
                switch (d->s[s]) {
                case S_RD:
                case S_RS:
                case S_RT:
                    sb_reg(b, x);
                    break;
                case S_MEM:
                    sb_put(b, "[", 1);
                    sb_reg(b, x);
                    sb_put(b, " + ", 3);
                    sb_int(b, v[vi++]);
                    sb_put(b, "]", 1);
                    break;
                case S_L16:
                case S_L11:
                case S_LT:
                    sb_label(b, prefix, x);
                    break;
                default:
                    sb_int(b, x);
                    break;
                }
            }
        }
        sb_put(b, "\n", 1);
    }
}

/* ========================================================================== */
/* 5. The encoder (tools/tempo/asm.py for these lines)                         */
/* ========================================================================== */

typedef struct {
    int32_t laddr[MAXLINES + 1];       /* label number -> word address (-1: not yet) */
    uint8_t lsize[MAXLINES];           /* pass-1 size of each line */
} enc_t;

/* asm._li_word_count */
static int li_count(int64_t v)
{
    if (-32768 <= v && v <= 32767)
        return 1;
    if (0 <= v && v <= 0xFFFF)          /* (v & 0xFFFFFFFF) <= 0xFFFF for v in the li range */
        return 1;
    return 2;
}

/* asm._li_words with the pass-1 size (2 forces LUI + ORI) */
static int li_words(uint32_t *w, int rd, int64_t v, int size)
{
    uint32_t u = (uint32_t)((uint64_t)v & 0xFFFFFFFFu);
    if (size == 1) {
        if (-32768 <= v && v <= 32767) {
            w[0] = 0x40000000u | ((uint32_t)rd << 23) | (u & 0xFFFFu);
            return 1;
        }
        w[0] = 0x48000000u | ((uint32_t)rd << 23) | u;
        return 1;
    }
    w[0] = 0x5c000000u | ((uint32_t)rd << 23) | (u >> 16);
    w[1] = 0x48000000u | ((uint32_t)rd << 23) | ((uint32_t)rd << 20) | (u & 0xFFFFu);
    return 2;
}

#define CHK(cond)                                   \
    do {                                            \
        if (!(cond))                                \
            fg_fail(jb, FG_UNSUPPORTED);            \
    } while (0)

static uint32_t encode_line(const line_t *l, int64_t pc, const int32_t *laddr, int nlabel, fg_jmp_t *jb)
{
    const opdef_t *d = &OPDEF[l->op];
    const int64_t v[4] = {l->a, l->b, l->c, l->d};
    uint32_t w = d->base;
    int vi = 0;
    for (int s = 0; s < d->n; s++) {
        int64_t x = v[vi++];
        switch (d->s[s]) {
        case S_RD:
            CHK(0 <= x && x <= 7);
            w |= (uint32_t)x << 23;
            break;
        case S_RS:
            CHK(0 <= x && x <= 7);
            w |= (uint32_t)x << 20;
            break;
        case S_RT:
            CHK(0 <= x && x <= 7);
            w |= (uint32_t)x << 17;
            break;
        case S_U:
            CHK(x == 0 || x == 1);
            w |= (uint32_t)x << 16;
            break;
        case S_S16:
            CHK(-32768 <= x && x <= 32767);
            w |= (uint32_t)x & 0xFFFFu;
            break;
        case S_U16:
        case S_RAW:
            CHK(0 <= x && x <= 0xFFFF);
            w |= (uint32_t)x;
            break;
        case S_U8:
            CHK(0 <= x && x <= 0xFF);
            w |= (uint32_t)x;
            break;
        case S_U5:
        case S_POS:
        case S_PIN:
        case S_BIT:
            CHK(0 <= x && x <= 31);
            w |= (uint32_t)x;
            break;
        case S_NB:
            CHK(1 <= x && x <= 32);
            w |= (uint32_t)(x - 1);
            break;
        case S_N8:
            CHK(1 <= x && x <= 8);
            w |= (uint32_t)x;
            break;
        case S_WID:
            CHK(1 <= x && x <= 32);
            w |= (uint32_t)(x - 1) << 5;
            break;
        case S_COND:
            CHK(0 <= x && x <= 3);
            w |= ((uint32_t)x << 5) | 0x80u;
            break;
        case S_MEM: {
            int64_t imm = v[vi++];
            CHK(0 <= x && x <= 7);
            CHK(-32768 <= imm && imm <= 32767);
            w |= ((uint32_t)x << 20) | ((uint32_t)imm & 0xFFFFu);
            break;
        }
        case S_L16:
        case S_L11:
        case S_LT: {
            CHK(1 <= x && x <= nlabel && laddr[x] >= 0);
            int64_t t = laddr[x];
            if (d->s[s] == S_LT) {
                CHK(0 <= t && t < MEM_WORDS);
                w |= (uint32_t)t;
            } else {
                int64_t off = t - (pc + 1);
                if (d->s[s] == S_L16) {
                    CHK(-32768 <= off && off <= 32767);
                    w |= (uint32_t)off & 0xFFFFu;
                } else {
                    CHK(-1024 <= off && off <= 1023);
                    w |= ((uint32_t)off & 0x7FFu) << 5;
                }
            }
            break;
        }
        default:
            CHK(0);
        }
    }
    return w;
}

/* One generator's lines at word address org (asm.py: pass 1 sizes and places
 * labels, "program exceeds memory size" past 1024 words; pass 2 encodes).
 * Writes at most MEM_WORDS - org words to out; returns the word count. */
static int encode_gen(enc_t *e, const gen_t *g, int org, uint32_t *out, fg_jmp_t *jb)
{
    CHK(g->nlabel <= MAXLINES && g->nlines <= MAXLINES);
    for (int i = 0; i <= g->nlabel; i++)
        e->laddr[i] = -1;
    int64_t cur = org;
    for (int i = 0; i < g->nlines; i++) {
        const line_t *l = &g->lines[i];
        int sz;
        if (l->op == OP_LABEL) {
            CHK(1 <= l->a && l->a <= g->nlabel && e->laddr[l->a] < 0);
            e->laddr[l->a] = (int32_t)cur;
            sz = 0;
        } else if (l->op == OP_LI) {
            CHK(-0x80000000LL <= l->b && l->b <= 0xFFFFFFFFLL);
            sz = li_count(l->b);
        } else if (l->op == OP_LILAB) {
            CHK(1 <= l->b && l->b <= g->nlabel);
            sz = e->laddr[l->b] >= 0 ? li_count(e->laddr[l->b]) : 2;
        } else {
            sz = 1;
        }
        e->lsize[i] = (uint8_t)sz;
        cur += sz;
        CHK(cur <= MEM_WORDS);
    }
    cur = org;
    for (int i = 0; i < g->nlines; i++) {
        const line_t *l = &g->lines[i];
        uint32_t *w = out + (cur - org);
        switch (l->op) {
        case OP_LABEL:
            break;
        case OP_LI:
            CHK(0 <= l->a && l->a <= 7);
            li_words(w, (int)l->a, l->b, e->lsize[i]);
            break;
        case OP_LILAB:
            CHK(0 <= l->a && l->a <= 7 && e->laddr[l->b] >= 0);
            li_words(w, (int)l->a, e->laddr[l->b], e->lsize[i]);
            break;
        case OP_WORD:
            w[0] = (uint32_t)((uint64_t)l->a & 0xFFFFFFFFu);
            break;
        default:
            w[0] = encode_line(l, cur, e->laddr, g->nlabel, jb);
            break;
        }
        cur += e->lsize[i];
    }
    return (int)(cur - org);
}

/* ========================================================================== */
/* 6. API                                                                      */
/* ========================================================================== */

typedef struct {
    int32_t status;
    int32_t err_value;                 /* FG_ERR_N0: n0; FG_ERR_IMAGE: image length */
    int32_t nwords;
    int32_t n0;
    int32_t nuses;
    int32_t enc_status;                /* fg_gen_text: the encoding's status */
    int64_t ntext;
    uint32_t words[MEM_WORDS];
    uint32_t h2c[FG_H2C_MAX];
    int32_t uses[2 * NCAT][2];         /* (category | thread << 8, count), first-use order */
} fg_result_t;

typedef struct {
    gen_t g[2];
    enc_t e;
    uint32_t tw[2][MEM_WORDS];
} ws_t;

FG_EXPORT int32_t fg_abi(void) { return FG_ABI; }
FG_EXPORT int64_t fg_workspace_size(void) { return (int64_t)sizeof(ws_t) + 64; }
FG_EXPORT int64_t fg_result_size(void) { return (int64_t)sizeof(fg_result_t); }
FG_EXPORT int64_t fg_opts_size(void) { return (int64_t)sizeof(fg_opts_t); }
FG_EXPORT int32_t fg_maxlist(void) { return MAXLIST; }
FG_EXPORT int32_t fg_h2c_max(void) { return FG_H2C_MAX; }
FG_EXPORT int32_t fg_ncat(void) { return NCAT; }

FG_EXPORT const char *fg_cat_name(int32_t i)
{
    static const char *const names[NCAT] = {
        "alu_rr", "alu_ri", "shift", "lui", "li", "brev", "sext", "bfe", "nop", "mem", "pins",
        "time", "timed", "fifo", "crc", "crc_light", "ser", "ser_slave", "sig", "watch", "illegal"};
    return (i >= 0 && i < NCAT) ? names[i] : "";
}

/* the op table, for the test's comparison with isa.BY_MNEMONIC */
FG_EXPORT int32_t fg_nops(void) { return NOPS; }
FG_EXPORT const char *fg_op_name(int32_t i) { return (i >= 0 && i < NOPS) ? OPDEF[i].name : ""; }
FG_EXPORT uint32_t fg_op_base(int32_t i) { return (i >= 0 && i < NOPS) ? OPDEF[i].base : 0; }
FG_EXPORT int32_t fg_op_nslots(int32_t i) { return (i >= 0 && i < NOPS) ? OPDEF[i].n : -1; }

static ws_t *ws_of(void *p)
{
    uintptr_t a = ((uintptr_t)p + 63) & ~(uintptr_t)63;
    return (ws_t *)a;
}

static void put_uses(fg_result_t *out, const gen_t *g, int thread)
{
    for (int i = 0; i < g->nuses && out->nuses < 2 * NCAT; i++) {
        int c = g->uses_order[i];
        out->uses[out->nuses][0] = c | (thread << 8);
        out->uses[out->nuses][1] = (int32_t)g->uses[c];
        out->nuses++;
    }
}

static int64_t floordiv2(int64_t x) { return x >= 0 ? x / 2 : -((-x + 1) / 2); }

/*
 * lanes.pipeline.make_program(seed, length, ops, h2c_words, threads, stim_on).
 *
 * seed: the seed when keys == NULL (every int64); otherwise only its parity
 * (seed % 2) is used and keys holds the four seeding keys abs(seed),
 * abs(seed ^ 0x7E1), abs(seed ^ 0xF1F0), abs(seed ^ 0x5EED) as little-endian
 * 32-bit words, keylens[4] words each, concatenated.  threads: 1 = one thread,
 * anything else the two-thread layout (as make_program's `if threads == 1`).
 * text (optional, textcap bytes): make_program's `src`.
 * Returns out->status: FG_OK, FG_ERR_N0 / FG_ERR_IMAGE (make_program's
 * AssertionError; err_value is the length in its message), FG_UNSUPPORTED,
 * FG_TEXT_OVERFLOW.
 */
FG_EXPORT int32_t fg_make_program(int64_t seed, const uint32_t *keys, const int32_t *keylens,
                                  int64_t length, int32_t flags, int64_t h2c_words, int32_t threads,
                                  int32_t stim, void *workspace, fg_result_t *out, char *text, int64_t textcap)
{
    ws_t *ws = ws_of(workspace);
    fg_jmp_t jb;
    out->status = FG_UNSUPPORTED;
    out->err_value = 0;
    out->nwords = 0;
    out->n0 = 0;
    out->nuses = 0;
    out->enc_status = FG_UNSUPPORTED;
    out->ntext = 0;
    if (sigsetjmp(jb.jb, 0) != 0) {
        out->status = jb.code;
        return jb.code;
    }
    const int64_t lim = (int64_t)1 << 62;
    if (length <= -lim || length >= lim || h2c_words < 0 || h2c_words > FG_H2C_MAX)
        fg_fail(&jb, FG_UNSUPPORTED);
    if (keys != NULL)
        for (int i = 0; i < 4; i++)
            if (keylens[i] < 0)
                fg_fail(&jb, FG_UNSUPPORTED);
    /* the seeding keys: abs(seed), abs(seed ^ 0x7E1), abs(seed ^ 0xF1F0), abs(seed ^ 0x5EED) */
    const uint32_t *key[4];
    size_t klen[4];
    uint32_t k64[4][2];
    if (keys != NULL) {
        const uint32_t *p = keys;
        for (int i = 0; i < 4; i++) {
            key[i] = p;
            klen[i] = (size_t)keylens[i];
            p += keylens[i];
        }
    } else {
        static const int64_t xors[4] = {0, 0x7E1, 0xF1F0, 0x5EED};
        for (int i = 0; i < 4; i++) {
            klen[i] = key_i64(k64[i], seed ^ xors[i]);
            key[i] = k64[i];
        }
    }

    fg_opts_t o;
    memset(&o, 0, sizeof o);
    o.phase_exact = 1;
    o.stim = stim ? 1 : 0;
    o.blocking_fifo = 1;
    o.handshake_bit = -1;
    gen_t *g0 = &ws->g[0], *g1 = &ws->g[1];
    int two = threads != 1;
    int n0, nwords;
    /* random.Random(seed ^ 0x5EED), the H2C words' generator, is seeded with the
     * others (it is only drawn from once the layout checks pass: unobservable) */
    rng_t h;
    h.jb = &jb;
    h.fail_code = FG_UNSUPPORTED;

    if (!two) {
        o.length = length;
        o.h2c_words = h2c_words;
        o.flags = flags;
        o.n_units = 2;
        o.ser_units[0] = 0;
        o.ser_units[1] = 1;
        o.n_sig = 8;
        for (int i = 0; i < 8; i++)
            o.sig_bits[i] = i;
        gen_init(g0, &o, &jb);
        mt_t *ms[2] = {&g0->r.mt, &h.mt};
        const uint32_t *mk[2] = {key[0], key[3]};
        const size_t ml[2] = {klen[0], klen[3]};
        mt_seed_many(ms, mk, ml, h2c_words > 0 ? 2 : 1);
        generate(g0);
    } else {
        fg_opts_t o1;
        rng_t q;                                /* random.Random(seed ^ 0xF1F0): the quota split */
        q.jb = &jb;
        q.fail_code = FG_UNSUPPORTED;
        int even = (seed & 1) == 0;             /* seed % 2 == 0 */
        {
            mt_t *ms[4] = {&g0->r.mt, &g1->r.mt, &q.mt, &h.mt};
            const uint32_t *mk[4] = {key[0], key[1], key[2], key[3]};
            size_t ml[4] = {klen[0], klen[1], klen[2], klen[3]};
            if (!even) {
                ms[2] = &h.mt;
                mk[2] = key[3];
                ml[2] = klen[3];
            }
            mt_seed_many(ms, mk, ml, 2 + even + (h2c_words > 0));
        }
        o.flags = flags & ~F_SER_SLAVE;
        if (even) {                             /* per-thread FIFO quotas */
            int64_t nq = rng_randint(&q, 0, h2c_words);
            o.quota = 1;
            o1 = o;
            o.quota_pop = nq;
            o.quota_push = FIFO_DEPTH / 2;
            o1.quota_pop = h2c_words - nq;
            o1.quota_push = FIFO_DEPTH - FIFO_DEPTH / 2;
        } else {
            o.blocking_fifo = 0;
            o1 = o;
        }
        o.length = length;
        o.h2c_words = h2c_words;
        o.n_units = 1;
        o.ser_units[0] = 0;
        o.n_sig = 3;
        o.sig_bits[0] = 0;
        o.sig_bits[1] = 1;
        o.sig_bits[2] = 2;
        o.handshake_bit = 3;
        o.n_wait = 1;
        o.wait_bits[0] = 7;
        int64_t half = floordiv2(length);
        o1.length = half > 8 ? half : 8;
        o1.h2c_words = 0;
        o1.n_units = 1;
        o1.ser_units[0] = 1;
        o1.n_sig = 3;
        o1.sig_bits[0] = 4;
        o1.sig_bits[1] = 5;
        o1.sig_bits[2] = 6;
        o1.handshake_bit = 7;
        o1.n_wait = 1;
        o1.wait_bits[0] = 3;
        gen_init(g0, &o, &jb);
        gen_init(g1, &o1, &jb);
        generate(g0);
        generate(g1);
    }

    if (text != NULL) {
        sbuf_t b = {text, 0, textcap, 0};
        format_gen(&b, g0, "L");
        if (two) {
            sb_str(&b, "\n.org 0x200\n");
            format_gen(&b, g1, "T1L");
        }
        if (b.over)
            fg_fail(&jb, FG_TEXT_OVERFLOW);
        out->ntext = b.n;
    }

    put_uses(out, g0, 0);
    if (two)
        put_uses(out, g1, 1);

    if (!two) {
        n0 = encode_gen(&ws->e, g0, 0, out->words, &jb);
        nwords = n0;
    } else {
        n0 = encode_gen(&ws->e, g0, 0, ws->tw[0], &jb);
        int n1 = encode_gen(&ws->e, g1, T1_ORG, ws->tw[1], &jb);
        out->n0 = n0;
        if (n0 > T1_ORG) {
            out->err_value = n0;
            fg_fail(&jb, FG_ERR_N0);
        }
        memcpy(out->words, ws->tw[0], (size_t)n0 * sizeof(uint32_t));
        memset(out->words + n0, 0, (size_t)(T1_ORG - n0) * sizeof(uint32_t));
        memcpy(out->words + T1_ORG, ws->tw[1], (size_t)n1 * sizeof(uint32_t));
        nwords = T1_ORG + n1;
    }
    out->n0 = n0;
    out->nwords = nwords;
    if (nwords > DATA_WORD0) {
        out->err_value = nwords;
        fg_fail(&jb, FG_ERR_IMAGE);
    }
    for (int64_t i = 0; i < h2c_words; i++)
        out->h2c[i] = (uint32_t)rng_bits(&h, 32);
    out->status = FG_OK;
    return FG_OK;
}

/* asm.py reads the line `<prefix>N:` as the label <prefix>N, and <prefix>N in
 * an operand as that symbol, when <prefix>N is one of its names
 * (_LABEL_RE / _IDENT_RE: [A-Za-z_.$][A-Za-z0-9_.$]*); N is decimal digits, so:
 * when the prefix is such a name.  With any other prefix asm.py may reject the
 * text, read it as other statements ("X:nop;" makes each label line a label X
 * and a nop) or, with leading blanks, as the same labels; encode_gen places
 * labels by number and cannot tell which, so it declines. */
static int label_prefix_ok(const char *p)
{
    for (int i = 0; p[i]; i++) {
        unsigned char c = (unsigned char)p[i];
        int alpha = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '_' || c == '.' || c == '$';
        if (!alpha && !(i > 0 && c >= '0' && c <= '9'))
            return 0;
    }
    return p[0] != 0;
}

/*
 * One Gen with any constructor arguments: Gen(seed, **opts).generate() as text
 * (label_prefix given here, NUL-terminated bytes) and its uses; also the words
 * asm.py assembles the text to at address 0 (out->enc_status FG_OK, or
 * FG_UNSUPPORTED when the reference would reject it or this encoder cannot
 * tell: labels whose prefix is not an asm name (label_prefix_ok), a program
 * asm.py rejects).
 */
FG_EXPORT int32_t fg_gen_text(const fg_opts_t *opts, const uint32_t *key, int32_t nkey, const char *prefix,
                              void *workspace, fg_result_t *out, char *text, int64_t textcap)
{
    ws_t *ws = ws_of(workspace);
    fg_jmp_t jb;
    out->status = FG_UNSUPPORTED;
    out->nwords = 0;
    out->n0 = 0;
    out->nuses = 0;
    out->ntext = 0;
    out->enc_status = FG_UNSUPPORTED;
    if (sigsetjmp(jb.jb, 0) != 0) {
        out->status = jb.code;
        return jb.code;
    }
    if (!opts_ok(opts) || nkey < 0)
        fg_fail(&jb, FG_UNSUPPORTED);
    gen_t *g = &ws->g[0];
    gen_init(g, opts, &jb);
    {
        mt_t *ms[1] = {&g->r.mt};
        const uint32_t *mk[1] = {key};
        size_t ml[1] = {(size_t)nkey};
        mt_seed_many(ms, mk, ml, 1);
    }
    generate(g);
    sbuf_t b = {text, 0, textcap, 0};
    format_gen(&b, g, prefix);
    if (b.over)
        fg_fail(&jb, FG_TEXT_OVERFLOW);
    out->ntext = b.n;
    put_uses(out, g, 0);
    out->status = FG_OK;
    if (g->nlabel > 0 && !label_prefix_ok(prefix))
        return FG_OK;                           /* enc_status stays FG_UNSUPPORTED */
    {
        fg_jmp_t jb2;
        if (sigsetjmp(jb2.jb, 0) != 0) {
            out->enc_status = jb2.code;
            return FG_OK;
        }
        int n = encode_gen(&ws->e, g, 0, out->words, &jb2);
        out->nwords = n;
        out->n0 = n;
        out->enc_status = FG_OK;
    }
    return FG_OK;
}

/* random.Random(key_t).getstate()[1] for n keys at once (the tests check the
 * interleaved seeding): keys concatenated, klen[t] words each (0 means [0]),
 * states: n * 625 words */
FG_EXPORT int32_t fg_seed_states(const uint32_t *keys, const int32_t *klen, int32_t n, uint32_t *states)
{
    mt_t st[16];
    mt_t *ms[16];
    const uint32_t *mk[16];
    size_t ml[16];
    if (n < 0 || n > 16)
        return -1;
    const uint32_t *p = keys;
    for (int t = 0; t < n; t++) {
        if (klen[t] < 0)
            return -1;
        ms[t] = &st[t];
        mk[t] = p;
        ml[t] = (size_t)klen[t];
        p += klen[t];
    }
    mt_seed_many(ms, mk, ml, n);
    for (int t = 0; t < n; t++) {
        memcpy(states + 625 * t, st[t].mt, sizeof st[t].mt);
        states[625 * t + MT_N] = (uint32_t)st[t].index;
    }
    return n;
}

/*
 * random.Random(key) driven by a script of calls, for the tests.  Each entry is
 * an op code followed by its arguments; results are appended to out:
 *   0            genrand_uint32               -> 1 value
 *   1            random()                     -> 1 value (the double's bits)
 *   2 k          getrandbits(k), 0 <= k <= 64 -> 1 value (uint64 bits)
 *   3 k          getrandbits(k), any k >= 0   -> ceil(k / 32) little-endian words
 *   4 n          _randbelow(n) (uint64 n)     -> 1 value
 *   5 a b        randint(a, b)                -> 1 value
 *   6 n          choice(seq of length n)      -> the index
 *   7 n w... k   choices(range(n), weights=w, k=k) -> k indices
 *   8 n k        sample(range(n), k)          -> k values
 *   9 a b s      randrange(a, b, s)           -> 1 value
 *  10 n          shuffle(list(range(n)))      -> n values
 *  11 n k        choices(range(n), k=k)       -> k indices
 *  12 a          randrange(a)                 -> 1 value
 * Returns the number of values, -FG_RAISES when a call raises (the Python call
 * raises ValueError / IndexError; the state is then that after the calls
 * before it), -2 on a malformed script, out overflow or a call beyond this
 * port's ranges (such as randint over 2**64 values, which Python answers).
 * state (625 words, may be NULL): getstate()[1] afterwards.
 */
/* fg_rng_script's loop: runs the script on *r, the caller's generator, so
 * that its state is well defined after a raising call unwinds (C11 7.13.2.1p3
 * leaves the changed automatic objects of the function that called sigsetjmp
 * indeterminate; this function reads none of its own after the jump) */
__attribute__((noinline)) static int64_t rng_run_script(rng_t *r, const int64_t *script, int64_t nscript,
                                                        int64_t *out, int64_t outcap)
{
    fg_jmp_t jb;
    int64_t no = 0;
    r->jb = &jb;
    r->fail_code = FG_RAISES;
    if (sigsetjmp(jb.jb, 0) != 0)
        return -FG_RAISES;
    int64_t i = 0;
#define NEED(k)                          \
    do {                                 \
        if (i + (k) > nscript)           \
            return -2;                   \
    } while (0)
#define PUT(v)                           \
    do {                                 \
        if (no >= outcap)                \
            return -2;                   \
        out[no++] = (int64_t)(v);        \
    } while (0)
    while (i < nscript) {
        int64_t op = script[i++];
        switch (op) {
        case 0:
            PUT(mt_u32(&r->mt));
            break;
        case 1: {
            double x = rng_random(r);
            int64_t bits;
            memcpy(&bits, &x, 8);
            PUT(bits);
            break;
        }
        case 2: {
            NEED(1);
            int64_t k = script[i++];
            if (k < 0)
                rng_raise(r);
            if (k > 64) {
                return -2;
            }
            PUT(rng_bits(r, (int)k));
            break;
        }
        case 3: {
            NEED(1);
            int64_t k = script[i++];
            if (k < 0)
                rng_raise(r);
            if (k > (int64_t)1 << 24) {
                return -2;
            }
            if (k == 0)
                break;
            if (k <= 32) {
                PUT(mt_u32(&r->mt) >> (32 - k));
                break;
            }
            for (int64_t left = k; left > 0; left -= 32) {
                uint32_t x = mt_u32(&r->mt);
                if (left < 32)
                    x >>= (32 - left);
                PUT(x);
            }
            break;
        }
        case 4: {
            NEED(1);
            PUT(rng_below(r, (uint64_t)script[i++]));
            break;
        }
        case 5: {
            NEED(2);
            int64_t a = script[i], b = script[i + 1];
            i += 2;
            if (b >= a && (uint64_t)b - (uint64_t)a + 1u == 0) {
                return -2;                /* a 2**64-wide range: Python draws, rng_randint cannot */
            }
            PUT(rng_randint(r, a, b));
            break;
        }
        case 6: {
            NEED(1);
            PUT(rng_choice(r, script[i++]));
            break;
        }
        case 7: {
            NEED(1);
            int64_t n = script[i++];
            if (n < 0 || n > 4096) {
                return -2;
            }
            NEED(n + 1);
            int64_t cum[4096 + 1];
            int64_t acc = 0;
            for (int64_t t = 0; t < n; t++) {
                int64_t w = script[i + t];
                if (w < -((int64_t)1 << 40) || w > ((int64_t)1 << 40)) {
                    return -2;
                }
                acc += w;
                if (acc < -((int64_t)1 << 53) || acc > ((int64_t)1 << 53)) {
                    return -2;
                }
                cum[t] = acc;
            }
            i += n;
            int64_t k = script[i++];
            if (k < 0) {
                return -2;
            }
            /* choices: the cum check (total <= 0 raises) comes before any draw */
            if (n == 0 || !((double)cum[n - 1] > 0.0))
                rng_raise(r);
            for (int64_t t = 0; t < k; t++)
                PUT(rng_choices_cum(r, cum, (int)n));
            break;
        }
        case 8: {
            NEED(2);
            int64_t n = script[i], k = script[i + 1];
            i += 2;
            if (n < 0)
                n = 0;                      /* len(range(n)) */
            if (k < 0 || k > n)
                rng_raise(r);
            if (k > SAMPLE_MAX || n > ((int64_t)1 << 62) || (n <= sample_setsize(k) && n > SAMPLE_MAX)) {
                return -2;
            }
            int64_t res[SAMPLE_MAX], pool[SAMPLE_MAX];
            rng_sample(r, n, k, res, pool, SAMPLE_MAX);
            for (int64_t t = 0; t < k; t++)
                PUT(res[t]);
            break;
        }
        case 9: {
            NEED(3);
            int64_t a = script[i], b = script[i + 1], st = script[i + 2];
            i += 3;
            const int64_t lim = (int64_t)1 << 61;
            if (a <= -lim || a >= lim || b <= -lim || b >= lim || st <= -lim || st >= lim) {
                return -2;
            }
            int64_t width = b - a;
            if (st == 1) {
                if (width <= 0)
                    rng_raise(r);
                PUT(a + (int64_t)rng_below(r, (uint64_t)width));
                break;
            }
            int64_t n;
            if (st > 0) {
                int64_t num = width + st - 1;
                n = num >= 0 ? num / st : -((-num + st - 1) / st);
            } else if (st < 0) {
                int64_t num = width + st + 1, den = st;          /* floor(num / den), den < 0 */
                n = num <= 0 ? (-num) / (-den) : -((num + (-den) - 1) / (-den));
            } else {
                rng_raise(r);                   /* zero step */
                n = 0;
            }
            if (n <= 0)
                rng_raise(r);
            PUT(a + st * (int64_t)rng_below(r, (uint64_t)n));
            break;
        }
        case 10: {
            NEED(1);
            int64_t n = script[i++];
            if (n < 0 || n > 4096) {
                return -2;
            }
            int64_t x[4096];
            for (int64_t t = 0; t < n; t++)
                x[t] = t;
            for (int64_t t = n - 1; t > 0; t--) {
                int64_t j = (int64_t)rng_below(r, (uint64_t)(t + 1));
                int64_t tmp = x[t];
                x[t] = x[j];
                x[j] = tmp;
            }
            for (int64_t t = 0; t < n; t++)
                PUT(x[t]);
            break;
        }
        case 11: {
            NEED(2);
            int64_t n = script[i], k = script[i + 1];
            i += 2;
            if (n < 0 || n > ((int64_t)1 << 53) || k < 0) {
                return -2;
            }
            /* population[floor(random() * n)]: an empty population raises IndexError on the first pick */
            for (int64_t t = 0; t < k; t++) {
                double x = rng_random(r) * (double)n;
                if (n == 0)
                    rng_raise(r);
                PUT((int64_t)x);
            }
            break;
        }
        case 12: {
            NEED(1);
            int64_t a = script[i++];
            if (a <= 0)
                rng_raise(r);
            PUT(rng_below(r, (uint64_t)a));
            break;
        }
        default:
            return -2;
        }
    }
#undef NEED
#undef PUT
    return no;
}

static void rng_put_state(const rng_t *r, uint32_t *state)
{
    if (state != NULL) {
        memcpy(state, r->mt.mt, sizeof r->mt.mt);
        state[MT_N] = (uint32_t)r->mt.index;
    }
}

FG_EXPORT int64_t fg_rng_script(const uint32_t *key, int32_t nkey, const int64_t *script, int64_t nscript,
                                int64_t *out, int64_t outcap, uint32_t *state)
{
    rng_t rs;
    if (nkey < 0)
        return -2;
    mt_t *ms[1] = {&rs.mt};
    const uint32_t *mk[1] = {key};
    size_t ml[1] = {(size_t)nkey};
    mt_seed_many(ms, mk, ml, 1);
    int64_t n = rng_run_script(&rs, script, nscript, out, outcap);
    rng_put_state(&rs, state);
    return n;
}

/* fg_rng_script from a given state (getstate()[1]: 624 words and the index
 * 0..624, as setstate takes it) instead of a seed: the tests place chosen
 * outputs next in the stream */
FG_EXPORT int64_t fg_rng_script_state(const uint32_t *state_in, const int64_t *script, int64_t nscript,
                                      int64_t *out, int64_t outcap, uint32_t *state)
{
    rng_t rs;
    if (state_in[MT_N] > MT_N)
        return -2;
    memcpy(rs.mt.mt, state_in, sizeof rs.mt.mt);
    rs.mt.index = (int32_t)state_in[MT_N];
    int64_t n = rng_run_script(&rs, script, nscript, out, outcap);
    rng_put_state(&rs, state);
    return n;
}
