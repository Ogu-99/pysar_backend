#ifndef PYSAR_CORE_CODEC_LOUDNESS_H
#define PYSAR_CORE_CODEC_LOUDNESS_H

#include <stddef.h>
#include <stdint.h>

// Two cascaded biquads: b0, b1, b2, a1, a2 for each, a0 normalized to 1.
typedef struct {
    double stages[2][5];
} LoudnessFilter;

// Adds one channel's filtered energy into blocks of block samples that start every hop samples. Blocks past the
// end count as silence. blocks holds loudness_block_count() values and must start zeroed. Returns -1 when out of
// memory, else 0.
int loudness_add_channel(const int16_t *samples, size_t count, const LoudnessFilter *filter, size_t block, size_t hop,
                         double *blocks);

size_t loudness_block_count(size_t count, size_t hop);

#endif
