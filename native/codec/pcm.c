#include "codec/pcm.h"
#include <math.h>
#include <string.h>

#define FULL_SCALE 32768.0

#define DITHER_SEED       0x12345678u
#define DITHER_MULTIPLIER 1664525u
#define DITHER_INCREMENT  1013904223u
#define DITHER_SHIFT      8
#define DITHER_STEPS      16777216.0

#define BITS_PER_BYTE   8
#define WIDE_FULL_SCALE 2147483648.0
#define WIDE_SIGN_BIT   0x80000000u
#define WIDE_WRAP       0x100000000

#define PCM8_STEP      256
#define PCM8_HALF_STEP 128
#define PCM8_WRAP      256

void pcm_dither_start(PcmDither *dither)
{
    dither->state = DITHER_SEED;
}

static double dither_uniform(PcmDither *dither)
{
    dither->state = dither->state * DITHER_MULTIPLIER + DITHER_INCREMENT;
    return (double)(dither->state >> DITHER_SHIFT) / DITHER_STEPS;
}

static int16_t to_16_bit(double value, PcmDither *dither)
{
    double scaled = value * FULL_SCALE;
    if (isnan(scaled)) {
        return 0;
    }

    if (dither != NULL) {
        scaled += dither_uniform(dither) - dither_uniform(dither);
    }

    if (scaled >= INT16_MAX) {
        return INT16_MAX;
    }

    if (scaled <= INT16_MIN) {
        return INT16_MIN;
    }

    return (int16_t)nearbyint(scaled);
}

void pcm_from_float32(const uint8_t *data, size_t count, PcmDither *dither, int16_t *out)
{
    for (size_t i = 0; i < count; i++) {
        float value;
        memcpy(&value, data + i * sizeof(value), sizeof(value));
        out[i] = to_16_bit((double)value, dither);
    }
}

void pcm_from_float64(const uint8_t *data, size_t count, PcmDither *dither, int16_t *out)
{
    for (size_t i = 0; i < count; i++) {
        double value;
        memcpy(&value, data + i * sizeof(value), sizeof(value));
        out[i] = to_16_bit(value, dither);
    }
}

void pcm_from_wide(const uint8_t *data, size_t count, size_t sample_size, PcmDither *dither, int16_t *out)
{
    for (size_t i = 0; i < count; i++) {
        const uint8_t *bytes = data + i * sample_size;
        uint32_t bits = 0;
        for (size_t byte = 0; byte < sample_size; byte++) {
            bits |= (uint32_t)bytes[byte] << (BITS_PER_BYTE * (sizeof(bits) - sample_size + byte));
        }

        int64_t value = bits >= WIDE_SIGN_BIT ? (int64_t)bits - WIDE_WRAP : (int64_t)bits;
        out[i] = to_16_bit((double)value / WIDE_FULL_SCALE, dither);
    }
}

void pcm_mix_down(const int16_t *samples, size_t frame_count, size_t channel_count, int16_t *out)
{
    int64_t channels = (int64_t)channel_count;
    for (size_t frame = 0; frame < frame_count; frame++) {
        const int16_t *first = samples + frame * channel_count;
        int64_t sum = 0;
        for (size_t channel = 0; channel < channel_count; channel++) {
            sum += first[channel];
        }

        int64_t mean = sum / channels;
        if (sum % channels != 0 && sum < 0) {
            mean--;
        }

        out[frame] = (int16_t)mean;
    }
}

void pcm_to_8_bit(const int16_t *samples, size_t count, uint8_t *out)
{
    for (size_t i = 0; i < count; i++) {
        int32_t value = (int32_t)samples[i] + PCM8_HALF_STEP;
        int32_t rounded = value >= 0 ? value / PCM8_STEP : -((-value + PCM8_STEP - 1) / PCM8_STEP);
        if (rounded > INT8_MAX) {
            rounded = INT8_MAX;
        }

        out[i] = (uint8_t)(rounded < 0 ? rounded + PCM8_WRAP : rounded);
    }
}

void pcm_scale(const int16_t *samples, size_t count, int64_t numerator, int64_t denominator, int16_t *out)
{
    for (size_t i = 0; i < count; i++) {
        int64_t doubled = 2 * (int64_t)samples[i] * numerator;
        int64_t rounded = (doubled + (doubled < 0 ? -denominator : denominator)) / (2 * denominator);
        if (rounded > INT16_MAX) {
            rounded = INT16_MAX;
        } else if (rounded < INT16_MIN) {
            rounded = INT16_MIN;
        }

        out[i] = (int16_t)rounded;
    }
}

void pcm_limit_float32(float *samples, size_t count, double ceiling)
{
    double peak = 0;
    for (size_t i = 0; i < count; i++) {
        double magnitude = fabs(samples[i]);
        if (magnitude > peak) {
            peak = magnitude;
        }
    }

    if (!(peak > ceiling)) {
        return;
    }

    // Dividing by the peak puts the loudest sample exactly at the ceiling
    for (size_t i = 0; i < count; i++) {
        samples[i] = (float)(samples[i] / peak * ceiling);
    }
}
