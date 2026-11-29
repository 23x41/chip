/*
 * cpurun - native x86-64 code execution sandbox for chip.py
 *
 * Modes (argv[1]):
 *   exec            read a binary request on stdin, run code in a ptrace'd
 *                   child (single-step trace / free run / benchmark) and write
 *                   a binary result on stdout.
 *   cpuid           dump every CPUID leaf/subleaf as text.
 *   cpuid L S [cpu] execute one CPUID (optionally pinned to a logical cpu).
 *
 * Build: gcc -O2 -mno-red-zone -o cpurun cpurun.c
 */
#define _GNU_SOURCE
#include <cpuid.h>
#include <elf.h>
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/ptrace.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <sys/user.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <x86intrin.h>

#define CODE_BASE 0x10000000UL
#define CODE_SIZE 0x10000UL
#define MEM_BASE 0x20000000UL
#define MEM_SIZE 0x10000UL
#define OUT_MAX 0x10000
#define MAGIC 0x50494843u /* "CHIP" */

enum { M_TRACE = 0, M_RUN = 1, M_BENCH = 2 };
enum { ST_OK = 0, ST_FAULT, ST_EXIT, ST_STEPLIMIT, ST_TIMEOUT, ST_BREAK, ST_KILLED, ST_ERROR };

#pragma pack(push, 1)
struct request {
    uint32_t magic, mode, maxsteps, timeout_ms, iters, codelen;
    uint64_t regs[18]; /* rax rbx rcx rdx rsi rdi rbp rsp r8-r15 rip rflags */
    uint8_t xmm[16][16];
    uint8_t ymmh[16][16];
    uint32_t mxcsr, pad;
    uint8_t mem[MEM_SIZE];
};
struct result {
    uint32_t status, sig;
    int32_t si_code, exitcode;
    uint64_t fault_addr;
    uint32_t steps, outlen;
    uint64_t regs[18];
    uint8_t xmm[16][16];
    uint8_t ymmh[16][16];
    uint32_t mxcsr;
    uint16_t fcw, fsw;
    uint8_t st[8][16];
    uint32_t mem_valid, avx_valid;
    uint64_t bench[4]; /* min ticks, avg ticks, tsc hz, overhead ticks */
    char errmsg[128];
    uint8_t mem[MEM_SIZE];
};
#pragma pack(pop)

static struct request req;
static struct result res;
static volatile sig_atomic_t timed_out = 0;
static volatile pid_t child_pid = 0;

static void on_alarm(int s) {
    (void)s;
    timed_out = 1;
    if (child_pid > 0) kill(child_pid, SIGKILL);
}

static void write_all(int fd, const void *buf, size_t n) {
    const uint8_t *p = buf;
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w <= 0) { if (errno == EINTR) continue; exit(3); }
        p += w; n -= w;
    }
}

static int read_all(int fd, void *buf, size_t n) {
    uint8_t *p = buf;
    while (n) {
        ssize_t r = read(fd, p, n);
        if (r <= 0) { if (r < 0 && errno == EINTR) continue; return -1; }
        p += r; n -= r;
    }
    return 0;
}

static void regs_to_arr(const struct user_regs_struct *u, uint64_t *a) {
    a[0] = u->rax; a[1] = u->rbx; a[2] = u->rcx; a[3] = u->rdx;
    a[4] = u->rsi; a[5] = u->rdi; a[6] = u->rbp; a[7] = u->rsp;
    a[8] = u->r8;  a[9] = u->r9;  a[10] = u->r10; a[11] = u->r11;
    a[12] = u->r12; a[13] = u->r13; a[14] = u->r14; a[15] = u->r15;
    a[16] = u->rip; a[17] = u->eflags;
}

static void arr_to_regs(const uint64_t *a, struct user_regs_struct *u) {
    u->rax = a[0]; u->rbx = a[1]; u->rcx = a[2]; u->rdx = a[3];
    u->rsi = a[4]; u->rdi = a[5]; u->rbp = a[6]; u->rsp = a[7];
    u->r8 = a[8];  u->r9 = a[9];  u->r10 = a[10]; u->r11 = a[11];
    u->r12 = a[12]; u->r13 = a[13]; u->r14 = a[14]; u->r15 = a[15];
    u->rip = a[16];
    /* only arithmetic/user flags are writable: CF PF AF ZF SF DF OF AC ID */
    u->eflags = (u->eflags & ~0x244ED5ULL) | (a[17] & 0x244ED5ULL);
}

/* ---- xstate (x87 + SSE + AVX) via PTRACE_GETREGSET NT_X86_XSTATE ---- */
static uint8_t xbuf[8192] __attribute__((aligned(64)));
static size_t xlen = 0;

static int xstate_get(pid_t pid) {
    struct iovec iov = { xbuf, sizeof xbuf };
    if (ptrace(PTRACE_GETREGSET, pid, (void *)NT_X86_XSTATE, &iov) < 0) return -1;
    xlen = iov.iov_len;
    return 0;
}
static int xstate_set(pid_t pid) {
    struct iovec iov = { xbuf, xlen };
    return (int)ptrace(PTRACE_SETREGSET, pid, (void *)NT_X86_XSTATE, &iov);
}
static void xstate_load_request(void) {
    memcpy(xbuf + 24, &req.mxcsr, 4);
    memcpy(xbuf + 160, req.xmm, 256);
    uint64_t bv; memcpy(&bv, xbuf + 512, 8);
    bv |= 2; /* SSE state present */
    if (xlen >= 576 + 256) { memcpy(xbuf + 576, req.ymmh, 256); bv |= 4; }
    memcpy(xbuf + 512, &bv, 8);
}
static void xstate_store_result(void) {
    memcpy(&res.fcw, xbuf + 0, 2);
    memcpy(&res.fsw, xbuf + 2, 2);
    memcpy(&res.mxcsr, xbuf + 24, 4);
    memcpy(res.st, xbuf + 32, 128);
    memcpy(res.xmm, xbuf + 160, 256);
    uint64_t bv; memcpy(&bv, xbuf + 512, 8);
    if (xlen >= 576 + 256) {
        res.avx_valid = 1;
        if (bv & 4) memcpy(res.ymmh, xbuf + 576, 256);
        else memset(res.ymmh, 0, 256); /* AVX state in init config = zero */
    }
}

static void capture(pid_t pid) {
    struct user_regs_struct u;
    if (ptrace(PTRACE_GETREGS, pid, 0, &u) == 0) regs_to_arr(&u, res.regs);
    if (xstate_get(pid) == 0) xstate_store_result();
    struct iovec local = { res.mem, MEM_SIZE }, remote = { (void *)MEM_BASE, MEM_SIZE };
    if (process_vm_readv(pid, &local, 1, &remote, 1, 0) == (ssize_t)MEM_SIZE) res.mem_valid = 1;
}

static void emit_step(pid_t pid) {
    struct user_regs_struct u;
    uint64_t a[18];
    if (ptrace(PTRACE_GETREGS, pid, 0, &u) != 0) return;
    regs_to_arr(&u, a);
    uint8_t tag = 'R';
    write_all(1, &tag, 1);
    write_all(1, a, sizeof a);
}

/* trampoline used by bench mode: preserve callee-saved regs, call code */
__asm__(".text\n.globl chip_tramp\nchip_tramp:\n"
        "push %rbx\npush %rbp\npush %r12\npush %r13\npush %r14\npush %r15\n"
        "sub $8,%rsp\ncall *%rdi\nadd $8,%rsp\n"
        "pop %r15\npop %r14\npop %r13\npop %r12\npop %rbp\npop %rbx\nret\n");
extern void chip_tramp(void *fn);

static uint8_t codebuf[CODE_SIZE];

static void setup_child_memory(int terminator) {
    void *c = mmap((void *)CODE_BASE, CODE_SIZE, PROT_READ | PROT_WRITE | PROT_EXEC,
                   MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    void *m = mmap((void *)MEM_BASE, MEM_SIZE, PROT_READ | PROT_WRITE | PROT_EXEC,
                   MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    if (c != (void *)CODE_BASE || m != (void *)MEM_BASE) _exit(126);
    memset(c, 0xCC, CODE_SIZE); /* anything outside the program = breakpoint */
    memcpy(c, codebuf, req.codelen);
    ((uint8_t *)c)[req.codelen] = (uint8_t)terminator;
    memcpy(m, req.mem, MEM_SIZE);
}

static int do_bench(void) {
    struct { volatile int done; uint64_t min, avg, ns, ovh, tsc_hz; } *sh =
        mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    memset((void *)sh, 0, sizeof *sh);
    int outfd = memfd_create("chipout", 0);
    pid_t pid = fork();
    if (pid == 0) {
        dup2(outfd, 1); dup2(outfd, 2);
        int nul = open("/dev/null", O_RDONLY); dup2(nul, 0);
        setup_child_memory(0xC3 /* ret */);
        uint32_t n = req.iters ? req.iters : 10000;
        void *fn = (void *)CODE_BASE;
        /* measure empty-call overhead using a bare ret */
        static uint8_t retstub[1] = { 0xC3 };
        void *rs = mmap(NULL, 4096, PROT_READ | PROT_WRITE | PROT_EXEC, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        memcpy(rs, retstub, 1);
        unsigned aux;
        uint64_t ovh = ~0ULL;
        for (int i = 0; i < 2000; i++) chip_tramp(rs);
        for (int i = 0; i < 20000; i++) {
            uint64_t t0 = __rdtscp(&aux); chip_tramp(rs); uint64_t t1 = __rdtscp(&aux);
            if (t1 - t0 < ovh) ovh = t1 - t0;
        }
        /* calibrate the TSC against CLOCK_MONOTONIC over ~20 ms */
        struct timespec c0, c1;
        clock_gettime(CLOCK_MONOTONIC, &c0);
        uint64_t k0 = __rdtsc();
        do { clock_gettime(CLOCK_MONOTONIC, &c1); }
        while ((c1.tv_sec - c0.tv_sec) * 1000000000LL + (c1.tv_nsec - c0.tv_nsec) < 20000000LL);
        uint64_t k1 = __rdtsc();
        uint64_t cal_ns = (uint64_t)(c1.tv_sec - c0.tv_sec) * 1000000000ULL + (c1.tv_nsec - c0.tv_nsec);
        sh->tsc_hz = (uint64_t)((double)(k1 - k0) * 1e9 / (double)cal_ns);
        for (uint32_t i = 0; i < 100 && i < n; i++) chip_tramp(fn); /* warm up */
        uint64_t mn = ~0ULL, sum = 0;
        struct timespec a, b;
        clock_gettime(CLOCK_MONOTONIC, &a);
        for (uint32_t i = 0; i < n; i++) {
            uint64_t t0 = __rdtscp(&aux); chip_tramp(fn); uint64_t t1 = __rdtscp(&aux);
            uint64_t d = t1 - t0;
            if (d < mn) mn = d;
            sum += d;
        }
        clock_gettime(CLOCK_MONOTONIC, &b);
        sh->min = mn; sh->avg = sum / n; sh->ovh = ovh;
        sh->ns = (uint64_t)(b.tv_sec - a.tv_sec) * 1000000000ULL + (b.tv_nsec - a.tv_nsec);
        sh->done = 1;
        _exit(0);
    }
    child_pid = pid;
    int st;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
    res.mem_valid = 0;
    if (timed_out) res.status = ST_TIMEOUT;
    else if (WIFSIGNALED(st)) { res.status = ST_FAULT; res.sig = WTERMSIG(st); }
    else if (!sh->done) { res.status = ST_EXIT; res.exitcode = WEXITSTATUS(st); }
    else {
        res.status = ST_OK;
        res.bench[0] = sh->min; res.bench[1] = sh->avg; res.bench[2] = sh->tsc_hz; res.bench[3] = sh->ovh;
        res.steps = req.iters ? req.iters : 10000;
    }
    memcpy(res.regs, req.regs, sizeof res.regs);
    memcpy(res.xmm, req.xmm, 256); memcpy(res.ymmh, req.ymmh, 256); res.mxcsr = req.mxcsr;
    off_t len = lseek(outfd, 0, SEEK_END);
    if (len > OUT_MAX) len = OUT_MAX;
    res.outlen = (uint32_t)(len > 0 ? len : 0);
    uint8_t tag = 'F';
    write_all(1, &tag, 1);
    write_all(1, &res, sizeof res);
    if (res.outlen) { pread(outfd, codebuf, res.outlen, 0); write_all(1, codebuf, res.outlen); }
    return 0;
}

static int do_exec(void) {
    if (read_all(0, &req, sizeof req) < 0) return 2;
    if (req.magic != MAGIC || req.codelen >= CODE_SIZE) return 2;
    if (read_all(0, codebuf, req.codelen) < 0) return 2;

    struct sigaction sa = { 0 };
    sa.sa_handler = on_alarm;
    sigaction(SIGALRM, &sa, NULL);
    struct itimerval it = { { 0, 0 }, { req.timeout_ms / 1000, (req.timeout_ms % 1000) * 1000 } };
    setitimer(ITIMER_REAL, &it, NULL);

    if (req.mode == M_BENCH) return do_bench();

    int outfd = memfd_create("chipout", 0);
    pid_t pid = fork();
    if (pid == 0) {
        dup2(outfd, 1); dup2(outfd, 2);
        int nul = open("/dev/null", O_RDONLY); dup2(nul, 0);
        ptrace(PTRACE_TRACEME, 0, 0, 0);
        setup_child_memory(0xCC);
        raise(SIGSTOP);
        _exit(127);
    }
    child_pid = pid;
    int st;
    if (waitpid(pid, &st, 0) < 0 || !WIFSTOPPED(st)) {
        res.status = ST_ERROR;
        snprintf(res.errmsg, sizeof res.errmsg, "child failed to start (status %d)", st);
        goto done;
    }
    ptrace(PTRACE_SETOPTIONS, pid, 0, PTRACE_O_EXITKILL);

    struct user_regs_struct u;
    ptrace(PTRACE_GETREGS, pid, 0, &u);
    req.regs[16] = CODE_BASE;
    arr_to_regs(req.regs, &u);
    ptrace(PTRACE_SETREGS, pid, 0, &u);
    if (xstate_get(pid) == 0) { xstate_load_request(); xstate_set(pid); }

    const uint64_t end = CODE_BASE + req.codelen;
    uint32_t steps = 0;

    if (req.mode == M_TRACE) {
        emit_step(pid);
        for (;;) {
            ptrace(PTRACE_GETREGS, pid, 0, &u);
            if (u.rip == end) { res.status = ST_OK; break; }
            if (steps >= req.maxsteps) { res.status = ST_STEPLIMIT; break; }
            if (ptrace(PTRACE_SINGLESTEP, pid, 0, 0) < 0) { res.status = ST_ERROR; break; }
            if (waitpid(pid, &st, 0) < 0) { if (errno == EINTR && !timed_out) continue; res.status = timed_out ? ST_TIMEOUT : ST_ERROR; break; }
            if (timed_out) { res.status = ST_TIMEOUT; break; }
            if (WIFEXITED(st)) { res.status = ST_EXIT; res.exitcode = WEXITSTATUS(st); steps++; break; }
            if (WIFSIGNALED(st)) { res.status = ST_KILLED; res.sig = WTERMSIG(st); break; }
            int sig = WSTOPSIG(st);
            if (sig == SIGTRAP) {
                steps++;
                ptrace(PTRACE_GETREGS, pid, 0, &u);
                emit_step(pid);
                /* hit an int3 that is not the terminator */
                continue;
            }
            siginfo_t si;
            ptrace(PTRACE_GETSIGINFO, pid, 0, &si);
            res.status = ST_FAULT; res.sig = sig; res.si_code = si.si_code;
            res.fault_addr = (uint64_t)si.si_addr;
            break;
        }
    } else {
        for (;;) {
            if (ptrace(PTRACE_CONT, pid, 0, 0) < 0) { res.status = ST_ERROR; break; }
            if (waitpid(pid, &st, 0) < 0) { if (errno == EINTR && !timed_out) continue; res.status = timed_out ? ST_TIMEOUT : ST_ERROR; break; }
            if (timed_out) { res.status = ST_TIMEOUT; break; }
            if (WIFEXITED(st)) { res.status = ST_EXIT; res.exitcode = WEXITSTATUS(st); break; }
            if (WIFSIGNALED(st)) { res.status = ST_KILLED; res.sig = WTERMSIG(st); break; }
            int sig = WSTOPSIG(st);
            ptrace(PTRACE_GETREGS, pid, 0, &u);
            if (sig == SIGTRAP) {
                if (u.rip == end + 1) {
                    u.rip = end; ptrace(PTRACE_SETREGS, pid, 0, &u);
                    res.status = ST_OK;
                } else {
                    u.rip -= 1; ptrace(PTRACE_SETREGS, pid, 0, &u);
                    res.status = ST_BREAK;
                }
                break;
            }
            siginfo_t si;
            ptrace(PTRACE_GETSIGINFO, pid, 0, &si);
            res.status = ST_FAULT; res.sig = sig; res.si_code = si.si_code;
            res.fault_addr = (uint64_t)si.si_addr;
            break;
        }
    }
    res.steps = steps;
    if (res.status != ST_EXIT && res.status != ST_KILLED && res.status != ST_TIMEOUT) {
        capture(pid);
    } else {
        memcpy(res.regs, req.regs, sizeof res.regs);
        memcpy(res.xmm, req.xmm, 256); memcpy(res.ymmh, req.ymmh, 256); res.mxcsr = req.mxcsr;
    }
    kill(pid, SIGKILL);
    waitpid(pid, &st, 0);
    {
        off_t len = lseek(outfd, 0, SEEK_END);
        if (len > OUT_MAX) len = OUT_MAX;
        res.outlen = (uint32_t)(len > 0 ? len : 0);
    }
done:;
    uint8_t tag = 'F';
    write_all(1, &tag, 1);
    write_all(1, &res, sizeof res);
    if (res.outlen) {
        static uint8_t ob[OUT_MAX];
        pread(outfd, ob, res.outlen, 0);
        write_all(1, ob, res.outlen);
    }
    return 0;

}

/* ------------------------------ CPUID ----------------------------------- */
static void cpuid_print(unsigned leaf, unsigned sub) {
    unsigned a, b, c, d;
    __cpuid_count(leaf, sub, a, b, c, d);
    printf("%08x %08x %08x %08x %08x %08x\n", leaf, sub, a, b, c, d);
}

static void cpuid_dump(void) {
    unsigned a, b, c, d;
    unsigned max, emax;
    __cpuid_count(0, 0, max, b, c, d);
    for (unsigned l = 0; l <= max && l < 0x100; l++) {
        if (l == 4 || l == 0xB || l == 0x1F) {
            for (unsigned s = 0; s < 64; s++) {
                __cpuid_count(l, s, a, b, c, d);
                cpuid_print(l, s);
                if (l == 4 && (a & 0x1F) == 0) break;
                if (l != 4 && ((c >> 8) & 0xFF) == 0) break;
            }
        } else if (l == 7 || l == 0x14 || l == 0x17 || l == 0x18) {
            __cpuid_count(l, 0, a, b, c, d);
            for (unsigned s = 0; s <= a && s < 32; s++) cpuid_print(l, s);
        } else if (l == 0xD || l == 0xF || l == 0x10 || l == 0x12) {
            for (unsigned s = 0; s < 64; s++) {
                __cpuid_count(l, s, a, b, c, d);
                if (s < 2 || a || b || c || d) cpuid_print(l, s);
            }
        } else cpuid_print(l, 0);
    }
    __cpuid_count(0x80000000, 0, emax, b, c, d);
    for (unsigned l = 0x80000000; l <= emax && l < 0x80000100; l++) {
        if (l == 0x8000001D) {
            for (unsigned s = 0; s < 16; s++) {
                __cpuid_count(l, s, a, b, c, d);
                cpuid_print(l, s);
                if ((a & 0x1F) == 0) break;
            }
        } else if (l == 0x80000020 || l == 0x80000026) {
            for (unsigned s = 0; s < 4; s++) cpuid_print(l, s);
        } else cpuid_print(l, 0);
    }
    /* hypervisor leaves */
    __cpuid_count(1, 0, a, b, c, d);
    if (c & (1u << 31)) {
        unsigned hmax;
        __cpuid_count(0x40000000, 0, hmax, b, c, d);
        for (unsigned l = 0x40000000; l <= hmax && l < 0x40000010; l++) cpuid_print(l, 0);
    }
}

int main(int argc, char **argv) {
    if (argc >= 2 && !strcmp(argv[1], "exec")) return do_exec();
    if (argc >= 2 && !strcmp(argv[1], "cpuid")) {
        if (argc >= 5) {
            cpu_set_t set; CPU_ZERO(&set); CPU_SET(atoi(argv[4]), &set);
            if (sched_setaffinity(0, sizeof set, &set) != 0) { perror("affinity"); return 1; }
        }
        if (argc >= 3) cpuid_print(strtoul(argv[2], 0, 0), argc >= 4 ? strtoul(argv[3], 0, 0) : 0);
        else cpuid_dump();
        return 0;
    }
    fprintf(stderr, "usage: %s exec | cpuid [leaf [sub [cpu]]]\n", argv[0]);
    return 1;
}
