# chip – your processor, up close

An interactive Linux tool to **inspect, visualise, and program your x86-64 CPU**.
Type opcodes or assembly and they run *natively on the real silicon*, one
instruction at a time, while you watch every register, flag, vector lane and
byte of memory change.

```
./chip.py            # interactive shell (Tab completion, ↑ history)
./chip.py info       # or run any single command directly
```

Requirements (already on this machine): `python3`, `gcc`, `nasm`, Python `rich` and `capstone`.
The `cpurun` helper is compiled automatically from `cpurun.c` when needed.

## What you can do

### Inspect the chip
| command | what it shows |
|---|---|
| `info` | brand, microarchitecture, family/model/stepping, microcode, cores/threads, clocks, caches, address bits, XSAVE state, temps, ISA extensions, vulnerabilities |
| `map` | a drawing of the die: package → core complexes (CCX) → cores → SMT threads, caches, per-core load & clock |
| `monitor` | **live dashboard**: per-thread load bars, clocks, temperatures, power, history (Ctrl-C quits) |
| `features [filter]` | every important CPUID feature bit, explained, with its CPUID location |
| `cpuid [leaf [sub [cpu]]]` / `cpuid dump` | execute CPUID yourself; bits shown in binary and decoded |
| `caches`, `topology`, `freq`, `temps`, `power`, `idle`, `vulns`, `interrupts`, `cpuinfo`, `cpuflags` | caches, APIC ids, P-states/governors, sensors, C-states, Spectre & co, IRQ spread |
| `msr list` / `msr <addr\|name> [cpu\|all]` / `pstates` | model-specific registers (needs `sudo modprobe msr` and `sudo ./chip.py`) |

### Run code on the chip
| command | |
|---|---|
| `asm mov rax, 5; imul rax, rax` | assemble (NASM/Intel syntax, `;` separates instructions) and single-step it |
| `mov rax, 5` | any line that isn't a command is assembled and run directly |
| `hex 48 c7 c0 2a 00 00 00` | run **raw opcodes** (also accepts `\x48\xc7…`, `0x48,0xc7`) |
| `run …` / `set trace off` | full-speed execution (no stepping), protected by a timeout |
| `bench [-n N] [-u U] imul rax, rax` | time instructions on the real CPU (TSC-calibrated, unrolled) |
| `edit` / `load f.asm` / `save f.asm` / `again` | multi-line programs in `$EDITOR`, files, re-run |
| `ex` / `ex <name>` | 27 built-in demos: cpuid, rdtsc, rdrand, syscalls, SSE, AVX2, FMA, AES-NI, SHA, CRC32, x87, atomics, self-modifying code, CPU exceptions… |
| `enc <asm>` / `dis <hex>` / `explain <asm or hex>` | encode/decode opcodes; byte-by-byte breakdown of prefixes, REX/VEX, opcode, ModRM, SIB, disp, imm |

### Registers & memory (state persists between runs, like a real CPU)
`regs`, `flags`, `xmm [f32|f64|i32|…]`, `ymm …`, `fpu`, `mem [addr] [len]`, `poke`, `stack`,
`set rax 0x10` / `set al 5` / `set zf 1` / `set ymm0 f32 8 7 6 5 4 3 2 1`, `reset`, `calc <expr>`.

## How it works
`cpurun` forks a child, maps your code at `CODE=0x10000000` and a 64 KiB scratch area at
`DATA=0x20000000` (the stack starts at `STACK_TOP=0x20010000`), loads your registers, and then
either single-steps it with `ptrace` (trap flag) or lets it run free. After each step it records
the CPU state, including x87/SSE/AVX through `PTRACE_GETREGSET`. Code runs in **ring 3** (user mode),
so privileged instructions (`hlt`, `rdmsr`, `in/out`, `mov cr0`…) raise a real **#GP**. chip.py
decodes faults (#GP, #PF, #UD, #DE…) and reports them. A crash only kills the sandbox child.
Syscalls really execute, and their output is captured.

Kernel-only information (MSRs, P-state table) comes from `/dev/cpu/*/msr` when you run as root.
