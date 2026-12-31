#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include "tinyasr.h"
#include "tinylid.h"

/* usage: tinyasr_cli model.tzf vad.onnx lang|auto lid.bin audio.raw16k
   audio: raw little-endian int16 mono 16kHz. Prints JSON pieces. */
int main(int argc, char **argv) {
    if (argc < 6) { fprintf(stderr, "usage\n"); return 2; }
    char err[512] = {0};
    FILE *af = fopen(argv[5], "rb");
    if (!af) { perror("audio"); return 1; }
    fseek(af, 0, SEEK_END);
    long bytes = ftell(af);
    fseek(af, 0, SEEK_SET);
    int16_t *pcm16 = malloc(bytes);
    if (fread(pcm16, 1, bytes, af) != (size_t)bytes) return 1;
    fclose(af);
    size_t n = bytes / 2;
    float *pcm = malloc(n * sizeof(float));
    for (size_t i = 0; i < n; i++) pcm[i] = pcm16[i] / 32768.0f;
    free(pcm16);

    char lang[32];
    strncpy(lang, argv[3], sizeof lang - 1);
    if (strcmp(lang, "auto") == 0) {
        FILE *lf = fopen(argv[4], "rb");
        if (!lf) { perror("lid"); return 1; }
        fseek(lf, 0, SEEK_END);
        long lb = ftell(lf);
        fseek(lf, 0, SEEK_SET);
        uint8_t *lid_data = malloc(lb);
        if (fread(lid_data, 1, lb, lf) != (size_t)lb) return 1;
        fclose(lf);
        TinylidModel *lid = tinylid_load(lid_data, lb);
        if (!lid) { fprintf(stderr, "lid load failed\n"); return 1; }
        float p = 0;
        /* first 60 seconds is enough to identify */
        size_t probe = n > 16000 * 60 ? 16000 * 60 : n;
        if (tinylid_detect(lid, pcm, probe, "en,fa,ja,ar,tr,de,fr,es,ru,ko,zh,hi,ur",
                           lang, sizeof lang, &p) != 1)
            strcpy(lang, "en");
        fprintf(stderr, "detected=%s p=%.2f\n", lang, p);
        tinylid_free(lid);
        free(lid_data);
    }
    printf("{\"lang\":\"%s\"}\n", lang);
    fflush(stdout);

    tinyasr_models *m = tinyasr_load_file(argv[1], argv[2], err, sizeof err);
    if (!m) { fprintf(stderr, "load: %s\n", err); return 1; }
    tinyasr_set_threads(m, 4);
    tinyasr_file *f = tinyasr_file_new(m, lang, 4, err, sizeof err);
    if (!f) { fprintf(stderr, "file: %s\n", err); return 1; }
    size_t chunk = 16000 * 10;
    for (size_t off = 0; off < n; off += chunk) {
        size_t len = n - off < chunk ? n - off : chunk;
        tinyasr_file_push(f, pcm + off, len);
        const char *piece;
        while ((piece = tinyasr_file_next(f)) != NULL) {
            puts(piece);
            fflush(stdout);
        }
    }
    tinyasr_file_finish(f);
    const char *piece;
    while ((piece = tinyasr_file_next(f)) != NULL) puts(piece);
    tinyasr_file_free(f);
    tinyasr_free(m);
    free(pcm);
    return 0;
}
