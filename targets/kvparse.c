/* kvparse: small key-value/config parser (reference implementation - never shown to models) */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_INPUT 65536
#define MAX_LINE  4096
#define MAX_SECS  32
#define MAX_KEYS  256

static unsigned char raw[MAX_INPUT + 4];

typedef struct { char name[128]; int nkeys; int keys[128]; } Section;
typedef struct { char sec[128]; char key[128]; char *val; } KV;

static Section secs[MAX_SECS];
static int nsec = 0;
static KV kvs[MAX_KEYS];
static int nkv = 0;

static int is_sp(int c) { return c == ' ' || c == '\t'; }
static int is_name_char(int c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
           c == '_' || c == '-' || c == '.';
}
static int is_name(const char *s) {
    if (!*s) return 0;
    for (; *s; s++) if (!is_name_char((unsigned char)*s)) return 0;
    return 1;
}

static char *unquote_dq(const char *v, int len, int *err) {
    /* v[0]=='"', v[len-1]=='"' expected; len is the value length */
    if (len < 2 || v[len - 1] != '"') { *err = 9; return NULL; }
    char *o = malloc((size_t)len + 1);
    int oi = 0;
    for (int i = 1; i < len - 1; i++) {
        char c = v[i];
        if (c == '\\') {
            if (i + 1 >= len - 1) { *err = 8; free(o); return NULL; }
            char e = v[++i];
            if (e == 'n') o[oi++] = '\n';
            else if (e == 't') o[oi++] = '\t';
            else if (e == '"' || e == '\\') o[oi++] = e;
            else { *err = 8; free(o); return NULL; }
        } else if (c == '"') { *err = 8; free(o); return NULL; }
        else o[oi++] = c;
    }
    o[oi] = 0;
    return o;
}

static char *unquote_sq(const char *v, int len, int *err) {
    if (len < 2 || v[len - 1] != '\'') { *err = 9; return NULL; }
    char *o = malloc((size_t)len + 1);
    int oi = 0;
    for (int i = 1; i < len - 1; i++) {
        char c = v[i];
        if (c == '\\') {
            if (i + 1 >= len - 1) { *err = 8; free(o); return NULL; }
            char e = v[++i];
            if (e == '\'' || e == '\\') o[oi++] = e;
            else { o[oi++] = '\\'; o[oi++] = e; }
        } else o[oi++] = c;
    }
    o[oi] = 0;
    return o;
}

static char *dup_range(const char *s, int a, int b) {
    int n = b - a;
    char *o = malloc((size_t)n + 1);
    memcpy(o, s + a, (size_t)n);
    o[n] = 0;
    return o;
}

int main(void) {
    size_t n = fread(raw, 1, MAX_INPUT + 1, stdin);
    if (n > MAX_INPUT) { fprintf(stderr, "kv: input too long\n"); return 15; }

    int ln = 0;
    size_t pos = 0;
    int cur_sec = -1;
    while (pos < n) {
        size_t e = pos;
        while (e < n && raw[e] != '\n') e++;
        int len = (int)(e - pos);
        if (len > 0 && raw[pos + len - 1] == '\r') len--; /* CRLF tolerance */
        ln++;
        char *line = dup_range((const char *)raw + pos, 0, len);
        pos = e + 1;

        int a = 0, b = len;
        while (a < b && is_sp((unsigned char)line[a])) a++;
        while (b > a && is_sp((unsigned char)line[b - 1])) b--;
        if (a == b) { free(line); continue; }               /* blank */
        if (line[a] == '#' || line[a] == ';') { free(line); continue; } /* comment */

        if (line[a] == '[') {
            if (b <= a + 1 || line[b - 1] != ']') {
                fprintf(stderr, "kv:%d:bad-section\n", ln); return 6;
            }
            char *name = dup_range(line, a + 1, b - 1);
            if (!is_name(name)) {
                fprintf(stderr, "kv:%d:bad-section\n", ln); free(name); return 6;
            }
            for (int s = 0; s < nsec; s++)
                if (strcmp(secs[s].name, name) == 0) {
                    fprintf(stderr, "kv:%d:dup-section\n", ln); free(name); return 4;
                }
            if (nsec >= MAX_SECS) { fprintf(stderr, "kv: too many sections\n"); return 15; }
            cur_sec = nsec;
            snprintf(secs[nsec].name, sizeof secs[nsec].name, "%s", name);
            secs[nsec].nkeys = 0;
            nsec++;
            free(name);
            free(line);
            continue;
        }

        /* assignment */
        int eq = -1;
        for (int i = a; i < b; i++) if (line[i] == '=') { eq = i; break; }
        if (eq < 0) { fprintf(stderr, "kv:%d:no-equals\n", ln); return 3; }
        int ke = eq;
        while (ke > a && is_sp((unsigned char)line[ke - 1])) ke--;
        int vs = eq + 1;
        while (vs < b && is_sp((unsigned char)line[vs])) vs++;
        /* value end already trimmed to b */
        char *key = dup_range(line, a, ke);
        if (!is_name(key)) { fprintf(stderr, "kv:%d:bad-key\n", ln); free(key); free(line); return 7; }
        if (cur_sec < 0) { fprintf(stderr, "kv:%d:no-section\n", ln); free(key); free(line); return 2; }

        int vlen = b - vs;
        char *val = NULL;
        int err = 0;
        if (vlen >= 1 && line[vs] == '"') val = unquote_dq(line + vs, vlen, &err);
        else if (vlen >= 1 && line[vs] == '\'') val = unquote_sq(line + vs, vlen, &err);
        else {
            if (vlen == 0) val = dup_range("", 0, 0);
            else {
                int bad = 0;
                for (int i = vs; i < b; i++) if (line[i] == '"' || line[i] == '\'') bad = 1;
                if (bad) { err = 8; }
                else val = dup_range(line, vs, b);
            }
        }
        if (!val) {
            if (err == 9) fprintf(stderr, "kv:%d:unterminated\n", ln);
            else fprintf(stderr, "kv:%d:bad-value\n", ln);
            free(key); free(line);
            return err ? err : 8;
        }
        for (int k = 0; k < secs[cur_sec].nkeys; k++) {
            KV *kv = &kvs[secs[cur_sec].keys[k]];
            if (strcmp(kv->key, key) == 0) {
                fprintf(stderr, "kv:%d:dup-key\n", ln);
                free(key); free(val); free(line); return 5;
            }
        }
        if (nkv >= MAX_KEYS) { fprintf(stderr, "kv: too many keys\n"); return 15; }
        snprintf(kvs[nkv].sec, sizeof kvs[nkv].sec, "%s", secs[cur_sec].name);
        snprintf(kvs[nkv].key, sizeof kvs[nkv].key, "%s", key);
        kvs[nkv].val = val;
        secs[cur_sec].keys[secs[cur_sec].nkeys++] = nkv;
        nkv++;
        free(key);
        free(line);
    }

    /* canonical output */
    for (int s = 0; s < nsec; s++) {
        printf("[%s]\n", secs[s].name);
        for (int k = 0; k < secs[s].nkeys; k++) {
            const char *v = kvs[secs[s].keys[k]].val;
            int need_q = (v[0] == 0);
            for (const char *p = v; *p && !need_q; p++) {
                unsigned char c = (unsigned char)*p;
                if (c < 0x20 || c == 0x7F || c == '"' || c == '\'' || c == '#' || c == ';' ||
                    c == ' ' || c == '\t' || c == '[' || c == ']') need_q = 1;
            }
            printf("%s=", kvs[secs[s].keys[k]].key);
            if (!need_q) {
                printf("%s", v);
            } else {
                putchar('"');
                for (const char *p = v; *p; p++) {
                    if (*p == '\n') fputs("\\n", stdout);
                    else if (*p == '\t') fputs("\\t", stdout);
                    else if (*p == '"') fputs("\\\"", stdout);
                    else if (*p == '\\') fputs("\\\\", stdout);
                    else putchar(*p);
                }
                putchar('"');
            }
            putchar('\n');
        }
    }
    return 0;
}
