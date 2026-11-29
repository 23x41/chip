#!/usr/bin/env python3
"""chip - interact with, inspect, visualise and program your x86-64 processor.

Run with no arguments for the interactive shell, or pass a command:
    ./chip.py info
    ./chip.py asm "mov rax, 5; imul rax, rax"
    ./chip.py monitor
"""
import math
import os
import re
import readline
import shlex
import struct
import subprocess
import sys
import tempfile
import time

from rich import box
from rich.columns import Columns
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape as esc
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

import cpuinfo as ci
import runner as rn
from examples import EXAMPLES

console = Console(highlight=False)
HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY = os.path.expanduser("~/.chip_history")
SCRATCH = os.path.join(HERE, "scratch.asm")

SETTINGS = {"trace": True, "steps": 20000, "timeout": 5000, "showtrace": 200}

machine = None
last = {"src": None, "code": None, "kind": None}


# =========================================================================== #
#  small helpers
# =========================================================================== #
def human_size(s):
    m = re.fullmatch(r"(\d+)K", s or "")
    if m:
        k = int(m.group(1))
        return f"{k // 1024} MiB" if k >= 1024 and k % 1024 == 0 else f"{k} KiB"
    return s or "?"


def bar(pct, width=10):
    pct = max(0.0, min(100.0, pct))
    full = pct / 100 * width
    n = int(full)
    parts = " ▏▎▍▌▋▊▉"
    s = "█" * n
    if n < width:
        s += parts[int((full - n) * 8)]
        s += " " * (width - n - 1)
    color = "green" if pct < 50 else "yellow" if pct < 80 else "red"
    return Text(s, style=color)


def temp_color(c):
    return "green" if c < 60 else "yellow" if c < 80 else "red"


SPARK = "▁▂▃▄▅▆▇█"


def sparkline(vals, lo=0, hi=100):
    out = ""
    for v in vals:
        idx = int((v - lo) / max(hi - lo, 1e-9) * (len(SPARK) - 1))
        out += SPARK[max(0, min(len(SPARK) - 1, idx))]
    return out


def to_signed(v, bits=64):
    return v - (1 << bits) if v >> (bits - 1) & 1 else v


def ascii_of(v, n=8):
    b = v.to_bytes(n, "little")
    return "".join(chr(c) if 32 <= c < 127 else "·" for c in b)


def eval_expr(expr):
    """Evaluate a numeric expression that may use register names and DATA/CODE/STACK_TOP."""
    names = {"DATA": rn.MEM_BASE, "CODE": rn.CODE_BASE, "STACK_TOP": rn.STACK_TOP,
             "data": rn.MEM_BASE, "code": rn.CODE_BASE}
    for n in rn.ALIASES:
        names[n] = machine.get(n)
    expr = expr.strip()
    if not re.fullmatch(r"[\w\s+\-*/()<>|&^~%x.]+", expr):
        raise ValueError(f"bad expression {expr!r}")
    return int(eval(expr, {"__builtins__": {}}, names))


def parse_int(s):
    s = s.strip().replace("_", "")
    if s.lower().startswith("0b"):
        return int(s, 2)
    if re.fullmatch(r"-?[0-9a-fA-F]+h", s):
        return int(s[:-1], 16)
    if re.fullmatch(r"'.{1,8}'", s):
        return int.from_bytes(s[1:-1].encode(), "little")
    try:
        return int(s, 0)
    except ValueError:
        return eval_expr(s)


def flags_text(fl, compact=False):
    t = Text()
    for bit, short, name in rn.FLAG_BITS:
        if short.startswith("IOPL") or short in ("VM", "VIF", "VIP", "NT", "RF"):
            continue
        on = fl >> bit & 1
        if compact:
            if on:
                t.append(short + " ", style="bold yellow")
        else:
            t.append(f" {short}={on} ", style="bold black on yellow" if on else "dim")
    return t


def flag_diff(a, b):
    out = []
    for bit, short, _ in rn.FLAG_BITS:
        x, y = a >> bit & 1, b >> bit & 1
        if x != y and not short.startswith("IOPL") and short not in ("RF", "TF"):
            out.append(f"{short}{'↑' if y else '↓'}")
    return " ".join(out)


# =========================================================================== #
#  CPU information views
# =========================================================================== #
def cmd_info(args):
    """Overview of the processor."""
    sig = ci.signature()
    topo = ci.topology()
    cores = {(t["package"], t["core"]) for t in topo.values()}
    pkgs = {t["package"] for t in topo.values()}
    l3g = {t["l3group"] for t in topo.values() if t["l3group"]}
    pci = ci.proc_cpuinfo()
    c0 = pci[0] if pci else {}
    f0 = ci.freq(0)
    addr = ci.address_sizes()

    t = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
    t.add_column(style="bold cyan", no_wrap=True)
    t.add_column()
    t.add_row("Processor", f"[bold]{ci.brand()}[/]")
    t.add_row("Vendor", ci.vendor())
    t.add_row("Microarchitecture", ci.microarch())
    t.add_row("Family / Model / Stepping",
              f"{sig['family']:#x} ({sig['family']}) / {sig['model']:#x} ({sig['model']}) / {sig['stepping']}"
              f"   [dim]CPUID.1:EAX = {sig['raw']:#010x}[/]")
    t.add_row("Microcode", c0.get("microcode", "?"))
    t.add_row("Sockets / Cores / Threads",
              f"{len(pkgs)} / {len(cores)} / {len(topo)}   "
              f"(SMT {'on' if len(topo) > len(cores) else 'off'}; {len(l3g)} L3 complex(es))")
    if f0["max"]:
        t.add_row("Clock", f"min {f0['min'] / 1000:.0f} MHz · max {f0['max'] / 1000:.0f} MHz · "
                  f"now {f0['cur'] / 1000 if f0['cur'] else 0:.0f} MHz   "
                  f"[dim]driver {f0['driver']} / governor {f0['governor']} / boost "
                  f"{ {True: 'on', False: 'off', None: '?'}[ci.boost_state()]}[/]")
    elif "cpu MHz" in c0:
        t.add_row("Clock", f"{c0['cpu MHz']} MHz")
    cs = ci.caches(0)
    inst = ci.cache_instances()
    cstr = []
    for c in cs:
        n = inst.get((c["level"], c["type"]), 1)
        tag = f"L{c['level']}{'d' if c['type'] == 'Data' else 'i' if c['type'] == 'Instruction' else ''}"
        cstr.append(f"{tag} {human_size(c['size'])} ×{n} ({c['ways']}-way)")
    t.add_row("Caches", " · ".join(cstr))
    if addr:
        t.add_row("Address bits", f"{addr['physical']}-bit physical ({2 ** addr['physical'] / 2 ** 40:.0f} TiB), "
                  f"{addr['virtual']}-bit virtual")
    comps, cur, mx = ci.xcr0_components()
    t.add_row("XSAVE state", ", ".join(comps) + f"   [dim]({cur} bytes in use, max {mx})[/]")
    temps = ci.cpu_temps()
    if temps:
        t.add_row("Temperature", "  ".join(f"{l} [{temp_color(v)}]{v:.1f}°C[/]" for _, l, v, _ in temps))
    t.add_row("Bogomips", c0.get("bogomips", "?"))
    feats = ci.features()
    have = [f[1] for f in feats if f[2]]
    t.add_row("Key ISA extensions", ", ".join(have))
    vul = ci.vulnerabilities()
    bad = [n for n, s in vul if s.startswith("Vulnerable")]
    t.add_row("Vulnerabilities",
              f"[red]{', '.join(bad)}[/]" if bad else f"[green]none unmitigated[/] ({len(vul)} checked)")
    t.add_row("Load average", ci.loadavg())
    console.print(Panel(t, title="[bold]Your CPU[/]", border_style="cyan"))


def cmd_features(args):
    """features [filter]  – every CPUID feature bit, decoded and explained."""
    flt = args[0].lower() if args else None
    feats = ci.features()
    cats = []
    for f in feats:
        if f[0] not in cats:
            cats.append(f[0])
    panels = []
    for cat in cats:
        t = Table(box=box.SIMPLE_HEAD, show_edge=False, expand=True)
        t.add_column("", width=2)
        t.add_column("feature", style="bold")
        t.add_column("what it is")
        t.add_column("where", style="dim")
        rows = 0
        for c, name, ok, desc, loc in feats:
            if c != cat:
                continue
            if flt and flt not in name.lower() and flt not in desc.lower() and flt != cat.lower():
                continue
            t.add_row("[green]✔[/]" if ok else "[red]✘[/]", name if ok else f"[dim]{name}[/]",
                      desc if ok else f"[dim]{desc}[/]", loc)
            rows += 1
        if rows:
            panels.append(Panel(t, title=f"[bold]{cat}[/]", border_style="blue"))
    for p in panels:
        console.print(p)
    flags = (ci.proc_cpuinfo() or [{}])[0].get("flags", "").split()
    if not flt:
        console.print(f"[dim]Kernel reports {len(flags)} flags in /proc/cpuinfo – `cpuflags` to list them all.[/]")


def cmd_cpuflags(args):
    """cpuflags – all flags the kernel reports in /proc/cpuinfo."""
    c0 = (ci.proc_cpuinfo() or [{}])[0]
    for key in ("flags", "bugs", "power management"):
        if key in c0:
            console.print(Panel(Columns(sorted(c0[key].split()), padding=(0, 2)),
                                title=key, border_style="blue"))


def cmd_cpuid(args):
    """cpuid [leaf [subleaf [cpu]]] | cpuid dump  – execute CPUID and decode it."""
    if not args or args[0] == "dump":
        d = ci.cpuid_dump()
        t = Table(box=box.SIMPLE_HEAD, title="CPUID – every leaf")
        for c in ("leaf", "sub", "EAX", "EBX", "ECX", "EDX", "ascii"):
            t.add_column(c, style="cyan" if c in ("leaf", "sub") else None)
        for (l, s), (a, b, c, dd) in sorted(d.items()):
            asc = "".join(ch if 32 <= ord(ch) < 127 else "·"
                          for ch in struct.pack("<4I", a, b, c, dd).decode("latin1"))
            t.add_row(f"{l:#010x}", str(s), f"{a:08x}", f"{b:08x}", f"{c:08x}", f"{dd:08x}", asc)
        console.print(t)
        return
    leaf = parse_int(args[0])
    sub = parse_int(args[1]) if len(args) > 1 else 0
    cpu = int(args[2]) if len(args) > 2 else None
    r = rn.cpuid_raw(leaf, sub, cpu).get((leaf, sub), (0, 0, 0, 0))
    t = Table(box=box.ROUNDED, title=f"CPUID leaf {leaf:#x} sub {sub}" + (f" on cpu{cpu}" if cpu is not None else ""))
    t.add_column("reg", style="bold cyan")
    t.add_column("hex")
    t.add_column("binary (31 → 0)")
    t.add_column("ascii")
    for name, v in zip(("EAX", "EBX", "ECX", "EDX"), r):
        b = f"{v:032b}"
        t.add_row(name, f"{v:#010x}", " ".join(b[i:i + 8] for i in range(0, 32, 8)), ascii_of(v, 4))
    console.print(t)
    # decode the bits we know about
    known = [f for f in ci.FEATURES if f[0] == leaf and f[1] == sub]
    if known:
        t2 = Table(box=box.SIMPLE, title="known bits")
        t2.add_column("reg")
        t2.add_column("bit")
        t2.add_column("feature")
        t2.add_column("")
        for _, _, reg, bit, name, _, desc in sorted(known, key=lambda x: (x[2], x[3])):
            on = r[reg] >> bit & 1
            t2.add_row("ABCD"[reg].join(["E", "X"]), str(bit),
                       f"{name} – {desc}", "[green]1[/]" if on else "[red]0[/]")
        console.print(t2)
    if leaf == 1:
        b = r[1]
        console.print(f"  initial APIC id = {b >> 24}, logical cpus/pkg = {(b >> 16) & 0xFF}, "
                      f"CLFLUSH line = {((b >> 8) & 0xFF) * 8} bytes")


def chip_map_renderable(usage=None, freqs=None, temps=None):
    """Build a picture of the die: packages → L3 complexes → cores → threads."""
    topo = ci.topology()
    caches = ci.caches(0)
    csize = {}
    for c in caches:
        tag = f"L{c['level']}{'d' if c['type'] == 'Data' else 'i' if c['type'] == 'Instruction' else ''}"
        csize[tag] = human_size(c["size"]).replace(" ", "")
    pkgs = {}
    for cpu, t in topo.items():
        grp = t["l3group"] or tuple(sorted(topo))
        pkgs.setdefault(t["package"], {}).setdefault(grp, {}).setdefault(t["core"], []).append(cpu)
    out = []
    for pkg, groups in sorted(pkgs.items()):
        gpanels = []
        for gi, (grp, cores) in enumerate(sorted(groups.items())):
            cboxes = []
            for core, threads in sorted(cores.items()):
                lines = Text()
                lines.append(f"Core {core}\n", style="bold")
                for th in sorted(threads):
                    lines.append(f"cpu{th:<2} ", style="cyan")
                    if usage is not None:
                        u = usage.get(th, 0)
                        lines.append_text(bar(u, 6))
                        lines.append(f"{u:4.0f}%")
                    lines.append("\n")
                if freqs is not None:
                    f = max((freqs.get(th) or 0) for th in threads)
                    lines.append(f"{f / 1e6:.2f} GHz\n", style="magenta")
                lines.append(f"L1d {csize.get('L1d', '?')} L1i {csize.get('L1i', '?')}\nL2 {csize.get('L2', '?')}",
                             style="dim")
                style = "white"
                if usage is not None:
                    u = max(usage.get(th, 0) for th in threads)
                    style = "green" if u < 50 else "yellow" if u < 80 else "red"
                cboxes.append(Panel(lines, border_style=style, box=box.ROUNDED, padding=(0, 1)))
            per_row = 4
            rows = [Columns(cboxes[i:i + per_row], equal=True) for i in range(0, len(cboxes), per_row)]
            gpanels.append(Panel(Group(*rows),
                                 title=f"[bold]Core complex {gi}[/] – shared L3 {csize.get('L3', '?')}",
                                 subtitle=f"cpus {','.join(map(str, grp))}" if len(grp) < 20 else None,
                                 border_style="blue"))
        sub = None
        if temps:
            sub = "  ".join(f"{l} [{temp_color(v)}]{v:.1f}°C[/]" for _, l, v, _ in temps)
        out.append(Panel(Group(*gpanels), title=f"[bold cyan]Package {pkg}: {ci.brand()}[/]",
                         subtitle=sub, border_style="cyan"))
    return Group(*out)


def cmd_map(args):
    """map – a visual layout of your chip (packages, core complexes, cores, threads, caches)."""
    s1 = ci.proc_stat()
    time.sleep(0.25)
    s2 = ci.proc_stat()
    usage = {c: 100 * (s2[c][0] - s1[c][0]) / max(1, s2[c][1] - s1[c][1]) for c in s2 if c >= 0}
    freqs = {c: ci.freq(c)["cur"] for c in ci.cpu_list()}
    console.print(chip_map_renderable(usage, freqs, ci.cpu_temps()))


def cmd_caches(args):
    """caches – the cache hierarchy in detail."""
    t = Table(box=box.ROUNDED, title="Cache hierarchy (cpu0's view)")
    for c in ("level", "type", "size", "ways", "line", "sets", "instances", "shared by cpus"):
        t.add_column(c)
    inst = ci.cache_instances()
    for c in ci.caches(0):
        t.add_row(f"L{c['level']}", c["type"], human_size(c["size"]), c["ways"], c["line"] + " B", c["sets"],
                  str(inst.get((c["level"], c["type"]), "?")), c["shared"])
    console.print(t)
    console.print("[dim]Try:  ex brand, or `bench` a memory access loop to feel cache latency.[/]")


def cmd_topology(args):
    """topology – logical cpu → core / package / L3 mapping and APIC ids."""
    t = Table(box=box.SIMPLE_HEAD, title="Topology")
    for c in ("cpu", "package", "die", "core", "SMT siblings", "L3 group", "APIC id", "MHz now"):
        t.add_column(c)
    for cpu, tp in sorted(ci.topology().items()):
        try:
            apic = rn.cpuid_raw(1, 0, cpu)[(1, 0)][1] >> 24
        except Exception:
            apic = "?"
        f = ci.freq(cpu)["cur"]
        t.add_row(str(cpu), str(tp["package"]), str(tp["die"]), str(tp["core"]),
                  ",".join(map(str, tp["siblings"])),
                  ",".join(map(str, tp["l3group"] or ())), str(apic), f"{f / 1000:.0f}" if f else "?")
    console.print(t)


def cmd_freq(args):
    """freq – clock speeds, governors, boost, P-states."""
    t = Table(box=box.SIMPLE_HEAD, title="Frequency per logical cpu")
    for c in ("cpu", "now MHz", "", "min", "max", "governor", "EPP"):
        t.add_column(c)
    for cpu in ci.cpu_list():
        f = ci.freq(cpu)
        if not f["cur"]:
            continue
        pct = 100 * f["cur"] / max(1, f["max"] or f["cur"])
        t.add_row(str(cpu), f"{f['cur'] / 1000:.0f}", bar(pct, 15), f"{(f['min'] or 0) / 1000:.0f}",
                  f"{(f['max'] or 0) / 1000:.0f}", f["governor"] or "?", f["epp"] or "")
    console.print(t)
    f0 = ci.freq(0)
    console.print(f"driver: [bold]{f0['driver']}[/]   amd_pstate: {ci.amd_pstate_status() or '-'}   "
                  f"boost: {ci.boost_state()}   available governors: {f0['avail_gov']}")
    if f0["avail_freqs"]:
        console.print(f"P-state frequencies (kHz): {f0['avail_freqs']}")
    console.print("[dim]Change governor:  echo performance | sudo tee /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor[/]")


def cmd_temps(args):
    """temps – every temperature sensor (CPU die, CCDs, NVMe, GPU...)."""
    t = Table(box=box.SIMPLE_HEAD, title="Temperature sensors")
    for c in ("chip", "sensor", "°C", "", "crit/max"):
        t.add_column(c)
    for chip, label, v, crit in ci.temps():
        t.add_row(chip, label, f"[{temp_color(v)}]{v:.1f}[/]", bar(v, 20), f"{crit:.0f}" if crit else "")
    console.print(t)
    pw = ci.power_sensors()
    if pw:
        t2 = Table(box=box.SIMPLE_HEAD, title="Power / voltage / current sensors")
        for c in ("chip", "sensor", "value"):
            t2.add_column(c)
        for chip, label, v, unit in pw:
            t2.add_row(chip, label, f"{v:.3f} {unit}")
        console.print(t2)


def cmd_power(args):
    """power – package energy / power draw (RAPL / amd_energy if available)."""
    e1 = ci.rapl_energy()
    if not e1:
        console.print("[yellow]No readable energy counters in /sys/class/powercap "
                      "(may need root: sudo ./chip.py, or the amd_energy / intel_rapl driver).[/]")
        cmd_temps([])
        return
    time.sleep(1)
    e2 = ci.rapl_energy()
    t = Table(box=box.SIMPLE_HEAD, title="Power draw (1 s sample)")
    t.add_column("domain")
    t.add_column("watts")
    for k in e1:
        if k in e2:
            t.add_row(k, f"{(e2[k] - e1[k]) / 1e6:.2f} W")
    console.print(t)


def cmd_idle(args):
    """idle [cpu] – CPU idle (C-) states and how much time is spent in each."""
    cpu = int(args[0]) if args else 0
    t = Table(box=box.SIMPLE_HEAD, title=f"C-states of cpu{cpu}")
    for c in ("state", "description", "exit latency µs", "entered", "time s", "disabled"):
        t.add_column(c)
    for s in ci.cpuidle_states(cpu):
        t.add_row(s["name"] or "", s["desc"] or "", s["latency"] or "", s["usage"] or "",
                  f"{int(s['time'] or 0) / 1e6:.1f}", s["disabled"] or "")
    console.print(t)


def cmd_vulns(args):
    """vulns – speculative-execution & hardware vulnerability status."""
    t = Table(box=box.SIMPLE_HEAD, title="Hardware vulnerabilities (kernel view)")
    t.add_column("issue", style="bold")
    t.add_column("status")
    for n, s in ci.vulnerabilities():
        style = "green" if s.startswith("Not affected") else "red" if s.startswith("Vulnerable") else "yellow"
        t.add_row(n, f"[{style}]{s}[/]")
    console.print(t)


def cmd_interrupts(args):
    """interrupts [n] – busiest interrupt sources and their spread over cpus."""
    n = int(args[0]) if args else 15
    rows = ci.interrupts_summary()[:n]
    t = Table(box=box.SIMPLE_HEAD, title="Top interrupts")
    t.add_column("irq")
    t.add_column("total", justify="right")
    t.add_column("spread across cpus")
    t.add_column("source")
    for name, tot, counts, desc in rows:
        m = max(counts) if counts else 1
        t.add_row(name, f"{tot:,}", sparkline([c / max(m, 1) * 100 for c in counts]), desc[:50])
    console.print(t)


def cmd_msr(args):
    """msr list | msr <addr|name> [cpu|all] – read model-specific registers (root)."""
    if not args or args[0] == "list":
        t = Table(box=box.SIMPLE_HEAD, title="Known MSRs  (read with: msr <addr|name> \\[cpu|all])")
        for c in ("address", "name", "meaning", "value (cpu0)"):
            t.add_column(c)
        err = None
        for a, (n, d) in sorted(ci.KNOWN_MSRS.items()):
            try:
                v = f"{ci.read_msr(a):#018x}"
            except ci.MSRError as e:
                v = "[dim]–[/]"
                err = err or str(e)
            t.add_row(f"{a:#x}", n, d, v)
        console.print(t)
        if err:
            console.print(f"[yellow]{err}[/]")
        return
    a = None
    for addr, (n, _) in ci.KNOWN_MSRS.items():
        if args[0].upper() in n.split(" / "):
            a = addr
    if a is None:
        a = parse_int(args[0])
    cpus = ci.cpu_list() if len(args) > 1 and args[1] == "all" else [int(args[1]) if len(args) > 1 else 0]
    name = ci.KNOWN_MSRS.get(a, ("?", ""))[0]
    t = Table(box=box.SIMPLE_HEAD, title=f"MSR {a:#x} {name}")
    t.add_column("cpu")
    t.add_column("hex")
    t.add_column("decoded")
    for c in cpus:
        try:
            v = ci.read_msr(a, c)
        except ci.MSRError as e:
            console.print(f"[red]{e}[/]")
            return
        dec = ""
        if 0xC0010064 <= a <= 0xC001006B:
            p = ci.decode_amd_pstate(v)
            dec = f"{p[0]:.0f} MHz @ {p[1]:.3f} V" if p else "disabled"
        elif a == 0xC0000080:
            dec = " ".join(n for b, n in ((0, "SCE"), (8, "LME"), (10, "LMA"), (11, "NXE"), (12, "SVME"))
                           if v >> b & 1)
        elif a == 0x8B:
            dec = f"microcode rev {v >> 32 if v >> 32 else v:#x}"
        t.add_row(str(c), f"{v:#018x}", dec)
    console.print(t)


def cmd_pstates(args):
    """pstates – decode AMD hardware P-state table from MSRs (root)."""
    t = Table(box=box.SIMPLE_HEAD, title="Hardware P-states")
    for c in ("P", "MHz", "voltage", "raw"):
        t.add_column(c)
    for i in range(8):
        try:
            v = ci.read_msr(0xC0010064 + i)
        except ci.MSRError as e:
            console.print(f"[red]{e}[/]")
            return
        p = ci.decode_amd_pstate(v)
        t.add_row(f"P{i}", f"{p[0]:.0f}" if p else "-", f"{p[1]:.3f} V" if p else "-", f"{v:#018x}")
    console.print(t)


def cmd_cpuinfo(args):
    """cpuinfo [cpu] – raw /proc/cpuinfo record."""
    cpu = int(args[0]) if args else 0
    rec = ci.proc_cpuinfo()[cpu]
    t = Table(box=box.SIMPLE, show_header=False)
    t.add_column(style="cyan")
    t.add_column()
    for k, v in rec.items():
        if k == "flags":
            v = f"{len(v.split())} flags (see `cpuflags`)"
        t.add_row(k, v)
    console.print(t)


def cmd_monitor(args):
    """monitor [secs] – live dashboard: per-core load, clocks, temperatures (Ctrl-C to stop)."""
    interval = float(args[0]) if args else 1.0
    hist = []
    prev = ci.proc_stat()
    prev_e = ci.rapl_energy()
    tprev = time.time()

    def render():
        nonlocal prev, prev_e, tprev
        cur = ci.proc_stat()
        usage = {c: 100 * (cur[c][0] - prev[c][0]) / max(1, cur[c][1] - prev[c][1]) for c in cur}
        prev = cur
        freqs = {c: ci.freq(c)["cur"] for c in ci.cpu_list()}
        temps = ci.cpu_temps()
        tot = usage.get(-1, 0)
        hist.append(tot)
        del hist[:-60]
        e = ci.rapl_energy()
        now = time.time()
        watts = ""
        if e and prev_e:
            watts = "  ".join(f"{k.split(':')[0]} {(e[k] - prev_e.get(k, e[k])) / 1e6 / (now - tprev):.1f} W"
                              for k in e)
        prev_e, tprev = e, now
        fl = [f for f in freqs.values() if f]
        head = Text()
        head.append(f"CPU total {tot:5.1f}%  ", style="bold")
        head.append_text(bar(tot, 20))
        head.append(f"   load {ci.loadavg().split(' ')[:3]}   ")
        if fl:
            head.append(f"clock avg {sum(fl) / len(fl) / 1e6:.2f} GHz, max {max(fl) / 1e6:.2f} GHz   ", style="magenta")
        if watts:
            head.append(watts, style="yellow")
        head.append("\nlast 60 samples: ", style="dim")
        head.append(sparkline(hist), style="green")
        mi = ci.meminfo()
        head.append(f"\nRAM free {mi.get('MemAvailable', '?')} of {mi.get('MemTotal', '?')}", style="dim")
        return Group(Panel(head, title="chip monitor  (Ctrl-C to exit)", border_style="green"),
                     chip_map_renderable(usage, freqs, temps))

    time.sleep(0.3)
    try:
        with Live(render(), console=console, refresh_per_second=4, screen=True) as live:
            while True:
                time.sleep(interval)
                live.update(render())
    except KeyboardInterrupt:
        pass


# =========================================================================== #
#  Machine state views
# =========================================================================== #
def regs_table(regs, prev=None):
    t = Table(box=box.SIMPLE_HEAD, title="General purpose registers", show_edge=False)
    t.add_column("reg", style="bold cyan")
    t.add_column("hex (64-bit)")
    t.add_column("unsigned", justify="right")
    t.add_column("signed", justify="right")
    t.add_column("ascii")
    for r in rn.GPR + ["rip"]:
        v = regs[r]
        changed = prev is not None and prev.get(r) != v
        st = "bold black on yellow" if changed else ""
        hx = f"{v:016x}"
        hx = Text(hx[:8] + "_" + hx[8:], style=st)
        t.add_row(r, hx, f"{v}", f"{to_signed(v)}", ascii_of(v))
    return t


def cmd_regs(args):
    """regs – show all registers."""
    console.print(regs_table(machine.regs))
    console.print(Text("rflags ") + Text(f"{machine.regs['rflags']:#010x} ") + flags_text(machine.regs["rflags"]))


def cmd_flags(args):
    """flags – the RFLAGS register bit by bit."""
    fl = machine.regs["rflags"]
    t = Table(box=box.ROUNDED, title=f"RFLAGS = {fl:#x}")
    t.add_column("bit")
    t.add_column("flag", style="bold")
    t.add_column("meaning")
    t.add_column("value")
    for bit, short, name in rn.FLAG_BITS:
        on = fl >> bit & 1
        t.add_row(str(bit), short, name, "[bold green]1[/]" if on else "[dim]0[/]")
    console.print(t)
    console.print("[dim]Set one with e.g. `set cf 1`.  Condition codes: "
                  "e/z=ZF  b/c=CF  l=SF≠OF  le=ZF|SF≠OF  a=!CF&!ZF  s=SF  o=OF  p=PF[/]")


def vec_lanes(b, fmt):
    sizes = {"f32": (4, "<f"), "f64": (8, "<d"), "i8": (1, "<b"), "u8": (1, "<B"), "i16": (2, "<h"),
             "u16": (2, "<H"), "i32": (4, "<i"), "u32": (4, "<I"), "i64": (8, "<q"), "u64": (8, "<Q")}
    if fmt == "hex":
        return " ".join(b[i:i + 4][::-1].hex() for i in range(len(b) - 4, -4, -4))
    n, f = sizes[fmt]
    vals = [struct.unpack(f, b[i:i + n])[0] for i in range(0, len(b), n)]
    vals.reverse()  # highest lane first, like Intel docs
    if fmt.startswith("f"):
        return " ".join(f"{v:.6g}" for v in vals)
    return " ".join(str(v) for v in vals)


def cmd_xmm(args, ymm=False):
    """xmm [hex|f32|f64|i8|u8|i16|i32|i64]  – SSE registers (highest lane on the left)."""
    fmt = args[0] if args else "hex"
    t = Table(box=box.SIMPLE_HEAD, title=f"{'YMM (256-bit AVX)' if ymm else 'XMM (128-bit SSE)'} registers as {fmt}")
    t.add_column("reg", style="bold cyan")
    t.add_column("value  (lane N … lane 0)")
    for i in range(16):
        b = machine.xmm[i] + (machine.ymmh[i] if ymm else b"")
        dim = not any(b)
        t.add_row(f"{'y' if ymm else 'x'}mm{i}", Text(vec_lanes(b, fmt), style="dim" if dim else ""))
    console.print(t)
    console.print(f"MXCSR = {machine.mxcsr:#06x}  (rounding: "
                  f"{['nearest', 'down', 'up', 'toward zero'][(machine.mxcsr >> 13) & 3]}, "
                  f"exceptions masked: {'yes' if (machine.mxcsr >> 7 & 0x3F) == 0x3F else 'partial'})")


def cmd_ymm(args):
    """ymm [hex|f32|f64|i8|i16|i32|i64]  – 256-bit AVX registers (YMM = XMM + upper half)."""
    cmd_xmm(args, ymm=True)


def cmd_fpu(args):
    """fpu – x87 floating point stack (80-bit registers)."""
    top = (machine.fsw >> 11) & 7
    t = Table(box=box.SIMPLE_HEAD, title=f"x87 FPU   FCW={machine.fcw:#06x}  FSW={machine.fsw:#06x}  TOP={top}")
    t.add_column("st(i)", style="bold cyan")
    t.add_column("value")
    t.add_column("raw 80-bit")
    for i in range(8):
        b = machine.st[i]
        t.add_row(f"st{i}", f"{rn.f80_to_float(b):.18g}", b[::-1].hex())
    console.print(t)
    exc = [n for bit, n in ((0, "IE"), (1, "DE"), (2, "ZE"), (3, "OE"), (4, "UE"), (5, "PE"), (6, "SF"))
           if machine.fsw >> bit & 1]
    console.print(f"status exceptions: {' '.join(exc) or 'none'}   "
                  f"condition codes C0..C3: {machine.fsw >> 8 & 1}{machine.fsw >> 9 & 1}{machine.fsw >> 10 & 1}{machine.fsw >> 14 & 1}")


def hexdump(data, base, highlight=None, width=16):
    out = Text()
    for off in range(0, len(data), width):
        chunk = data[off:off + width]
        out.append(f"{base + off:#010x}  ", style="cyan")
        for i in range(width):
            if i < len(chunk):
                a = base + off + i
                st = "bold black on yellow" if highlight and a in highlight else ("dim" if chunk[i] == 0 else "")
                out.append(f"{chunk[i]:02x} ", style=st)
            else:
                out.append("   ")
            if i == 7:
                out.append(" ")
        out.append(" │")
        out.append("".join(chr(c) if 32 <= c < 127 else "·" for c in chunk), style="green")
        out.append("│\n")
    return out


def cmd_mem(args):
    """mem [addr] [len]  – hexdump scratch memory (addr may be e.g. DATA+0x40 or rsp)."""
    addr = eval_expr(args[0]) if args else rn.MEM_BASE
    ln = parse_int(args[1]) if len(args) > 1 else 128
    off = addr - rn.MEM_BASE
    if off < 0 or off >= rn.MEM_SIZE:
        console.print(f"[red]only the scratch area {rn.MEM_BASE:#x}-{rn.STACK_TOP:#x} is viewable[/]")
        return
    console.print(hexdump(machine.mem[off:off + ln], addr))


def cmd_poke(args):
    """poke <addr> <hex bytes | "string" | q|d|w|b value>  – write scratch memory."""
    if len(args) < 2:
        console.print("usage: poke DATA 41 42 43   |   poke DATA \"hi\"   |   poke DATA+8 q 0x1234")
        return
    addr = eval_expr(args[0])
    if args[1] in ("q", "d", "w", "b"):
        n = {"q": 8, "d": 4, "w": 2, "b": 1}[args[1]]
        data = (parse_int(args[2]) & ((1 << (8 * n)) - 1)).to_bytes(n, "little")
    elif len(args) == 2 and not re.fullmatch(r"[0-9a-fA-Fx\\ ,]+", args[1]):
        data = args[1].encode().decode("unicode_escape").encode("latin1")
    else:
        data = rn.parse_hex(" ".join(args[1:]))
    off = addr - rn.MEM_BASE
    if off < 0 or off + len(data) > rn.MEM_SIZE:
        console.print("[red]outside scratch memory[/]")
        return
    machine.mem[off:off + len(data)] = data
    console.print(hexdump(machine.mem[off & ~15:(off & ~15) + max(16, len(data) + 16)], addr & ~15,
                          set(range(addr, addr + len(data)))))


def cmd_stack(args):
    """stack [n] – qwords on the stack from RSP upward."""
    n = int(args[0]) if args else 16
    rsp = machine.regs["rsp"]
    t = Table(box=box.SIMPLE_HEAD, title=f"Stack (rsp = {rsp:#x}, grows ↓)")
    t.add_column("address")
    t.add_column("value")
    t.add_column("")
    for i in range(n):
        a = rsp + i * 8
        off = a - rn.MEM_BASE
        if off < 0 or off + 8 > rn.MEM_SIZE:
            break
        v = int.from_bytes(machine.mem[off:off + 8], "little")
        note = "← rsp" if i == 0 else ""
        if a == machine.regs["rbp"]:
            note += " ← rbp"
        if rn.CODE_BASE <= v < rn.CODE_BASE + rn.CODE_SIZE:
            note += "  (code address / return addr?)"
        t.add_row(f"{a:#x}", f"{v:#018x}", note)
    console.print(t)
    if rsp >= rn.STACK_TOP:
        console.print("[dim]stack is empty[/]")


def cmd_set(args):
    """set <reg> <value>  – e.g. set rax 0x10 · set al 5 · set zf 1 · set xmm0 f32 1 2 3 4 · set mxcsr 0x1f80
       set trace on|off · set steps N · set timeout ms"""
    if not args:
        console.print(SETTINGS)
        return
    if "=" in args[0] and len(args) == 1:
        args = args[0].split("=", 1)
    name = args[0].lower()
    if name in SETTINGS:
        v = args[1]
        SETTINGS[name] = v in ("on", "1", "true", "yes") if isinstance(SETTINGS[name], bool) else int(v)
        console.print(f"{name} = {SETTINGS[name]}")
        return
    for bit, short, _ in rn.FLAG_BITS:
        if name == short.lower():
            v = parse_int(args[1]) & 1
            machine.regs["rflags"] = (machine.regs["rflags"] & ~(1 << bit)) | (v << bit)
            console.print(flags_text(machine.regs["rflags"]))
            return
    m = re.fullmatch(r"([xy])mm(\d+)", name)
    if m and len(args) > 2:
        fmt = args[1]
        sizes = {"f32": (4, "<f"), "f64": (8, "<d"), "i8": (1, "<b"), "i16": (2, "<h"), "i32": (4, "<i"),
                 "i64": (8, "<q"), "u8": (1, "<B"), "u32": (4, "<I"), "u64": (8, "<Q")}
        n, f = sizes[fmt]
        vals = args[2:]
        lanes = (32 if m.group(1) == "y" else 16) // n
        vals = list(reversed(vals))  # given high-lane first
        vals += ["0"] * (lanes - len(vals))
        b = b"".join(struct.pack(f, float(v) if fmt.startswith("f") else parse_int(v)) for v in vals[:lanes])
        i = int(m.group(2))
        machine.xmm[i] = b[:16]
        if m.group(1) == "y":
            machine.ymmh[i] = b[16:32]
        cmd_xmm([fmt], ymm=m.group(1) == "y")
        return
    try:
        v = parse_int(" ".join(args[1:])) & ((1 << 256) - 1 if "mm" in name else (1 << 64) - 1)
        machine.set(name, v)
    except KeyError:
        console.print(f"[red]unknown register {name}[/]")
        return
    if "mm" not in name and name != "mxcsr":
        console.print(f"{name} = {machine.get(name):#x}")


def cmd_reset(args):
    """reset – zero all registers and memory."""
    machine.reset()
    console.print("[green]machine state reset[/] (rsp = STACK_TOP, rflags = 0x202, memory zeroed)")


def cmd_calc(args):
    """calc <expr>  – show a number as hex/dec/bin/float/ascii (registers usable: calc rax*2)."""
    v = parse_int(" ".join(args))
    u = v & ((1 << 64) - 1)
    t = Table(box=box.SIMPLE, show_header=False)
    t.add_column(style="cyan")
    t.add_column()
    t.add_row("dec", f"{v}")
    t.add_row("hex", f"{u:#x}")
    t.add_row("signed 64", str(to_signed(u)))
    t.add_row("signed 32", str(to_signed(u & 0xFFFFFFFF, 32)))
    t.add_row("binary", " ".join(f"{u:064b}"[i:i + 8] for i in range(0, 64, 8)))
    t.add_row("as f64", f"{struct.unpack('<d', u.to_bytes(8, 'little'))[0]:.17g}")
    t.add_row("as f32", f"{struct.unpack('<f', (u & 0xFFFFFFFF).to_bytes(4, 'little'))[0]:.9g}")
    t.add_row("ascii (LE)", ascii_of(u))
    t.add_row("popcount", str(bin(u).count("1")))
    console.print(t)


# =========================================================================== #
#  Execution
# =========================================================================== #
def show_result(res, src_code, before_regs, before_mem):
    code = src_code
    status_style = {"ok": "bold green", "fault": "bold red", "exit": "bold yellow", "steplimit": "bold yellow",
                    "timeout": "bold red", "break": "bold yellow", "killed": "bold red", "error": "bold red"}
    # ---- trace table ----
    if res.trace and len(res.trace) > 1:
        t = Table(box=box.SIMPLE_HEAD, title="Execution trace (each instruction executed on your real CPU)",
                  show_edge=False)
        t.add_column("#", justify="right", style="dim")
        t.add_column("address", style="cyan")
        t.add_column("bytes", style="dim")
        t.add_column("instruction", style="bold")
        t.add_column("effect")
        steps = res.trace
        limit = SETTINGS["showtrace"]
        idx = list(range(1, len(steps)))
        skipped = 0
        if len(idx) > limit:
            skipped = len(idx) - limit
            idx = idx[:limit // 2] + [None] + idx[-limit // 2:]
        for i in idx:
            if i is None:
                t.add_row("…", "", "", f"[dim]{skipped} steps hidden (set showtrace N)[/]", "")
                continue
            a, b = steps[i - 1], steps[i]
            rip = a[16]
            ins = rn.insn_at(code, rip)
            if ins:
                txt, by = esc(f"{ins.mnemonic} {ins.op_str}"), bytes(ins.bytes).hex(" ")
            else:
                txt, by = "[dim](outside program / syscall)[/]", ""
            eff = []
            for k, r in enumerate(rn.GPR):
                if a[k] != b[k]:
                    eff.append(f"[yellow]{r}[/]={b[k]:#x}")
            fd = flag_diff(a[17], b[17])
            if fd:
                eff.append(f"[magenta]{fd}[/]")
            if ins and b[16] != rip + ins.size:
                eff.append(f"[blue]jump→{b[16]:#x}[/]")
            t.add_row(str(i), f"{rip:#x}", by, txt, " ".join(eff))
        if res.status == "fault":
            rip = res.regs["rip"]
            ins = rn.insn_at(code, rip)
            t.add_row("💥", f"{rip:#x}", bytes(ins.bytes).hex(" ") if ins else "",
                      f"[red]{esc(ins.mnemonic + ' ' + ins.op_str)}[/]" if ins else "?", f"[red]{res.fault_text}[/]")
        console.print(t)
    # ---- status ----
    msg = {"ok": f"completed {res.steps} instruction(s)" if SETTINGS["trace"] else "completed",
           "fault": f"CPU EXCEPTION at {res.regs['rip']:#x}: {res.fault_text}",
           "exit": f"program called exit({res.exitcode})",
           "steplimit": f"stopped after {res.steps} steps (set steps N to raise limit)",
           "timeout": "timed out (infinite loop?) – state not saved",
           "break": f"hit int3 breakpoint at {res.regs['rip']:#x}",
           "killed": f"process killed by signal {res.sig}",
           "error": f"error: {res.error}"}[res.status]
    console.print(Text(f"■ {msg}", style=status_style[res.status]))
    if res.output:
        console.print(Panel(Text(res.output.decode(errors="replace").rstrip("\n")),
                            title="program output (stdout/stderr)", border_style="green"))
    if res.status in ("timeout", "error", "killed", "exit"):
        return
    # ---- registers ----
    console.print(regs_table(machine.regs, before_regs))
    console.print(Text("rflags ") + Text(f"{machine.regs['rflags']:#010x} ") + flags_text(machine.regs["rflags"]))
    # ---- vector regs that changed ----
    # ---- memory diff ----
    if res.mem_valid:
        changed = [i for i in range(rn.MEM_SIZE) if machine.mem[i] != before_mem[i]]
        if changed:
            lines = sorted({i & ~15 for i in changed})
            hl = {rn.MEM_BASE + i for i in changed}
            console.print(f"[bold]memory changed[/] ({len(changed)} bytes):")
            shown = 0
            prevl = None
            for ln in lines:
                if shown >= 12:
                    console.print(f"[dim]… {len(lines) - shown} more lines[/]")
                    break
                if prevl is not None and ln != prevl + 16:
                    console.print("[dim]          …[/]")
                console.print(hexdump(machine.mem[ln:ln + 16], rn.MEM_BASE + ln, hl), end="")
                prevl = ln
                shown += 1


def show_vec_changes(before_xmm, before_ymmh):
    ch = [i for i in range(16) if machine.xmm[i] != before_xmm[i] or machine.ymmh[i] != before_ymmh[i]]
    if not ch:
        return
    t = Table(box=box.SIMPLE_HEAD, title="vector registers changed", show_edge=False)
    t.add_column("reg", style="bold cyan")
    t.add_column("hex")
    t.add_column("as f32")
    t.add_column("as i32")
    for i in ch:
        wide = any(machine.ymmh[i]) or any(before_ymmh[i])
        b = machine.xmm[i] + (machine.ymmh[i] if wide else b"")
        t.add_row(f"{'y' if wide else 'x'}mm{i}", vec_lanes(b, "hex"), vec_lanes(b, "f32"), vec_lanes(b, "i32"))
    console.print(t)


def execute(code, src=None, mode=None):
    if not code:
        console.print("[yellow]nothing to run[/]")
        return
    mode = mode or ("trace" if SETTINGS["trace"] else "run")
    last["code"] = code
    last["src"] = src
    before_regs = dict(machine.regs)
    before_mem = bytes(machine.mem)
    bx, by = list(machine.xmm), list(machine.ymmh)
    bst = list(machine.st)
    res = machine.run(code, mode=mode, maxsteps=SETTINGS["steps"], timeout_ms=SETTINGS["timeout"])
    show_result(res, code, before_regs, before_mem)
    if res.status not in ("timeout", "error", "killed", "exit"):
        show_vec_changes(bx, by)
        if machine.st != bst:
            cmd_fpu([])


def cmd_asm(args, raw=None, mode=None):
    """asm <instr; instr; ...>  – assemble (NASM/Intel syntax) and execute on the CPU, step by step."""
    src = raw if raw is not None else " ".join(args)
    if not src.strip():
        console.print("usage: asm mov rax, 5; add rax, rax      (or `edit` for a multi-line editor)")
        return
    try:
        code, full = rn.assemble(src)
    except rn.AsmError as e:
        console.print(f"[red]assembler error:[/]\n{esc(str(e))}")
        return
    console.print(Text(f"assembled {len(code)} bytes: ", style="dim") + Text(code[:48].hex(" ") +
                                                                             (" …" if len(code) > 48 else ""),
                                                                             style="cyan"))
    execute(code, full, mode)


def cmd_run(args, raw=None):
    """run <instr; ...>  – like asm but full speed (no single-stepping)."""
    cmd_asm(args, raw, mode="run")


def cmd_hex(args, raw=None, mode=None):
    """hex <bytes>  – execute raw machine code opcodes, e.g.  hex 48 c7 c0 2a 00 00 00"""
    try:
        code = rn.parse_hex(raw if raw is not None else " ".join(args))
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        return
    show_disasm(code)
    execute(code, None, mode)


def show_disasm(code, base=rn.CODE_BASE):
    t = Table(box=box.SIMPLE_HEAD, title="Disassembly", show_edge=False)
    t.add_column("address", style="cyan")
    t.add_column("bytes", style="dim")
    t.add_column("instruction", style="bold")
    t.add_column("groups", style="dim")
    for addr, by, mn, op, ins in rn.disassemble(code, base):
        groups = ""
        if ins is not None:
            try:
                groups = ",".join(ins.group_name(g) for g in ins.groups)
            except Exception:
                pass
        t.add_row(f"{addr:#x}", by.hex(" "), esc(f"{mn} {op}") if ins else "[red](bad)[/]", groups)
    console.print(t)


def cmd_dis(args):
    """dis <hex bytes>  – disassemble machine code without running it."""
    try:
        code = rn.parse_hex(" ".join(args))
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        return
    show_disasm(code)


def cmd_enc(args):
    """enc <instr; ...>  – show the opcode bytes for assembly without running it."""
    try:
        code, _ = rn.assemble(" ".join(args))
    except rn.AsmError as e:
        console.print(f"[red]{e}[/]")
        return
    show_disasm(code)
    console.print("hex: " + code.hex(" "))
    console.print("C:   " + "".join(f"\\x{b:02x}" for b in code))


def cmd_explain(args):
    """explain <instr>  – encoding breakdown: prefixes, REX, opcode, ModRM, SIB, displacement, immediate."""
    src = " ".join(args)
    try:
        code, _ = rn.assemble(src)
    except rn.AsmError as e:
        try:
            code = rn.parse_hex(src)
        except ValueError:
            console.print(f"[red]{e}[/]")
            return
    import capstone.x86 as cx
    for addr, by, mn, op, ins in rn.disassemble(code):
        if ins is None:
            continue
        t = Table(box=box.ROUNDED, title=esc(f"{mn} {op}   ({ins.size} bytes: {by.hex(' ')})"))
        t.add_column("part", style="bold cyan")
        t.add_column("bytes")
        t.add_column("meaning")
        pos = 0
        pre = [p for p in ins.prefix if p]
        if pre:
            t.add_row("prefix", " ".join(f"{p:02x}" for p in pre),
                      ", ".join({0xF0: "LOCK", 0xF2: "REPNE/F2", 0xF3: "REP/F3", 0x66: "operand-size",
                                 0x67: "address-size", 0x2E: "CS", 0x3E: "DS", 0x26: "ES", 0x64: "FS",
                                 0x65: "GS", 0x36: "SS"}.get(p, "?") for p in pre))
            pos += len(pre)
        if by[pos] in (0xC4, 0xC5):
            if by[pos] == 0xC4:
                b1, b2 = by[pos + 1], by[pos + 2]
                mmap = {1: "0F", 2: "0F 38", 3: "0F 3A"}.get(b1 & 0x1F, "?")
                t.add_row("VEX (3-byte)", by[pos:pos + 3].hex(" "),
                          f"R̄={b1 >> 7 & 1} X̄={b1 >> 6 & 1} B̄={b1 >> 5 & 1} map={mmap}  W={b2 >> 7}  "
                          f"vvvv(src reg)={(~b2 >> 3) & 15}  L={'256' if b2 >> 2 & 1 else '128'}-bit  "
                          f"pp={['none', '66', 'F3', 'F2'][b2 & 3]}")
                pos += 3
            else:
                b1 = by[pos + 1]
                t.add_row("VEX (2-byte)", by[pos:pos + 2].hex(" "),
                          f"R̄={b1 >> 7}  vvvv(src reg)={(~b1 >> 3) & 15}  L={'256' if b1 >> 2 & 1 else '128'}-bit  "
                          f"pp={['none', '66', 'F3', 'F2'][b1 & 3]}  (map 0F)")
                pos += 2
            opc = [by[pos]]
        elif by[pos] == 0x62:
            t.add_row("EVEX", by[pos:pos + 4].hex(" "), "AVX-512 EVEX prefix")
            pos += 4
            opc = [by[pos]]
        else:
            if ins.rex:
                r = ins.rex
                t.add_row("REX", f"{r:02x}", f"W={r >> 3 & 1} (64-bit operand)  R={r >> 2 & 1} X={r >> 1 & 1} "
                          f"B={r & 1}  (extend reg/index/base to r8-r15)")
                pos += 1
            opc = [o for o in ins.opcode if o] or [by[pos]]
        oplen = len(opc)
        t.add_row("opcode", by[pos:pos + oplen].hex(" "), esc(mn))
        pos += oplen
        if ins.modrm_offset:
            m = ins.modrm
            mod, reg, rm = m >> 6, (m >> 3) & 7, m & 7
            mods = ["[mem]", "[mem+disp8]", "[mem+disp32]", "register"]
            t.add_row("ModRM", f"{m:02x}", esc(f"mod={mod:02b} ({mods[mod]})  reg={reg:03b}  rm={rm:03b}"))
            pos = ins.modrm_offset + 1
            if mod != 3 and rm == 4:
                s = ins.sib
                t.add_row("SIB", f"{s:02x}", f"scale={1 << (s >> 6)} index={(s >> 3) & 7:03b} base={s & 7:03b}")
                pos += 1
        if ins.disp_offset:
            dl = ins.disp_size
            t.add_row("displacement", by[ins.disp_offset:ins.disp_offset + dl].hex(" "), f"{ins.disp:#x}")
        if ins.imm_offset:
            il = ins.imm_size
            imm = int.from_bytes(by[ins.imm_offset:ins.imm_offset + il], "little")
            t.add_row("immediate", by[ins.imm_offset:ins.imm_offset + il].hex(" "),
                      f"{imm:#x} ({imm}) – little-endian")
        try:
            regs_r, regs_w = ins.regs_access()
            t.add_row("reads", "", ", ".join(ins.reg_name(r) for r in regs_r))
            t.add_row("writes", "", ", ".join(ins.reg_name(r) for r in regs_w))
        except Exception:
            pass
        console.print(t)


def cmd_bench(args, raw=None):
    """bench [-n N] [-u U] <instr; ...>  – time code on the real CPU (TSC ticks, unrolled U times)."""
    toks = (raw if raw is not None else " ".join(args)).split(" ")
    n, unroll = 2000, 100
    while len(toks) >= 2 and toks[0] in ("-n", "-u"):
        flag = toks.pop(0)
        val = int(toks.pop(0))
        if flag == "-n":
            n = val
        else:
            unroll = max(1, val)
    src = " ".join(toks)
    if not src.strip():
        console.print("usage: bench imul rax, rbx      bench -u 1 cpuid      bench -n 100 rdrand rax")
        return
    body = rn.split_oneliner(src)
    # load the machine's registers first so things like div don't fault on garbage
    pro = "\n".join(f"mov {r}, {machine.regs[r]:#x}" for r in rn.GPR if r not in ("rsp",))
    full = f"{pro}\n%rep {unroll}\n{body}\n%endrep\n"
    try:
        code, _ = rn.assemble(full)
        pcode, _ = rn.assemble(pro)
    except rn.AsmError as e:
        console.print(f"[red]{esc(chr(10).join(dict.fromkeys(str(e).split(chr(10)))))}[/]")
        return
    res = machine.run(code, mode="bench", iters=n, timeout_ms=max(SETTINGS["timeout"], 20000))
    base = machine.run(pcode, mode="bench", iters=n)
    if res.status != "ok":
        console.print(f"[red]benchmark failed: {res.status} {res.fault_text if res.status == 'fault' else ''}[/]")
        return
    mn, avg, tsc_hz, ovh = res.bench
    bmin = base.bench[0] if base.status == "ok" else ovh
    per = max(0, mn - bmin) / unroll
    t = Table(box=box.ROUNDED, title=esc(f"bench: {body.strip().replace(chr(10), '; ')}"))
    t.add_column(style="cyan")
    t.add_column()
    t.add_row("iterations × unroll", f"{n} × {unroll}")
    t.add_row("best run", f"{mn} TSC ticks  (call+prologue overhead {bmin})")
    t.add_row("average run", f"{avg} ticks")
    t.add_row("[bold]per copy of your code[/]", f"[bold]{per:.2f} TSC ticks ≈ {per / tsc_hz * 1e9 if tsc_hz else 0:.2f} ns[/]")
    t.add_row("TSC rate (calibrated)", f"{tsc_hz / 1e9:.3f} GHz   [dim](constant reference clock; cores may boost higher)[/]")
    if per:
        t.add_row("throughput", f"{tsc_hz / per / 1e9:.2f} G executions/s")
    console.print(t)
    console.print("[dim]Independent copies measure throughput; make each copy depend on the previous "
                  "(e.g. `imul rax, rax`) to measure latency.[/]")


def cmd_edit(args):
    """edit [file]  – write a multi-line program in $EDITOR, then assemble and run it."""
    path = args[0] if args else SCRATCH
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(last["src"] or "; write NASM x86-64 assembly here.  DATA, STACK_TOP, CODE are predefined.\n"
                                   "; save & quit to run it.\n\nmov rax, 1\n")
    editor = os.environ.get("EDITOR") or ("nano" if subprocess.run(["which", "nano"], capture_output=True).returncode == 0 else "vi")
    subprocess.call([editor, path])
    cmd_load([path])


def cmd_load(args):
    """load <file.asm|file.bin>  – run an assembly source or raw binary file."""
    if not args:
        console.print("usage: load prog.asm")
        return
    path = os.path.expanduser(args[0])
    if path.endswith(".bin"):
        with open(path, "rb") as f:
            code = f.read()
        show_disasm(code)
        execute(code)
    else:
        with open(path) as f:
            src = f.read()
        console.print(Panel(Text(src.strip()), title=esc(path), border_style="dim"))
        cmd_asm([], raw=src)


def cmd_save(args):
    """save <file.asm|file.bin>  – save the last program."""
    if not args or last["code"] is None:
        console.print("usage: save prog.asm   (after running something)")
        return
    path = os.path.expanduser(args[0])
    if path.endswith(".bin"):
        with open(path, "wb") as f:
            f.write(last["code"])
    else:
        with open(path, "w") as f:
            f.write(last["src"] or "; raw bytes\ndb " + ", ".join(f"0x{b:02x}" for b in last["code"]) + "\n")
    console.print(f"saved {path}")


def cmd_again(args):
    """again – re-run the last program with the current state."""
    if last["code"] is None:
        console.print("nothing ran yet")
        return
    execute(last["code"], last["src"])


def cmd_examples(args):
    """ex [name]  – list example programs, or run one (`ex name show` to only print it)."""
    if not args:
        t = Table(box=box.SIMPLE_HEAD, title="Example programs   (run with: ex <name>)")
        t.add_column("name", style="bold cyan")
        t.add_column("description")
        for k, (d, _) in EXAMPLES.items():
            t.add_row(k, d)
        console.print(t)
        return
    name = args[0]
    if name not in EXAMPLES:
        console.print(f"[red]no example {name}[/]")
        return
    desc, src = EXAMPLES[name]
    console.print(Panel(Text(src.strip()), title=esc(f"{name}: {desc}"), border_style="dim"))
    if len(args) > 1 and args[1] == "show":
        return
    if len(args) > 1 and args[1] == "edit":
        with open(SCRATCH, "w") as f:
            f.write(src.lstrip())
        cmd_edit([])
        return
    cmd_asm([], raw=src)


def cmd_layout(args):
    """layout – the sandbox memory map your code runs in."""
    t = Table(box=box.ROUNDED, title="Sandbox address space")
    t.add_column("region")
    t.add_column("range")
    t.add_column("perm")
    t.add_column("notes")
    t.add_row("CODE", f"{rn.CODE_BASE:#x} – {rn.CODE_BASE + rn.CODE_SIZE:#x}", "rwx",
              "your program; ends at an int3; unused bytes are int3 (0xCC)")
    t.add_row("DATA", f"{rn.MEM_BASE:#x} – {rn.STACK_TOP:#x}", "rwx", "64 KiB scratch memory, persists between runs")
    t.add_row("stack", f"grows down from {rn.STACK_TOP:#x}", "", "RSP starts at STACK_TOP (inside DATA)")
    console.print(t)
    console.print(
        "Your code runs [bold]natively on the real CPU[/] in a child process under ptrace, in ring 3 (user mode).\n"
        "In trace mode every instruction is single-stepped with the trap flag so each step can be shown.\n"
        "Registers, flags, SSE/AVX, x87 and DATA memory carry over between runs, like a persistent CPU.\n"
        "Faults (#GP, #PF, #UD, #DE…) only kill the sandbox, never chip.py.  Syscalls really execute.")


# =========================================================================== #
#  Command table / REPL
# =========================================================================== #
COMMANDS = {
    # info
    "info": cmd_info, "features": cmd_features, "cpuflags": cmd_cpuflags, "cpuid": cmd_cpuid,
    "map": cmd_map, "caches": cmd_caches, "topology": cmd_topology, "freq": cmd_freq,
    "temps": cmd_temps, "power": cmd_power, "idle": cmd_idle, "vulns": cmd_vulns,
    "interrupts": cmd_interrupts, "msr": cmd_msr, "pstates": cmd_pstates, "cpuinfo": cmd_cpuinfo,
    "monitor": cmd_monitor,
    # execution
    "asm": cmd_asm, "run": cmd_run, "hex": cmd_hex, "dis": cmd_dis, "enc": cmd_enc, "explain": cmd_explain,
    "bench": cmd_bench, "edit": cmd_edit, "load": cmd_load, "save": cmd_save, "again": cmd_again,
    "ex": cmd_examples, "examples": cmd_examples, "layout": cmd_layout,
    # state
    "regs": cmd_regs, "flags": cmd_flags, "xmm": cmd_xmm, "ymm": cmd_ymm,
    "fpu": cmd_fpu, "mem": cmd_mem, "poke": cmd_poke, "stack": cmd_stack, "set": cmd_set,
    "reset": cmd_reset, "calc": cmd_calc,
}
RAW = {"asm", "run", "hex", "bench", "enc", "explain", "dis"}  # take the rest of the line verbatim

HELP_GROUPS = [
    ("Inspect the chip", ["info", "map", "monitor", "features", "cpuflags", "cpuid", "caches", "topology",
                          "freq", "temps", "power", "idle", "vulns", "interrupts", "cpuinfo", "msr", "pstates"]),
    ("Run code on the chip", ["asm", "run", "hex", "bench", "edit", "load", "save", "again", "ex", "layout"]),
    ("Opcodes & encoding", ["enc", "dis", "explain"]),
    ("Registers & memory", ["regs", "flags", "xmm", "ymm", "fpu", "mem", "poke", "stack", "set", "reset", "calc"]),
]


def cmd_help(args):
    if args and args[0] in COMMANDS:
        f = COMMANDS[args[0]]
        console.print(esc((f.__doc__ or args[0]).strip()))
        return
    for title, cmds in HELP_GROUPS:
        t = Table(box=box.SIMPLE, show_header=False, title=f"[bold]{title}[/]", title_justify="left")
        t.add_column(style="bold cyan", no_wrap=True)
        t.add_column()
        for c in cmds:
            doc = (COMMANDS[c].__doc__ or "").strip().split("\n")[0]
            doc = doc.split("–", 1)[-1].strip() if "–" in doc else doc
            usage = (COMMANDS[c].__doc__ or c).strip().split("–")[0].strip().split("\n")[0]
            t.add_row(esc(usage if usage.startswith(c) else c), esc(doc))
        console.print(t)
    console.print("[dim]help <command> for details · quit to exit · Tab completes · ↑ history[/]")


COMMANDS["help"] = cmd_help
COMMANDS["?"] = cmd_help


def dispatch(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return True
    if line in ("quit", "exit", "q"):
        return False
    if line == "clear":
        console.clear()
        return True
    cmd, _, rest = line.partition(" ")
    if cmd not in COMMANDS:
        # bare instruction? try to assemble it directly
        try:
            rn.assemble(line)
            cmd_asm([], raw=line)
        except rn.AsmError:
            console.print(f"[red]unknown command '{cmd}'[/] – type [bold]help[/]")
        return True
    try:
        if cmd in RAW:
            COMMANDS[cmd]([], raw=rest) if cmd in ("asm", "run", "hex", "bench") else COMMANDS[cmd](rest.split())
        else:
            COMMANDS[cmd](shlex.split(rest))
    except KeyboardInterrupt:
        console.print("[yellow]interrupted[/]")
    except Exception as e:  # keep the shell alive
        console.print(f"[red]error: {type(e).__name__}: {esc(str(e))}[/]")
    return True


def completer(text, state):
    buf = readline.get_line_buffer()
    if " " not in buf.lstrip():
        opts = [c for c in COMMANDS if c.startswith(text)]
    else:
        cmd = buf.split()[0]
        pool = []
        if cmd in ("ex", "examples"):
            pool = list(EXAMPLES)
        elif cmd in ("set", "calc", "mem"):
            pool = list(rn.ALIASES) + [f.lower() for _, f, _ in rn.FLAG_BITS] + list(SETTINGS) + ["DATA"]
        elif cmd in ("xmm", "ymm"):
            pool = ["hex", "f32", "f64", "i8", "u8", "i16", "i32", "i64", "u64"]
        elif cmd == "msr":
            pool = ["list"] + [n.split(" / ")[0] for n, _ in ci.KNOWN_MSRS.values()]
        opts = [p for p in pool if p.startswith(text)]
    return opts[state] if state < len(opts) else None


def banner():
    topo = ci.topology()
    cores = {(t["package"], t["core"]) for t in topo.values()}
    console.print(Panel(
        f"[bold cyan]{ci.brand()}[/]\n{ci.microarch()} · {len(cores)} cores / {len(topo)} threads\n\n"
        "Type [bold]help[/] for commands.  Try: [bold]info[/] · [bold]map[/] · [bold]monitor[/] · "
        "[bold]ex[/] · [bold]asm mov rax, 42; imul rax, rax[/] · [bold]hex 0f a2[/] (cpuid)",
        title="[bold]chip[/] – your processor, up close", border_style="cyan"))


def main():
    global machine
    machine = rn.Machine()
    if len(sys.argv) > 1:
        argv = sys.argv[1:]
        dispatch(" ".join(argv) if len(argv) == 1 or argv[0] in RAW else shlex.join(argv))
        return
    try:
        readline.read_history_file(HISTORY)
    except OSError:
        pass
    readline.set_completer(completer)
    readline.set_completer_delims(" \t;,")
    readline.parse_and_bind("tab: complete")
    banner()
    while True:
        try:
            line = input("\001\033[1;36m\002chip\001\033[0m\002> ")
        except EOFError:
            break
        except KeyboardInterrupt:
            print()
            continue
        if not dispatch(line):
            break
    try:
        readline.write_history_file(HISTORY)
    except OSError:
        pass


if __name__ == "__main__":
    main()
