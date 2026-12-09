/* cksum: multi-checksum reporting utility (reference implementation - never shown to models) */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_INPUT 65536

static unsigned char buf[MAX_INPUT + 4];

static unsigned short fletcher16(const unsigned char *p, size_t n) {
    unsigned int a = 0, b = 0;
    for (size_t i = 0; i < n; i++) { a = (a + p[i]) % 255; b = (b + a) % 255; }
    return (unsigned short)((b << 8) | a);
}

static unsigned short crc16(const unsigned char *p, size_t n) {
    unsigned short crc = 0xFFFF;
    for (size_t i = 0; i < n; i++) {
        crc ^= (unsigned short)(p[i] << 8);
        for (int k = 0; k < 8; k++)
            crc = (crc & 0x8000) ? (unsigned short)((crc << 1) ^ 0x1021) : (unsigned short)(crc << 1);
    }
    return crc;
}

int main(void) {
    size_t n = fread(buf, 1, MAX_INPUT + 1, stdin);
    if (n > MAX_INPUT) { fprintf(stderr, "ck: input too long\n"); return 6; }

    const unsigned char *data = buf;
    size_t dlen = n;
    int m_all = 0, m_sum8 = 0, m_xor8 = 0, m_f16 = 0, m_crc = 0;

    if (n > 0 && buf[0] == '!') {
        size_t nl = 0;
        int found = 0;
        for (size_t i = 0; i < n; i++) if (buf[i] == '\n') { nl = i; found = 1; break; }
        if (!found) { fprintf(stderr, "ck: bad mode line\n"); return 2; }
        size_t mlen = nl - 1;
        const unsigned char *mode = buf + 1;
        data = buf + nl + 1;
        dlen = n - nl - 1;
        if (mlen == 3 && memcmp(mode, "all", 3) == 0) m_all = 1;
        else if (mlen == 4 && memcmp(mode, "sum8", 4) == 0) m_sum8 = 1;
        else if (mlen == 4 && memcmp(mode, "xor8", 4) == 0) m_xor8 = 1;
        else if (mlen == 3 && memcmp(mode, "f16", 3) == 0) m_f16 = 1;
        else if (mlen == 4 && memcmp(mode, "crc16", 4) == 0) m_crc = 1;
        else {
            fprintf(stderr, "ck: unknown mode ");
            fwrite(mode, 1, mlen, stderr);
            fprintf(stderr, "\n");
            return 3;
        }
    } else {
        m_all = 1;
    }

    unsigned int sum = 0;
    unsigned char xr = 0;
    for (size_t i = 0; i < dlen; i++) { sum += data[i]; xr ^= data[i]; }

    if (m_all) printf("len=%zu\n", dlen);
    if (m_all || m_sum8) printf("sum8=%u\n", sum & 0xFFu);
    if (m_all || m_xor8) printf("xor8=%02x\n", xr);
    if (m_all || m_f16)  printf("f16=%04x\n", fletcher16(data, dlen));
    if (m_all || m_crc)  printf("crc16=%04x\n", crc16(data, dlen));
    return 0;
}
