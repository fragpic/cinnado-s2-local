#include <arpa/inet.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#define ATBM_GENERAL_CMD 0x80047934u
struct ka { uint32_t ip; uint16_t port; uint8_t payload[66]; uint32_t len; };
struct frame { uint32_t magic, op, crc, len; uint8_t data[0x204]; };
_Static_assert(sizeof(struct ka) == 0x4c, "ka");
_Static_assert(sizeof(struct frame) == 0x214, "frame");

static uint32_t crc(const uint8_t *p, size_t n) {
    uint32_t c = 0xffffffffu;
    while (n--) { c ^= *p++; for (int i = 0; i < 8; i++) c = (c >> 1) ^ (0xedb88320u & -(c & 1)); }
    return c;
}
int main(int argc, char **argv) {
    struct frame f = { .magic = 0xacaccaca, .op = 4, .len = sizeof(struct ka) };
    struct ka k = {0};
    if (argc != 4 || !inet_aton(argv[1], (struct in_addr *)&k.ip)) return 2;
    size_t n = strlen(argv[3]);
    k.port = (uint16_t)atoi(argv[2]);
    if (!k.port || !n || n > 63) return 2;
    memcpy(k.payload, argv[3], n);
    k.len = n;
    memcpy(f.data, &k, sizeof k);
    f.crc = crc(f.data, sizeof k);
    int fd = open("/dev/atbm_ioctl", O_RDWR);
    if (fd < 0) { perror("open"); return 1; }
    int r = ioctl(fd, ATBM_GENERAL_CMD, &f);
    close(fd);
    if (r < 0 || f.len != 0) { fprintf(stderr, "ioctl=%d mcu=%u\n", r, f.len); return 1; }
    return 0;
}
