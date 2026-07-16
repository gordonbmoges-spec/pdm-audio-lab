#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef HTONS
#undef HTONS
#endif
#include "OpenPDMFilter.h"

static long file_size(FILE *f)
{
    if (fseek(f, 0, SEEK_END) != 0) {
        return -1;
    }
    long size = ftell(f);
    if (size < 0) {
        return -1;
    }
    if (fseek(f, 0, SEEK_SET) != 0) {
        return -1;
    }
    return size;
}

static int read_all(const char *path, uint8_t **out_data, size_t *out_size)
{
    FILE *f = fopen(path, "rb");
    if (!f) {
        fprintf(stderr, "open input failed: %s: %s\n", path, strerror(errno));
        return 1;
    }

    long size = file_size(f);
    if (size <= 0) {
        fprintf(stderr, "input is empty or unreadable: %s\n", path);
        fclose(f);
        return 1;
    }

    uint8_t *data = (uint8_t *)malloc((size_t)size);
    if (!data) {
        fprintf(stderr, "malloc failed: %ld bytes\n", size);
        fclose(f);
        return 1;
    }

    size_t read = fread(data, 1, (size_t)size, f);
    fclose(f);
    if (read != (size_t)size) {
        fprintf(stderr, "short read: expected=%ld got=%zu\n", size, read);
        free(data);
        return 1;
    }

    *out_data = data;
    *out_size = (size_t)size;
    return 0;
}

static int write_pcm16(FILE *out, uint16_t *samples, uint32_t count)
{
    for (uint32_t i = 0; i < count; ++i) {
        int16_t sample = (int16_t)samples[i];
        if (fwrite(&sample, sizeof(sample), 1, out) != 1) {
            return 1;
        }
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc != 6 && argc != 8) {
        fprintf(stderr, "usage: %s input.pdm output.pcm sample_rate_hz decimation volume [lp_hz hp_hz]\n", argv[0]);
        return 2;
    }

    const char *input_path = argv[1];
    const char *output_path = argv[2];
    const uint32_t sample_rate_hz = (uint32_t)strtoul(argv[3], NULL, 10);
    const uint32_t decimation = (uint32_t)strtoul(argv[4], NULL, 10);
    const uint32_t volume = (uint32_t)strtoul(argv[5], NULL, 10);
    const float lp_hz = argc == 8 ? strtof(argv[6], NULL) : ((float)sample_rate_hz / 2.0f);
    const float hp_hz = argc == 8 ? strtof(argv[7], NULL) : 10.0f;

    if (sample_rate_hz == 0 || sample_rate_hz > 65535 || (sample_rate_hz % 1000U) != 0) {
        fprintf(stderr, "sample_rate_hz must be 1000-divisible and <= 65535: %u\n", sample_rate_hz);
        return 2;
    }
    if (decimation != 64U && decimation != 128U) {
        fprintf(stderr, "OpenPDMFilter supports decimation 64 or 128 in this wrapper: %u\n", decimation);
        return 2;
    }
    if (volume == 0 || volume > 1024U) {
        fprintf(stderr, "volume out of range: %u\n", volume);
        return 2;
    }
    if (lp_hz < 0.0f || lp_hz > ((float)sample_rate_hz / 2.0f) || hp_hz < 0.0f || hp_hz > ((float)sample_rate_hz / 2.0f)) {
        fprintf(stderr, "invalid lp_hz/hp_hz: lp=%.1f hp=%.1f sample_rate=%u\n", lp_hz, hp_hz, sample_rate_hz);
        return 2;
    }

    uint8_t *raw = NULL;
    size_t raw_size = 0;
    if (read_all(input_path, &raw, &raw_size) != 0) {
        return 1;
    }

    const uint32_t samples_per_ms = sample_rate_hz / 1000U;
    const uint32_t bytes_per_ms = samples_per_ms * (decimation / 8U);
    const size_t usable_raw_size = raw_size - (raw_size % bytes_per_ms);
    if (usable_raw_size < bytes_per_ms) {
        fprintf(stderr, "not enough input for one OpenPDMFilter millisecond block\n");
        free(raw);
        return 1;
    }

    FILE *out = fopen(output_path, "wb");
    if (!out) {
        fprintf(stderr, "open output failed: %s: %s\n", output_path, strerror(errno));
        free(raw);
        return 1;
    }

    TPDMFilter_InitStruct filter;
    memset(&filter, 0, sizeof(filter));
    filter.Fs = (uint16_t)sample_rate_hz;
    filter.LP_HZ = lp_hz;
    filter.HP_HZ = hp_hz;
    filter.In_MicChannels = 1;
    filter.Out_MicChannels = 1;
    filter.Decimation = (uint8_t)decimation;
    filter.MaxVolume = 64;
#ifdef PICO_BUILD
    filter.Gain = 16;
#endif
    Open_PDM_Filter_Init(&filter);

    uint16_t pcm[64];
    size_t frames = usable_raw_size / bytes_per_ms;
    for (size_t frame = 0; frame < frames; ++frame) {
        uint8_t *in = raw + (frame * bytes_per_ms);
        memset(pcm, 0, sizeof(pcm));
        if (decimation == 64U) {
            Open_PDM_Filter_64(in, pcm, (uint16_t)volume, &filter);
        } else {
            Open_PDM_Filter_128(in, pcm, (uint16_t)volume, &filter);
        }
        if (write_pcm16(out, pcm, samples_per_ms) != 0) {
            fprintf(stderr, "write output failed: %s\n", strerror(errno));
            fclose(out);
            free(raw);
            return 1;
        }
    }

    fclose(out);
    free(raw);
    fprintf(stderr,
            "decoded_ms=%zu sample_rate_hz=%u decimation=%u volume=%u lp_hz=%.1f hp_hz=%.1f "
            "openpdm_init_count=1 block_count=%zu block_bytes=%u samples_per_block=%u "
            "filter_state_reused=1 filter_reset_per_block=0\n",
            frames, sample_rate_hz, decimation, volume, lp_hz, hp_hz,
            frames, bytes_per_ms, samples_per_ms);
    return 0;
}
