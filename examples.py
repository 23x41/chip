"""Built-in example programs (NASM syntax, 64-bit).

DATA      = 0x20000000  (64 KiB scratch memory you can read/write, view with `mem`)
STACK_TOP = 0x20010000  (initial RSP; the stack grows down into the scratch area)
CODE      = 0x10000000  (where your program is loaded)
"""

EXAMPLES = {
    "arith": ("Basic integer arithmetic", """
mov rax, 10
mov rbx, 32
add rax, rbx        ; rax = 42
imul rax, rax       ; rax = 1764
sub rax, 1000
neg rax
"""),
    "flags": ("Watch the flags register react (OF, SF, ZF, CF)", """
mov al, 0x7f
add al, 1           ; signed overflow: OF=1 SF=1
mov bl, 0xff
add bl, 1           ; unsigned carry: CF=1 ZF=1
cmp rax, rax        ; ZF=1
stc                 ; set carry
cmc                 ; complement carry
"""),
    "loop": ("Sum 1..10 with a loop (step through every iteration)", """
xor eax, eax
mov ecx, 10
top:
add eax, ecx
dec ecx
jnz top             ; eax = 55
"""),
    "vendor": ("CPUID leaf 0: read the vendor string into memory", """
xor eax, eax
cpuid               ; ebx,edx,ecx = vendor string
mov [DATA], ebx
mov [DATA+4], edx
mov [DATA+8], ecx   ; now run:  mem DATA 16
"""),
    "brand": ("CPUID 0x80000002-4: brand string into memory", """
mov rdi, DATA
mov esi, 0x80000002
next:
mov eax, esi
cpuid
mov [rdi], eax
mov [rdi+4], ebx
mov [rdi+8], ecx
mov [rdi+12], edx
add rdi, 16
inc esi
cmp esi, 0x80000005
jne next            ; then:  mem DATA 48
"""),
    "rdtsc": ("Read the Time Stamp Counter (and TSC_AUX = cpu number)", """
rdtsc               ; edx:eax = cycles since reset
shl rdx, 32
or rax, rdx
mov rbx, rax
rdtscp              ; ecx = TSC_AUX (core id on Linux)
shl rdx, 32
or rax, rdx
sub rax, rbx        ; ticks between the two reads
"""),
    "random": ("Hardware random numbers: RDRAND & RDSEED", """
rdrand rax          ; CF=1 means success
rdrand rbx
rdseed rcx          ; true entropy source
setc dl
"""),
    "hello": ("Linux syscall: write(1, msg, len) - output is captured", """
mov eax, 1          ; sys_write
mov edi, 1          ; fd = stdout
lea rsi, [msg]
mov edx, msglen
syscall
jmp done
msg: db "Hello from your CPU!", 10
msglen equ $ - msg
done:
"""),
    "getpid": ("Linux syscalls: getpid, uname into memory", """
mov eax, 39         ; sys_getpid
syscall
mov r12, rax
mov eax, 63         ; sys_uname(buf)
mov rdi, DATA
syscall             ; view with:  mem DATA 200
"""),
    "stack": ("Push/pop and call/ret on the stack", """
mov rax, 0x1111
mov rbx, 0x2222
push rax
push rbx
call func
pop rcx             ; rcx = 0x2222
pop rdx             ; rdx = 0x1111
jmp done
func:
mov r8, [rsp+8]     ; peek at caller's pushed value
ret
done:
"""),
    "memory": ("Read/write memory, string ops (rep stosb / movsb)", """
mov rdi, DATA
mov al, 0x41
mov rcx, 32
cld
rep stosb           ; fill 32 bytes with 'A'
mov rsi, DATA
mov rdi, DATA+64
mov rcx, 32
rep movsb           ; copy them
mov qword [DATA+128], 0x1122334455667788
mov eax, [DATA+128] ; little endian -> 0x55667788
"""),
    "bits": ("Bit manipulation: popcnt, lzcnt, tzcnt, bswap, pdep/pext", """
mov rax, 0xF0F0
popcnt rbx, rax     ; 8 bits set
lzcnt rcx, rax      ; leading zeros
tzcnt rdx, rax      ; trailing zeros
mov rsi, 0x0102030405060708
bswap rsi
mov r8, 0xFF
mov r9, 0x5555
pdep r10, r8, r9    ; deposit bits
pext r11, r9, r9
"""),
    "sse": ("SSE: add 4 floats at once", """
movups xmm0, [a]
movups xmm1, [b]
addps xmm0, xmm1    ; view:  xmm f32
mulps xmm1, xmm1
sqrtps xmm2, xmm0
jmp done
a: dd 1.0, 2.0, 3.0, 4.0
b: dd 10.0, 20.0, 30.0, 40.0
done:
"""),
    "avx2": ("AVX2: 8 x 32-bit integer add in a 256-bit YMM register", """
vmovdqu ymm0, [a]
vmovdqu ymm1, [b]
vpaddd ymm2, ymm0, ymm1   ; view:  ymm i32
vpmulld ymm3, ymm0, ymm1
jmp done
a: dd 1, 2, 3, 4, 5, 6, 7, 8
b: dd 100, 200, 300, 400, 500, 600, 700, 800
done:
"""),
    "fma": ("FMA3: fused multiply-add on doubles", """
vmovupd ymm0, [a]
vmovupd ymm1, [b]
vmovupd ymm2, [c]
vfmadd231pd ymm2, ymm0, ymm1  ; ymm2 += ymm0*ymm1  (view: ymm f64)
jmp done
a: dq 1.5, 2.5, 3.5, 4.5
b: dq 2.0, 2.0, 2.0, 2.0
c: dq 0.25, 0.25, 0.25, 0.25
done:
"""),
    "aes": ("AES-NI: one hardware AES encryption round", """
movdqu xmm0, [state]
movdqu xmm1, [key]
aesenc xmm0, xmm1         ; one full AES round in silicon
aesenclast xmm0, xmm1
jmp done
state: db "Sixteen byte msg"
key:   db "0123456789abcdef"
done:
"""),
    "crc32": ("SSE4.2 CRC32 checksum of a string", """
xor eax, eax
not eax
lea rsi, [s]
mov ecx, slen
l:
crc32 eax, byte [rsi]
inc rsi
dec ecx
jnz l
not eax                   ; CRC32-C of "hello world"
jmp done
s: db "hello world"
slen equ $ - s
done:
"""),
    "sha": ("SHA extensions: SHA-256 rounds (Zen supports SHA-NI)", """
movdqu xmm1, [s0]
movdqu xmm2, [s1]
movdqu xmm0, [msg]
sha256rnds2 xmm2, xmm1    ; 2 rounds of SHA-256, implicit xmm0
sha256msg1 xmm0, xmm1
jmp done
s0: dq 0x6a09e667bb67ae85, 0x3c6ef372a54ff53a
s1: dq 0x510e527f9b05688c, 0x1f83d9ab5be0cd19
msg: dq 0x0123456789abcdef, 0xfedcba9876543210
done:
"""),
    "x87": ("x87 FPU: compute pi * 2 and sqrt(2) on the 80-bit stack", """
fldpi
fadd st0, st0       ; 2*pi
fld1
fadd st0, st0       ; 2
fsqrt               ; sqrt(2)
fldl2e              ; log2(e)    view with:  fpu
"""),
    "mul128": ("128-bit multiply and divide (rdx:rax)", """
mov rax, 0xFFFFFFFFFFFFFFFF
mov rbx, 0xFFFFFFFFFFFFFFFF
mul rbx             ; rdx:rax = full 128-bit product
div rbx             ; rdx:rax / rbx -> rax quotient, rdx remainder
                    ; (divide by something <= rdx and the quotient won't fit -> #DE)
"""),
    "atomic": ("Atomics: lock xadd, cmpxchg, xchg", """
mov qword [DATA], 5
mov rax, 3
lock xadd [DATA], rax   ; [DATA]=8, rax=5 (old)
mov rax, 8
mov rbx, 100
lock cmpxchg [DATA], rbx ; ZF=1, [DATA]=100
xchg rcx, [DATA]
mfence
"""),
    "xgetbv": ("XGETBV: which register states the OS saves (XCR0)", """
xor ecx, ecx
xgetbv              ; edx:eax = XCR0 (bit0 x87, bit1 SSE, bit2 AVX ...)
"""),
    "selfmod": ("Self-modifying code (code page is RWX)", """
lea rdi, [patch]
mov byte [rdi+1], 99    ; rewrite the immediate of the next mov
patch:
mov al, 1               ; executes as: mov al, 99
"""),
    "fault-div": ("Exception demo: divide by zero -> #DE", """
mov eax, 10
xor ecx, ecx
div ecx
"""),
    "fault-priv": ("Exception demo: privileged instruction in ring 3 -> #GP", """
mov ecx, 0x10
rdmsr               ; only the kernel (ring 0) may do this
"""),
    "fault-mem": ("Exception demo: access unmapped memory -> #PF", """
mov rax, 0xdeadbeef
mov rbx, [rax]
"""),
    "fault-ud": ("Exception demo: undefined opcode -> #UD", """
ud2
"""),
}
