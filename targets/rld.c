/* rld: run-length decoder (reference implementation - never shown to models) */
#include <stdio.h>
#include <stdlib.h>

#define MAX_INPUT    65536
#define MAX_OUTPUT   4096
#define MAX_RUN     64

static unsigned char buf[MAX_INPUT + 4];

int main(void) {
    size_t n = fread(buf, 1, MAX_INPUT + 1, stdin);
    if (n > MAX_INPUT) { fprintf(stderr, "rld: input too long\n"); return 6; }

    size_t i = 0;
    size_t out = 0;
    while (i < n) {
        unsigned char c = buf[i];
        if (c == '\\') {
            if (i + 1 >= n) { fprintf(stderr, "rld: dangling escape at %zu\n", i); return 3; }
            if (out + 1 > MAX_OUTPUT) { fprintf(stderr, "rld: output too long\n"); return 5; }
            putchar(buf[i + 1]);
            out++;
            i += 2;
            continue;
        }
        if (c == '*') {
            size_t start = i;
            size_t j = i + 1;
            unsigned long count = 0;
            int digits = 0;
            while (j < n && buf[j] >= '0' && buf[j] <= '9') {
                count = count * 10 + (buf[j] - '0');
                if (count > 1000000) count = 1000000;
                digits++;
                j++;
            }
            if (digits == 0 || j + 1 >= n || buf[j] != ';') {
                fprintf(stderr, "rld: bad run at %zu\n", start);
                return 2;
            }
            if (count < 1 || count > MAX_RUN) {
                fprintf(stderr, "rld: run length %lu\n", count);
                return 4;
            }
            unsigned char rep = buf[j + 1];
            if (out + count > MAX_OUTPUT) { fprintf(stderr, "rld: output too long\n"); return 5; }
            for (unsigned long k = 0; k < count; k++) putchar(rep);
            out += count;
            i = j + 2;
            continue;
        }
        if (out + 1 > MAX_OUTPUT) { fprintf(stderr, "rld: output too long\n"); return 5; }
        putchar(c);
        out++;
        i++;
    }
    return 0;
}
