"""Execution engine: assemble, disassemble and run x86-64 code natively via cpurun."""
import os
import re
import struct
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(HERE, "cpurun")
HELPER_SRC = os.path.join(HERE, "cpurun.c")

CODE_BASE = 0x10000000
CODE_SIZE = 0x10000
MEM_BASE = 0x20000000
MEM_SIZE = 0x10000
STACK_TOP = MEM_BASE + MEM_SIZE
MAGIC = 0x50494843

GPR = ["rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp", "rsp",
       "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"]
REGS = GPR + ["rip", "rflags"]

MODES = {"trace": 0, "run": 1, "bench": 2}
STATUS = ["ok", "fault", "exit", "steplimit", "timeout", "break", "killed", "error"]

REQ_HDR = struct.Struct("<6I18Q256s256sII")
RES_HDR = struct.Struct("<IIiiQII18Q256s256sIHH128sII4Q128s")

FLAG_BITS = [  # bit, short, name
    (0, "CF", "Carry"), (2, "PF", "Parity"), (4, "AF", "Aux carry"),
    (6, "ZF", "Zero"), (7, "SF", "Sign"), (8, "TF", "Trap"),
    (9, "IF", "Interrupt enable"), (10, "DF", "Direction"), (11, "OF", "Overflow"),
    (12, "IOPL0", "I/O privilege bit0"), (13, "IOPL1", "I/O privilege bit1"),
    (14, "NT", "Nested task"), (16, "RF", "Resume"), (17, "VM", "Virtual-8086"),
    (18, "AC", "Alignment check"), (19, "VIF", "Virtual IF"), (20, "VIP", "Virtual IP"),
    (21, "ID", "CPUID available"),
]

# sub-register aliases -> (parent, bit offset, width)
ALIASES = {}
for i, r in enumerate(["rax", "rbx", "rcx", "rdx"]):
    l = r[1]
    ALIASES["e" + l + "x"] = (r, 0, 32)
    ALIASES[l + "x"] = (r, 0, 16)
    ALIASES[l + "l"] = (r, 0, 8)
    ALIASES[l + "h"] = (r, 8, 8)
for r in ["rsi", "rdi", "rbp", "rsp"]:
    b = r[1:]
    ALIASES["e" + b] = (r, 0, 32)
    ALIASES[b] = (r, 0, 16)
    ALIASES[b + "l"] = (r, 0, 8)
for n in range(8, 16):
    r = f"r{n}"
    ALIASES[r + "d"] = (r, 0, 32)
    ALIASES[r + "w"] = (r, 0, 16)
    ALIASES[r + "b"] = (r, 0, 8)
for r in REGS:
    ALIASES[r] = (r, 0, 64)
ALIASES["eflags"] = ("rflags", 0, 64)
ALIASES["flags"] = ("rflags", 0, 64)


SIGNAMES = {4: "SIGILL", 5: "SIGTRAP", 7: "SIGBUS", 8: "SIGFPE", 9: "SIGKILL",
            11: "SIGSEGV", 13: "SIGPIPE", 6: "SIGABRT", 31: "SIGSYS"}


def explain_fault(sig, si_code, addr):
    """Map a Linux signal from a fault back to the CPU exception that caused it."""
    if sig == 11:
        if si_code == 128:  # SI_KERNEL: #GP without an address
            return ("#GP General Protection fault – privileged instruction (ring 0 only), "
                    "non-canonical address, or alignment error on an aligned SSE op")
        kinds = {1: "page not mapped", 2: "page protection violation"}
        return f"#PF Page fault at {addr:#x} ({kinds.get(si_code, 'invalid access')})"
    if sig == 4:
        return "#UD Invalid opcode – the CPU does not recognise/permit this instruction"
    if sig == 8:
        kinds = {1: "#DE divide error (divide by zero, or quotient too big for the register)", 2: "#DE integer overflow (quotient too large)",
                 3: "#MF/#XM float divide by zero", 4: "float overflow", 5: "float underflow",
                 6: "float inexact", 7: "float invalid operation"}
        return kinds.get(si_code, "#DE/#MF arithmetic exception")
    if sig == 7:
        return f"#AC/#BUS bus error at {addr:#x}"
    if sig == 5:
        return "#DB/#BP debug trap"
    return SIGNAMES.get(sig, f"signal {sig}")


def ensure_helper():
    if (not os.path.exists(HELPER) or
            os.path.getmtime(HELPER) < os.path.getmtime(HELPER_SRC)):
        subprocess.run(["gcc", "-O2", "-mno-red-zone", "-o", HELPER, HELPER_SRC], check=True)


# --------------------------------------------------------------------------- #
#  Assembly / disassembly
# --------------------------------------------------------------------------- #
class AsmError(Exception):
    pass


PRELUDE = f"""BITS 64
DEFAULT REL
org {CODE_BASE:#x}
%define DATA {MEM_BASE:#x}
%define STACK_TOP {STACK_TOP:#x}
%define CODE {CODE_BASE:#x}
"""
PRELUDE_LINES = PRELUDE.count("\n")


def split_oneliner(src):
    """'mov rax,1; add rax,2' -> multi-line.  ';;' gives a literal comment."""
    if "\n" in src:
        return src
    out, cur, quote = [], "", None
    for ch in src:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
            cur += ch
        elif ch == ";":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return "\n".join(x.strip() for x in out)


def assemble(src):
    src = split_oneliner(src)
    with tempfile.TemporaryDirectory() as td:
        asm = os.path.join(td, "u.asm")
        out = os.path.join(td, "u.bin")
        with open(asm, "w") as f:
            f.write(PRELUDE + src + "\n")
        p = subprocess.run(["nasm", "-f", "bin", "-o", out, asm],
                           capture_output=True, text=True)
        if p.returncode != 0:
            msgs = []
            for line in p.stderr.strip().splitlines():
                m = re.match(r".*?:(\d+): (.*)", line)
                if m:
                    ln = int(m.group(1)) - PRELUDE_LINES
                    msgs.append(f"line {ln}: {m.group(2)}")
                else:
                    msgs.append(line)
            raise AsmError("\n".join(msgs))
        with open(out, "rb") as f:
            data = f.read()
    if len(data) >= CODE_SIZE - 1:
        raise AsmError("program too large (max 64 KiB)")
    return data, src


def parse_hex(text):
    t = text.strip()
    t = re.sub(r"\\x", " ", t)
    t = re.sub(r"0x", " ", t, flags=re.I)
    t = re.sub(r"[,\s:]+", " ", t).strip()
    parts = t.split(" ")
    out = bytearray()
    for p in parts:
        if not p:
            continue
        if not re.fullmatch(r"[0-9a-fA-F]+", p):
            raise ValueError(f"bad hex: {p!r}")
        if len(p) % 2:
            p = "0" + p
        out += bytes.fromhex(p)
    return bytes(out)


_cs = None


def _capstone():
    global _cs
    if _cs is None:
        import capstone
        _cs = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
        _cs.detail = True
    return _cs


def disassemble(code, base=CODE_BASE):
    """Return list of (addr, bytes, mnemonic, op_str, insn)."""
    cs = _capstone()
    out = []
    off = 0
    while off < len(code):
        got = False
        for ins in cs.disasm(code[off:], base + off):
            out.append((ins.address, bytes(ins.bytes), ins.mnemonic, ins.op_str, ins))
            off += ins.size
            got = True
        if off < len(code):  # capstone stopped on an undecodable byte
            out.append((base + off, code[off:off + 1], "(bad)", "", None))
            off += 1
    return out


def insn_at(code, addr, base=CODE_BASE):
    off = addr - base
    if off < 0 or off >= len(code):
        return None
    for ins in _capstone().disasm(code[off:off + 16], addr, 1):
        return ins
    return None


# --------------------------------------------------------------------------- #
#  Machine state
# --------------------------------------------------------------------------- #
class Result:
    def __init__(self):
        self.trace = []          # list of 18-reg lists (step 0 = initial)
        self.status = "error"
        self.sig = 0
        self.si_code = 0
        self.exitcode = 0
        self.fault_addr = 0
        self.steps = 0
        self.regs = None
        self.xmm = None
        self.ymmh = None
        self.mxcsr = 0
        self.fcw = 0
        self.fsw = 0
        self.st = None
        self.mem = None
        self.mem_valid = False
        self.avx_valid = False
        self.bench = None
        self.output = b""
        self.error = ""
        self.code = b""

    @property
    def fault_text(self):
        return explain_fault(self.sig, self.si_code, self.fault_addr)


class Machine:
    def __init__(self):
        ensure_helper()
        self.reset()
        self.last_code = b""
        self.last_src = ""

    def reset(self):
        self.regs = {r: 0 for r in REGS}
        self.regs["rsp"] = STACK_TOP
        self.regs["rflags"] = 0x202
        self.xmm = [bytes(16) for _ in range(16)]
        self.ymmh = [bytes(16) for _ in range(16)]
        self.mxcsr = 0x1F80
        self.fcw = 0x37F
        self.fsw = 0
        self.st = [bytes(10) for _ in range(8)]
        self.mem = bytearray(MEM_SIZE)

    # -- register access with sub-register aliases --
    def get(self, name):
        name = name.lower()
        if name not in ALIASES:
            raise KeyError(name)
        parent, sh, w = ALIASES[name]
        return (self.regs[parent] >> sh) & ((1 << w) - 1)

    def set(self, name, value):
        name = name.lower()
        m = re.fullmatch(r"[xy]mm(\d+)", name)
        if m:
            i = int(m.group(1))
            v = value & ((1 << 256) - 1)
            self.xmm[i] = (v & ((1 << 128) - 1)).to_bytes(16, "little")
            if name[0] == "y":
                self.ymmh[i] = (v >> 128).to_bytes(16, "little")
            return
        if name == "mxcsr":
            self.mxcsr = value & 0xFFFF
            return
        if name not in ALIASES:
            raise KeyError(name)
        parent, sh, w = ALIASES[name]
        mask = ((1 << w) - 1) << sh
        cur = self.regs[parent]
        self.regs[parent] = (cur & ~mask) | ((value << sh) & mask)
        if w == 32 and sh == 0:  # writing a 32-bit reg zero-extends, like the CPU
            self.regs[parent] &= 0xFFFFFFFF

    def run(self, code, mode="trace", maxsteps=20000, timeout_ms=5000, iters=10000):
        ensure_helper()
        regs = [self.regs[r] & 0xFFFFFFFFFFFFFFFF for r in REGS]
        regs[16] = CODE_BASE
        hdr = REQ_HDR.pack(MAGIC, MODES[mode], maxsteps, timeout_ms, iters, len(code),
                           *regs, b"".join(self.xmm), b"".join(self.ymmh), self.mxcsr, 0)
        payload = hdr + bytes(self.mem) + code
        p = subprocess.run([HELPER, "exec"], input=payload, capture_output=True,
                           timeout=timeout_ms / 1000 + 10)
        out = p.stdout
        r = Result()
        r.code = code
        i = 0
        while i < len(out):
            tag = out[i:i + 1]
            i += 1
            if tag == b"R":
                r.trace.append(list(struct.unpack_from("<18Q", out, i)))
                i += 144
            elif tag == b"F":
                f = RES_HDR.unpack_from(out, i)
                i += RES_HDR.size
                (status, r.sig, r.si_code, r.exitcode, r.fault_addr, r.steps, outlen) = f[:7]
                r.status = STATUS[status] if status < len(STATUS) else "error"
                r.regs = dict(zip(REGS, f[7:25]))
                xmm, ymmh = f[25], f[26]
                r.xmm = [xmm[k * 16:(k + 1) * 16] for k in range(16)]
                r.ymmh = [ymmh[k * 16:(k + 1) * 16] for k in range(16)]
                r.mxcsr, r.fcw, r.fsw = f[27], f[28], f[29]
                st = f[30]
                r.st = [st[k * 16:k * 16 + 10] for k in range(8)]
                r.mem_valid, r.avx_valid = bool(f[31]), bool(f[32])
                r.bench = f[33:37]
                r.error = f[37].split(b"\0")[0].decode(errors="replace")
                r.mem = out[i:i + MEM_SIZE]
                i += MEM_SIZE
                r.output = out[i:i + outlen]
                i += outlen
                break
            else:
                break
        if r.regs is None:
            r.status = "error"
            r.error = (p.stderr.decode(errors="replace") or f"helper exited {p.returncode}")
            return r
        if p.returncode not in (0,):
            r.error = p.stderr.decode(errors="replace")
        # commit new architectural state
        if mode != "bench" and r.status not in ("error",):
            self.regs = dict(r.regs)
            self.xmm, self.ymmh, self.mxcsr = r.xmm, r.ymmh, r.mxcsr
            self.fcw, self.fsw, self.st = r.fcw, r.fsw, r.st
            if r.mem_valid:
                self.mem = bytearray(r.mem)
        return r


def cpuid_raw(leaf=None, sub=0, cpu=None):
    ensure_helper()
    args = [HELPER, "cpuid"]
    if leaf is not None:
        args += [hex(leaf), hex(sub)]
        if cpu is not None:
            args.append(str(cpu))
    p = subprocess.run(args, capture_output=True, text=True, check=True)
    out = {}
    for line in p.stdout.split("\n"):
        parts = line.split()
        if len(parts) == 6:
            l, s, a, b, c, d = (int(x, 16) for x in parts)
            out[(l, s)] = (a, b, c, d)
    return out


def f80_to_float(b):
    """Decode an x87 80-bit extended float."""
    mant = int.from_bytes(b[:8], "little")
    se = int.from_bytes(b[8:10], "little")
    sign = -1.0 if se & 0x8000 else 1.0
    exp = se & 0x7FFF
    if exp == 0 and mant == 0:
        return 0.0 * sign
    if exp == 0x7FFF:
        return float("nan") if mant & ((1 << 63) - 1) else sign * float("inf")
    try:
        return sign * (mant / (1 << 63)) * (2.0 ** (exp - 16383))
    except OverflowError:
        return sign * float("inf")
