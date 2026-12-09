/* Competing symbol `who` is defined in BOTH same-named foo.o members.
   Archive order + symbol-map order must make GNU ld pick the FIRST member
   (dirA, who returns 100).  Expected process exit code: 100. */
extern int who(void);
extern void exit_code(int code);

void _start(void) {
    exit_code(who());
    for (;;) {
    }
}
