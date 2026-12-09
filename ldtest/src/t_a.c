/* Member A (objects/dirA/foo.o) unique symbol -> must extract the FIRST
   same-named foo.o member.  Expected process exit code: 1. */
extern int a_only(void);
extern void exit_code(int code);

void _start(void) {
    exit_code(a_only());
    for (;;) {
    }
}
