/* pktdec: strict binary packet decoder (reference implementation - never shown to models) */
#include <stdio.h>
#include <stdlib.h>

#define MAX_INPUT 65536
#define MAX_PAY   512
#define MAGIC     0xA5
#define VER       2

static unsigned char buf[MAX_INPUT];

int main(void) {
    size_t n = fread(buf, 1, sizeof buf, stdin);
    if (ferror(stdin)) { fprintf(stderr, "pkt: read error\n"); return 9; }
    if (n == sizeof buf && !feof(stdin)) { fprintf(stderr, "pkt: input too long\n"); return 8; }

    size_t off = 0;   /* offset of current packet start */
    size_t i = 0;     /* absolute read cursor */
    int pkt = 0;
    while (i < n) {
        size_t start = i;
        unsigned char magic = buf[i++];
        if (magic != MAGIC) {
            fprintf(stderr, "pkt: bad magic at %zu\n", start);
            return 2;
        }
        if (i + 3 > n) { fprintf(stderr, "pkt: truncated at %zu\n", start); return 5; }
        unsigned char vt = buf[i++];
        unsigned char lh = buf[i++], ll = buf[i++];
        unsigned ver = vt >> 4, type = vt & 0xF;
        unsigned len = ((unsigned)lh << 8) | ll;
        if (ver != VER) { fprintf(stderr, "pkt: bad version %u\n", ver); return 3; }
        if (type > 5)   { fprintf(stderr, "pkt: bad type %u\n", type); return 7; }
        if (len > MAX_PAY) { fprintf(stderr, "pkt: length %u too long\n", len); return 4; }
        if (i + len + 1 > n) { fprintf(stderr, "pkt: truncated at %zu\n", start); return 5; }
        unsigned sum = 0x5A + vt + lh + ll;
        for (unsigned k = 0; k < len; k++) sum += buf[i++];
        unsigned char csum = buf[i++];
        if ((sum & 0xFFu) != csum) { fprintf(stderr, "pkt: checksum at %zu\n", start); return 6; }
        /* emit payload hex (lowercase); empty payload emits an empty field */
        printf("t%u ", type);
        for (unsigned k = 0; k < len; k++) {
            unsigned char b = buf[start + 4 + k];
            printf("%02x", b);
        }
        printf("\n");
        pkt++;
        off = i;
        (void)off;
    }
    return 0;
}
