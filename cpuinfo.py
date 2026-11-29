"""Gather everything Linux and the CPUID instruction can tell us about the processor."""
import glob
import os
import struct

from runner import cpuid_raw


def _read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def parse_cpulist(s):
    out = []
    for part in (s or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


# --------------------------------------------------------------------------- #
#  CPUID
# --------------------------------------------------------------------------- #
_dump = None


def cpuid_dump():
    global _dump
    if _dump is None:
        _dump = cpuid_raw()
    return _dump


def cpuid(leaf, sub=0):
    d = cpuid_dump()
    if (leaf, sub) in d:
        return d[(leaf, sub)]
    r = cpuid_raw(leaf, sub)
    return r.get((leaf, sub), (0, 0, 0, 0))


def regs_to_str(*regs):
    return b"".join(struct.pack("<I", r) for r in regs).decode("ascii", "replace").rstrip("\0 ")


def vendor():
    _, b, c, d = cpuid(0)
    return regs_to_str(b, d, c)


def brand():
    if cpuid(0x80000000)[0] < 0x80000004:
        return "?"
    s = ""
    for l in (0x80000002, 0x80000003, 0x80000004):
        s += regs_to_str(*cpuid(l))
    return s.strip().rstrip("\0").strip()


def signature():
    a = cpuid(1)[0]
    stepping = a & 0xF
    model = (a >> 4) & 0xF
    family = (a >> 8) & 0xF
    ext_model = (a >> 16) & 0xF
    ext_family = (a >> 20) & 0xFF
    fam = family + ext_family if family == 0xF else family
    mod = (ext_model << 4) | model if family in (0x6, 0xF) else model
    return {"raw": a, "family": fam, "model": mod, "stepping": stepping,
            "base_family": family, "ext_family": ext_family,
            "base_model": model, "ext_model": ext_model}


MICROARCH = {
    # AMD (family, model range)
    ("AuthenticAMD", 0x17, range(0x00, 0x10)): "Zen / Zen+ (Summit/Pinnacle Ridge)",
    ("AuthenticAMD", 0x17, range(0x10, 0x30)): "Zen / Zen+ (Raven Ridge / Picasso)",
    ("AuthenticAMD", 0x17, range(0x30, 0x40)): "Zen 2 (Rome)",
    ("AuthenticAMD", 0x17, range(0x60, 0x70)): "Zen 2 (Renoir / Lucienne)",
    ("AuthenticAMD", 0x17, range(0x70, 0x80)): "Zen 2 (Matisse)",
    ("AuthenticAMD", 0x17, range(0x90, 0xA0)): "Zen 2 (Van Gogh)",
    ("AuthenticAMD", 0x19, range(0x00, 0x10)): "Zen 3 (Milan)",
    ("AuthenticAMD", 0x19, range(0x20, 0x30)): "Zen 3 (Vermeer)",
    ("AuthenticAMD", 0x19, range(0x40, 0x60)): "Zen 3 / 3+ (Rembrandt / Cezanne)",
    ("AuthenticAMD", 0x19, range(0x60, 0x80)): "Zen 4 (Raphael / Phoenix)",
    ("AuthenticAMD", 0x19, range(0x10, 0x20)): "Zen 4 (Genoa)",
    ("AuthenticAMD", 0x19, range(0xA0, 0xB0)): "Zen 4c (Bergamo)",
    ("AuthenticAMD", 0x1A, range(0x00, 0x100)): "Zen 5",
}


def microarch():
    v = vendor()
    s = signature()
    for (vv, fam, rng), name in MICROARCH.items():
        if vv == v and fam == s["family"] and s["model"] in rng:
            return name
    return "unknown"


# (leaf, subleaf, register index 0=eax..3=edx, bit, name, category, description)
FEATURES = [
    (1, 0, 3, 0, "fpu", "Core", "x87 floating point unit on chip"),
    (1, 0, 3, 4, "tsc", "Core", "Time Stamp Counter (RDTSC)"),
    (1, 0, 3, 5, "msr", "Core", "Model Specific Registers (RDMSR/WRMSR)"),
    (1, 0, 3, 8, "cx8", "Core", "CMPXCHG8B instruction"),
    (1, 0, 3, 9, "apic", "Core", "On-chip APIC interrupt controller"),
    (1, 0, 3, 15, "cmov", "Core", "Conditional move instructions"),
    (1, 0, 3, 19, "clflush", "Cache", "CLFLUSH cache line flush"),
    (1, 0, 3, 28, "htt", "Core", "Multi-threading (SMT/HyperThreading) capable"),
    (1, 0, 2, 13, "cx16", "Core", "CMPXCHG16B (128-bit compare & swap)"),
    (1, 0, 2, 22, "movbe", "Core", "MOVBE byte-swapping move"),
    (1, 0, 2, 23, "popcnt", "Bit", "POPCNT population count"),
    (0x80000001, 0, 2, 5, "lzcnt", "Bit", "LZCNT leading-zero count (ABM)"),
    (7, 0, 1, 3, "bmi1", "Bit", "Bit Manipulation 1 (ANDN, BEXTR, BLSI, TZCNT...)"),
    (7, 0, 1, 8, "bmi2", "Bit", "Bit Manipulation 2 (PDEP, PEXT, SHLX, MULX...)"),
    (7, 0, 1, 19, "adx", "Bit", "ADCX/ADOX multi-precision add"),
    (0x80000001, 0, 2, 21, "tbm", "Bit", "AMD Trailing Bit Manipulation"),
    (1, 0, 3, 23, "mmx", "SIMD", "MMX 64-bit integer SIMD"),
    (1, 0, 3, 25, "sse", "SIMD", "SSE 128-bit single precision"),
    (1, 0, 3, 26, "sse2", "SIMD", "SSE2 double precision + integer"),
    (1, 0, 2, 0, "sse3", "SIMD", "SSE3"),
    (1, 0, 2, 9, "ssse3", "SIMD", "Supplemental SSE3 (PSHUFB...)"),
    (1, 0, 2, 19, "sse4.1", "SIMD", "SSE4.1 (blend, dot product, ROUND...)"),
    (1, 0, 2, 20, "sse4.2", "SIMD", "SSE4.2 (CRC32, string compare)"),
    (0x80000001, 0, 2, 6, "sse4a", "SIMD", "AMD SSE4a (EXTRQ/INSERTQ)"),
    (1, 0, 2, 28, "avx", "SIMD", "AVX 256-bit floating point (YMM registers)"),
    (7, 0, 1, 5, "avx2", "SIMD", "AVX2 256-bit integer SIMD"),
    (1, 0, 2, 12, "fma", "SIMD", "FMA3 fused multiply-add"),
    (0x80000001, 0, 2, 16, "fma4", "SIMD", "AMD FMA4 (4-operand)"),
    (0x80000001, 0, 2, 11, "xop", "SIMD", "AMD XOP extended ops"),
    (1, 0, 2, 29, "f16c", "SIMD", "Half-precision float conversion"),
    (7, 1, 0, 4, "avx_vnni", "SIMD", "AVX-VNNI neural network dot-products"),
    (7, 0, 1, 16, "avx512f", "AVX-512", "AVX-512 Foundation (ZMM registers)"),
    (7, 0, 1, 17, "avx512dq", "AVX-512", "AVX-512 Double/Quadword"),
    (7, 0, 1, 28, "avx512cd", "AVX-512", "AVX-512 Conflict Detection"),
    (7, 0, 1, 30, "avx512bw", "AVX-512", "AVX-512 Byte/Word"),
    (7, 0, 1, 31, "avx512vl", "AVX-512", "AVX-512 Vector Length extensions"),
    (7, 0, 1, 21, "avx512ifma", "AVX-512", "AVX-512 Integer FMA"),
    (7, 0, 2, 1, "avx512vbmi", "AVX-512", "AVX-512 Vector Byte Manipulation"),
    (7, 0, 2, 11, "avx512vnni", "AVX-512", "AVX-512 Neural Network instructions"),
    (7, 1, 0, 5, "avx512_bf16", "AVX-512", "AVX-512 BFloat16"),
    (7, 0, 3, 24, "amx_tile", "AVX-512", "Intel AMX tile matrix unit"),
    (1, 0, 2, 25, "aes", "Crypto", "AES-NI hardware AES rounds"),
    (1, 0, 2, 1, "pclmulqdq", "Crypto", "Carry-less multiply (GCM, CRC)"),
    (7, 0, 1, 29, "sha", "Crypto", "SHA-1 / SHA-256 hardware"),
    (7, 0, 2, 9, "vaes", "Crypto", "Vector AES (256/512-bit)"),
    (7, 0, 2, 10, "vpclmulqdq", "Crypto", "Vector carry-less multiply"),
    (7, 0, 2, 8, "gfni", "Crypto", "Galois Field instructions"),
    (1, 0, 2, 30, "rdrand", "Crypto", "RDRAND hardware random numbers"),
    (7, 0, 1, 18, "rdseed", "Crypto", "RDSEED entropy source"),
    (1, 0, 2, 5, "vmx", "Virtualization", "Intel VT-x"),
    (0x80000001, 0, 2, 2, "svm", "Virtualization", "AMD-V Secure Virtual Machine"),
    (1, 0, 2, 31, "hypervisor", "Virtualization", "Running under a hypervisor (VM guest)"),
    (0x8000001F, 0, 0, 0, "sme", "Virtualization", "AMD Secure Memory Encryption"),
    (0x8000001F, 0, 0, 1, "sev", "Virtualization", "AMD Secure Encrypted Virtualization"),
    (7, 0, 1, 7, "smep", "Security", "Supervisor Mode Execution Prevention"),
    (7, 0, 1, 20, "smap", "Security", "Supervisor Mode Access Prevention"),
    (7, 0, 2, 2, "umip", "Security", "User-Mode Instruction Prevention"),
    (7, 0, 2, 3, "pku", "Security", "Memory Protection Keys"),
    (7, 0, 2, 7, "cet_ss", "Security", "CET shadow stack"),
    (7, 0, 3, 20, "cet_ibt", "Security", "CET indirect branch tracking"),
    (0x80000001, 0, 3, 20, "nx", "Security", "No-eXecute page protection"),
    (7, 0, 3, 26, "ibrs", "Security", "Indirect Branch Restricted Speculation (Intel)"),
    (0x80000008, 0, 1, 14, "ibrs_amd", "Security", "IBRS (AMD)"),
    (0x80000008, 0, 1, 12, "ibpb", "Security", "Indirect Branch Prediction Barrier"),
    (0x80000008, 0, 1, 24, "ssbd", "Security", "Speculative Store Bypass Disable"),
    (0x80000001, 0, 3, 29, "lm", "Mode", "Long mode (64-bit x86-64)"),
    (0x80000001, 0, 3, 11, "syscall", "Mode", "SYSCALL/SYSRET"),
    (0x80000001, 0, 3, 26, "pdpe1gb", "Mode", "1 GiB pages"),
    (0x80000001, 0, 3, 27, "rdtscp", "Mode", "RDTSCP (TSC + cpu id)"),
    (7, 0, 1, 0, "fsgsbase", "Mode", "RDFSBASE/WRFSBASE from user mode"),
    (7, 0, 2, 22, "rdpid", "Mode", "RDPID read processor id"),
    (1, 0, 2, 21, "x2apic", "Mode", "x2APIC"),
    (1, 0, 2, 26, "xsave", "Mode", "XSAVE/XRSTOR extended state"),
    (1, 0, 2, 27, "osxsave", "Mode", "OS has enabled XSAVE (XGETBV usable)"),
    (0xD, 1, 0, 0, "xsaveopt", "Mode", "XSAVEOPT"),
    (0xD, 1, 0, 1, "xsavec", "Mode", "XSAVEC compacted"),
    (0x80000007, 0, 3, 8, "invariant_tsc", "Power", "TSC runs at constant rate in all P/C states"),
    (1, 0, 2, 3, "monitor", "Power", "MONITOR/MWAIT"),
    (0x80000001, 0, 2, 29, "monitorx", "Power", "AMD MONITORX/MWAITX (usable in user mode)"),
    (7, 0, 2, 5, "waitpkg", "Power", "UMONITOR/UMWAIT/TPAUSE"),
    (6, 0, 2, 0, "aperfmperf", "Power", "APERF/MPERF effective frequency counters"),
    (6, 0, 0, 1, "turbo", "Power", "Intel Turbo Boost"),
    (0x80000007, 0, 3, 9, "cpb", "Power", "AMD Core Performance Boost"),
    (7, 0, 1, 9, "erms", "Cache", "Enhanced REP MOVSB/STOSB"),
    (7, 0, 3, 4, "fsrm", "Cache", "Fast Short REP MOV"),
    (7, 0, 1, 23, "clflushopt", "Cache", "CLFLUSHOPT"),
    (7, 0, 1, 24, "clwb", "Cache", "CLWB cache line write back"),
    (0x80000008, 0, 1, 0, "clzero", "Cache", "AMD CLZERO zero a cache line"),
    (0x80000008, 0, 1, 9, "wbnoinvd", "Cache", "WBNOINVD"),
    (0x80000001, 0, 2, 8, "3dnowprefetch", "Cache", "PREFETCHW"),
    (7, 0, 1, 4, "hle", "TSX", "Hardware Lock Elision"),
    (7, 0, 1, 11, "rtm", "TSX", "Restricted Transactional Memory"),
    (7, 0, 3, 14, "serialize", "Core", "SERIALIZE instruction"),
]


def features():
    """Return list of (category, name, supported, desc, location)."""
    max_basic = cpuid(0)[0]
    max_ext = cpuid(0x80000000)[0]
    out = []
    for leaf, sub, reg, bit, name, cat, desc in FEATURES:
        ok = False
        if (leaf < 0x80000000 and leaf <= max_basic) or (leaf >= 0x80000000 and leaf <= max_ext):
            ok = bool((cpuid(leaf, sub)[reg] >> bit) & 1)
        loc = f"CPUID.{leaf:X}h" + (f".{sub}" if sub else "") + f":{['EAX', 'EBX', 'ECX', 'EDX'][reg]}[{bit}]"
        out.append((cat, name, ok, desc, loc))
    return out


def address_sizes():
    if cpuid(0x80000000)[0] < 0x80000008:
        return None
    a = cpuid(0x80000008)[0]
    return {"physical": a & 0xFF, "virtual": (a >> 8) & 0xFF}


def xcr0_components():
    """XSAVE state components the CPU supports (CPUID.0D.0)."""
    a, b, c, d = cpuid(0xD, 0)
    mask = a | (d << 32)
    names = {0: "x87", 1: "SSE", 2: "AVX", 3: "MPX BNDREGS", 4: "MPX BNDCSR", 5: "AVX-512 opmask",
             6: "AVX-512 ZMM_Hi256", 7: "AVX-512 Hi16_ZMM", 9: "PKRU", 11: "CET_U", 12: "CET_S",
             17: "AMX TILECFG", 18: "AMX TILEDATA"}
    return [names.get(i, f"bit{i}") for i in range(64) if mask >> i & 1], b, c


# --------------------------------------------------------------------------- #
#  sysfs / procfs
# --------------------------------------------------------------------------- #
def cpu_list():
    return parse_cpulist(_read("/sys/devices/system/cpu/online", "0"))


def proc_cpuinfo():
    """List of dicts, one per logical CPU."""
    cpus, cur = [], {}
    for line in (_read("/proc/cpuinfo", "") or "").split("\n"):
        if not line.strip():
            if cur:
                cpus.append(cur)
                cur = {}
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            cur[k.strip()] = v.strip()
    if cur:
        cpus.append(cur)
    return cpus


def topology():
    """Per logical cpu: package, die, core, siblings, l3 group."""
    out = {}
    for c in cpu_list():
        base = f"/sys/devices/system/cpu/cpu{c}/topology"
        t = {
            "package": int(_read(f"{base}/physical_package_id", "0")),
            "die": int(_read(f"{base}/die_id", "0") or 0),
            "core": int(_read(f"{base}/core_id", "0")),
            "siblings": parse_cpulist(_read(f"{base}/thread_siblings_list", str(c))),
        }
        l3 = None
        for idx in glob.glob(f"/sys/devices/system/cpu/cpu{c}/cache/index*"):
            if _read(f"{idx}/level") == "3":
                l3 = tuple(parse_cpulist(_read(f"{idx}/shared_cpu_list")))
        t["l3group"] = l3
        out[c] = t
    return out


def caches(cpu=0):
    out = []
    for idx in sorted(glob.glob(f"/sys/devices/system/cpu/cpu{cpu}/cache/index*")):
        g = lambda n: _read(f"{idx}/{n}", "?")
        out.append({
            "level": g("level"), "type": g("type"), "size": g("size"),
            "ways": g("ways_of_associativity"), "line": g("coherency_line_size"),
            "sets": g("number_of_sets"), "shared": g("shared_cpu_list"),
        })
    return out


def cache_instances():
    """Total distinct cache instances per (level,type)."""
    seen = {}
    for c in cpu_list():
        for idx in glob.glob(f"/sys/devices/system/cpu/cpu{c}/cache/index*"):
            key = (_read(f"{idx}/level"), _read(f"{idx}/type"))
            seen.setdefault(key, set()).add(_read(f"{idx}/shared_cpu_list"))
    return {k: len(v) for k, v in seen.items()}


def freq(cpu):
    base = f"/sys/devices/system/cpu/cpu{cpu}/cpufreq"
    g = lambda n: _read(f"{base}/{n}")
    toi = lambda v: int(v) if v and v.isdigit() else None
    return {
        "cur": toi(g("scaling_cur_freq")), "min": toi(g("cpuinfo_min_freq")),
        "max": toi(g("cpuinfo_max_freq")), "smin": toi(g("scaling_min_freq")),
        "smax": toi(g("scaling_max_freq")), "governor": g("scaling_governor"),
        "driver": g("scaling_driver"), "epp": g("energy_performance_preference"),
        "avail_gov": g("scaling_available_governors"), "base": toi(g("base_frequency")),
        "avail_freqs": g("scaling_available_frequencies"),
    }


def boost_state():
    v = _read("/sys/devices/system/cpu/cpufreq/boost")
    if v is None:
        v = _read("/sys/devices/system/cpu/cpu0/cpufreq/boost")
    if v is None:
        nt = _read("/sys/devices/system/cpu/intel_pstate/no_turbo")
        if nt is not None:
            return nt == "0"
        return None
    return v == "1"


def amd_pstate_status():
    return _read("/sys/devices/system/cpu/amd_pstate/status")


def cpuidle_states(cpu=0):
    out = []
    for st in sorted(glob.glob(f"/sys/devices/system/cpu/cpu{cpu}/cpuidle/state*")):
        out.append({
            "name": _read(f"{st}/name"), "desc": _read(f"{st}/desc"),
            "latency": _read(f"{st}/latency"), "usage": _read(f"{st}/usage"),
            "time": _read(f"{st}/time"), "disabled": _read(f"{st}/disable"),
        })
    return out


def temps():
    """List of (chip, label, celsius, crit) for every hwmon sensor."""
    out = []
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = _read(f"{hw}/name", "?")
        for t in sorted(glob.glob(f"{hw}/temp*_input")):
            pre = t[:-len("_input")]
            v = _read(t)
            if v is None or not v.lstrip("-").isdigit():
                continue
            label = _read(f"{pre}_label", os.path.basename(pre))
            crit = _read(f"{pre}_crit") or _read(f"{pre}_max")
            out.append((name, label, int(v) / 1000.0,
                        int(crit) / 1000.0 if crit and crit.lstrip("-").isdigit() else None))
    return out


def cpu_temps():
    return [t for t in temps() if t[0] in ("k10temp", "coretemp", "zenpower", "cpu_thermal")]


def power_sensors():
    out = []
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = _read(f"{hw}/name", "?")
        for kind, div, unit in (("power", 1e6, "W"), ("in", 1e3, "V"), ("curr", 1e3, "A")):
            for f in sorted(glob.glob(f"{hw}/{kind}*_input")):
                pre = f[:-len("_input")]
                v = _read(f)
                if v and v.lstrip("-").isdigit():
                    out.append((name, _read(f"{pre}_label", os.path.basename(pre)), int(v) / div, unit))
    return out


def rapl_energy():
    """Energy counters (µJ) from powercap (Intel RAPL / AMD via amd_energy)."""
    out = {}
    for d in glob.glob("/sys/class/powercap/*"):
        e = _read(f"{d}/energy_uj")
        if e and e.isdigit():
            out[_read(f"{d}/name", os.path.basename(d)) + ":" + os.path.basename(d)] = int(e)
    return out


def vulnerabilities():
    out = []
    for f in sorted(glob.glob("/sys/devices/system/cpu/vulnerabilities/*")):
        out.append((os.path.basename(f), _read(f, "?")))
    return out


def proc_stat():
    """Return {cpu: (busy, total)} jiffies."""
    out = {}
    for line in (_read("/proc/stat", "") or "").split("\n"):
        if line.startswith("cpu"):
            p = line.split()
            name = p[0]
            vals = list(map(int, p[1:]))
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals[:8])
            key = -1 if name == "cpu" else int(name[3:])
            out[key] = (total - idle, total)
    return out


def interrupts_summary():
    """Top interrupt sources across CPUs."""
    rows = []
    txt = _read("/proc/interrupts", "") or ""
    lines = txt.split("\n")
    if not lines:
        return rows
    ncpu = len(lines[0].split())
    for line in lines[1:]:
        p = line.split()
        if not p:
            continue
        name = p[0].rstrip(":")
        counts = []
        for x in p[1:1 + ncpu]:
            if x.isdigit():
                counts.append(int(x))
            else:
                break
        desc = " ".join(p[1 + len(counts):])
        rows.append((name, sum(counts), counts, desc))
    rows.sort(key=lambda r: -r[1])
    return rows


def loadavg():
    return _read("/proc/loadavg", "")


def meminfo():
    out = {}
    for line in (_read("/proc/meminfo", "") or "").split("\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            out[k] = v.strip()
    return out


# --------------------------------------------------------------------------- #
#  MSRs (needs root + msr kernel module)
# --------------------------------------------------------------------------- #
KNOWN_MSRS = {
    0x10: ("TSC", "Time Stamp Counter"),
    0x1B: ("APIC_BASE", "Local APIC base address"),
    0x3A: ("FEATURE_CONTROL", "VMX/SMX lock & enable (Intel)"),
    0x8B: ("PATCH_LEVEL / BIOS_SIGN_ID", "Loaded microcode revision"),
    0xE7: ("MPERF", "Max-performance reference clock counter"),
    0xE8: ("APERF", "Actual performance clock counter"),
    0xFE: ("MTRRcap", "MTRR capabilities"),
    0x174: ("SYSENTER_CS", "SYSENTER code segment"),
    0x179: ("MCG_CAP", "Machine-check capabilities"),
    0x198: ("PERF_STATUS", "Current P-state (Intel)"),
    0x199: ("PERF_CTL", "Requested P-state (Intel)"),
    0x19C: ("THERM_STATUS", "Core thermal status (Intel)"),
    0x1A0: ("MISC_ENABLE", "Misc feature enables (Intel)"),
    0x1A2: ("TEMPERATURE_TARGET", "TjMax (Intel)"),
    0x277: ("PAT", "Page Attribute Table"),
    0x610: ("PKG_POWER_LIMIT", "RAPL package power limit (Intel)"),
    0x611: ("PKG_ENERGY_STATUS", "RAPL package energy (Intel)"),
    0xC0000080: ("EFER", "Extended Feature Enable (LME, LMA, NXE, SVME)"),
    0xC0000081: ("STAR", "SYSCALL target segments"),
    0xC0000082: ("LSTAR", "SYSCALL 64-bit entry point (kernel address)"),
    0xC0000084: ("FMASK", "SYSCALL RFLAGS mask"),
    0xC0000100: ("FS_BASE", "FS segment base"),
    0xC0000101: ("GS_BASE", "GS segment base"),
    0xC0000102: ("KERNEL_GS_BASE", "Swap GS base"),
    0xC0000103: ("TSC_AUX", "TSC_AUX (RDTSCP/RDPID value)"),
    0xC0010015: ("HWCR", "AMD Hardware Configuration"),
    0xC0010061: ("PSTATE_CUR_LIMIT", "AMD P-state current limit"),
    0xC0010062: ("PSTATE_CTL", "AMD P-state control"),
    0xC0010063: ("PSTATE_STAT", "AMD current P-state"),
    0xC0010064: ("PSTATE_DEF0", "AMD P-state 0 definition"),
    0xC0010065: ("PSTATE_DEF1", "AMD P-state 1 definition"),
    0xC0010066: ("PSTATE_DEF2", "AMD P-state 2 definition"),
    0xC0010114: ("VM_CR", "AMD SVM control"),
    0xC0010299: ("RAPL_PWR_UNIT", "AMD RAPL power units"),
    0xC001029A: ("CORE_ENERGY_STAT", "AMD core energy counter"),
    0xC001029B: ("PKG_ENERGY_STAT", "AMD package energy counter"),
    0xC00102F0: ("PPIN_CTL", "AMD PPIN control"),
    0xC00102F1: ("PPIN", "AMD Protected Processor Inventory Number"),
}


class MSRError(Exception):
    pass


def read_msr(addr, cpu=0):
    path = f"/dev/cpu/{cpu}/msr"
    if not os.path.exists(path):
        raise MSRError("/dev/cpu/*/msr missing – run:  sudo modprobe msr   (and run chip.py with sudo)")
    try:
        fd = os.open(path, os.O_RDONLY)
    except PermissionError:
        raise MSRError("permission denied – MSRs need root:  sudo ./chip.py")
    try:
        data = os.pread(fd, 8, addr)
    except OSError as e:
        raise MSRError(f"rdmsr {addr:#x} failed: {e.strerror} (MSR not implemented on this CPU)")
    finally:
        os.close(fd)
    return struct.unpack("<Q", data)[0]


def decode_amd_pstate(v):
    """Zen P-state definition MSR -> (enabled, MHz, voltage)."""
    if not (v >> 63) & 1:
        return None
    fid = v & 0xFF
    did = (v >> 8) & 0x3F
    vid = (v >> 14) & 0xFF
    mhz = (fid * 200 / did) if did else 0
    volts = 1.55 - vid * 0.00625
    return mhz, volts
