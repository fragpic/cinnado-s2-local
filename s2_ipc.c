#include <stdio.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/msg.h>
#include <unistd.h>
struct ev { long type; char name[32]; int binary; int len; char body[256]; };
int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: s2_ipc <event> <json>\n"); return 2; }
    struct ev m; memset(&m, 0, sizeof m);
    m.type = 2; strncpy(m.name, argv[1], sizeof(m.name)-1);
    m.len = strlen(argv[2]) + 1;
    if (m.len > (int)sizeof(m.body)) m.len = sizeof(m.body);
    memcpy(m.body, argv[2], m.len);
    key_t k = ftok("/tmp/msgq.iotech", 10);
    int q = msgget(k, 0);
    if (q < 0) { perror("msgget"); return 1; }
    if (msgsnd(q, &m, 0x28 + m.len, IPC_NOWAIT) < 0) { perror("msgsnd"); return 1; }
    return 0;
}
