#include <stdio.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/msg.h>
#include <unistd.h>
struct ev { long type; char name[32]; int binary; int len; char body[128]; };
int main(void) {
    static const char js[] = "{\"rttys_ip\":\"127.0.0.1\",\"rttys_port\":\"9\",\"token_value\":\"x\"}";
    struct ev m; int i, q = -1;
    memset(&m, 0, sizeof m);
    m.type = 2; strcpy(m.name, "rtty_config");
    m.len = sizeof js; memcpy(m.body, js, sizeof js);
    for (i = 0; i < 50 && q < 0; i++) {
        key_t k = ftok("/tmp/msgq.iotech", 10);
        if (k != (key_t)-1) q = msgget(k, 0);
        if (q < 0) usleep(100000);
    }
    if (q < 0) { perror("msgget"); return 1; }
    if (msgsnd(q, &m, 0x28 + m.len, IPC_NOWAIT) < 0) { perror("msgsnd"); return 1; }
    return 0;
}
