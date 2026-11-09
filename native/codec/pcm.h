#ifndef PYSAR_CORE_PCM_H
#define PYSAR_CORE_PCM_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint32_t state;
} PcmDither;

void pcm_dither_start(PcmDither *dither);

void pcm_from_float32(const uint8_t *data, size_t count, PcmDither *dither, int16_t *out);
void pcm_from_float64(const uint8_t *data, size_t count, PcmDither *dither, int16_t *out);

void pcm_from_wide(const uint8_t *data, size_t count, size_t sample_size, PcmDither *dither, int16_t *out);

void pcm_mix_down(const int16_t *samples, size_t frame_count, size_t channel_count, int16_t *out);

void pcm_scale(const int16_t *samples, size_t count, int64_t numerator, int64_t denominator, int16_t *out);

void pcm_to_8_bit(const int16_t *samples, size_t count, uint8_t *out);

void pcm_limit_float32(float *samples, size_t count, double ceiling);

#endif
