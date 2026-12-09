/* Freestanding exit syscall stub (x86-64 Linux).
 * The SysV ABI already places the first integer argument in %rdi, so the C
 * test mains simply call exit_code(marker_value) and this performs exit(2).
 */
    .text
    .global exit_code
    .type exit_code, @function
exit_code:
    mov $60, %rax        /* SYS_exit */
    syscall
    .size exit_code, .-exit_code

    .section .note.GNU-stack, "", @progbits
