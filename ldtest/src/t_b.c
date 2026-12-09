/* Member B (objects/dirB/foo.o) unique symbol -> must extract the SECOND
   same-named foo.o member.  Expected process exit code: 2. */
extern int b_only(void);
extern void exit_code(int code);

void _start(void) {
    exit_code(b_only());
    for (;;) {
    }
}
