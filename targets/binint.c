/* binint: bounded integer parser with mixed bases (reference implementation - never shown to models) */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>

#define MAX_INPUT 65536
#define LO (-32768L)
#define HI 32767L

static unsigned char buf[MAX_INPUT + 4];

static int hexval(int c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

int main(void) {
    size_t n = fread(buf, 1, MAX_INPUT + 1, stdin);
    if (n > MAX_INPUT) { fprintf(stderr, "binint: input too long\n"); return 14; }

    size_t i = 0;
    long idx = 0;
    while (i < n) {
        while (i < n && isspace((unsigned char)buf[i])) i++;
        if (i >= n) break;
        size_t ts = i;
        while (i < n && !isspace((unsigned char)buf[i])) i++;
        size_t len = i - ts;
        const unsigned char *t = buf + ts;

        size_t p = 0;
        int neg = 0;
        if (t[p] == '+' || t[p] == '-') { neg = (t[p] == '-'); p++; }

        int base = 10;
        size_t dstart = p;
        if (len - p >= 2 && t[p] == '0' && (t[p + 1] == 'x' || t[p + 1] == 'X')) { base = 16; dstart = p + 2; }
        else if (len - p >= 2 && t[p] == '0' && (t[p + 1] == 'b' || t[p + 1] == 'B')) { base = 2; dstart = p + 2; }
        else if (len - p >= 2 && t[p] == '0') { base = 8; dstart = p; }

        int syntax = 0, radix = 0, range = 0;
        if (dstart >= len) syntax = 1; /* bare sign, "0x", "0b", "0xg" prefix w/o digits handled below */
        if (!syntax) {
            for (size_t k = dstart; k < len; k++) {
                unsigned char c = t[k];
                if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'))) { syntax = 1; break; }
            }
        }
        unsigned long long mag = 0;
        int big = 0;
        if (!syntax) {
            for (size_t k = dstart; k < len; k++) {
                int d = hexval(t[k]);
                if (d < 0 || d >= base) { radix = 1; break; }
                if (!big) {
                    mag = mag * (unsigned long long)base + (unsigned long long)d;
                    if (mag > 1000000000000ULL) big = 1;
                }
            }
        }
        if (!radix && !big) {
            long long v = neg ? -(long long)mag : (long long)mag;
            if (v < LO || v > HI) range = 1;
        } else if (big) range = 1;

        if (syntax)   { fprintf(stderr, "%ld:syntax\n", idx); return 10; }
        if (radix)    { fprintf(stderr, "%ld:radix\n", idx);  return 12; }
        if (range)    { fprintf(stderr, "%ld:range\n", idx);  return 11; }
        printf("%ld:%lld\n", idx, neg ? -(long long)mag : (long long)mag);
        idx++;
    }
    return 0;
}
