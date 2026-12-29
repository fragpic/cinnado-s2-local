#define _GNU_SOURCE
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

typedef uint32_t U;

static void die(const char *s) { perror(s); exit(1); }

static U *map(const char *p, size_t n, int lock) {
    int f = open(p, O_RDWR);
    struct stat st;
    if (f < 0 || fstat(f, &st) < 0) die(p);
    if (st.st_size < (off_t)n) exit(1);
    if (lock && flock(f, LOCK_EX | LOCK_NB) < 0) die("busy");
    void *m = mmap(NULL, n, PROT_READ | PROT_WRITE, MAP_SHARED, f, 0);
    if (m == MAP_FAILED) die(p);
    return m;
}

static int enc(U off, U v) {
    U *m = map("/dev/shm/imp_deubg_shm", 0x5000, 1);
    U *s = map("/dev/shm/sem.imp_deubg_sem_tos", 16, 0);
    U *r = map("/dev/shm/sem.imp_deubg_sem_toc", 16, 0);
    if (s[1] || r[1] || __atomic_load_n(s, __ATOMIC_ACQUIRE) || __atomic_load_n(r, __ATOMIC_ACQUIRE)) {
        fputs("busy or stale semaphore\n", stderr);
        return 1;
    }
    U req[] = { 2, off != 0, 0, off ? 16 : 0, 0, off, 4, v };
    memcpy(m, req, sizeof req);
    __atomic_fetch_add(s, 1, __ATOMIC_RELEASE);
    if (syscall(SYS_futex, s, 1, 1, 0, 0, 0) < 0) die("futex wake");
    for (int i = 0; i < 200; i++) {
        U one = 1;
        if (__atomic_compare_exchange_n(r, &one, 0, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            if (m[3] || !(m[2] & 256)) return 1;
            if (!off) {
                if (m[5] > 0x5000 - 24) return 1;
                printf("%.*s\n", (int)m[5], (char *)(m + 6));
            }
            return 0;
        }
        usleep(10000);
    }
    fputs("timeout\n", stderr);
    return 1;
}

int main(int n, char **a) {
    if (n < 2 || n > 3) return 2;
    long v = 0;
    if (n == 3) {
        char *e; v = strtol(a[2], &e, 10);
        if (e == a[2] || *e || v < 0 || v > 8192) return 2;
    }
    if (!strcmp(a[1], "info") && n == 2) return enc(0, 0);
    if (!strcmp(a[1], "kbps") && v >= 128) return enc(0x1c, v);
    if (!strcmp(a[1], "minqp") && v >= 1 && v <= 51) return enc(0x14, v);
    if (!strcmp(a[1], "maxqp") && v >= 1 && v <= 51) return enc(0x10, v);
    return 2;
}
