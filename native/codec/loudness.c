#include "codec/loudness.h"

#include <stdlib.h>

size_t loudness_block_count(size_t count, size_t hop)
{
    return count == 0 ? 0 : (count + hop - 1) / hop;
}

static size_t greatest_divisor(size_t a, size_t b)
{
    while (b != 0) {
        size_t rest = a % b;
        a = b;
        b = rest;
    }
    return a;
}

int loudness_add_channel(const int16_t *samples, size_t count, const LoudnessFilter *filter, size_t block, size_t hop,
                         double *blocks)
{
    // Energy is summed per slice of the greatest common divisor first, so each sample is filtered once.
    size_t slice = greatest_divisor(block, hop);
    size_t slices = (count + slice - 1) / slice;
    double *energy = calloc(slices == 0 ? 1 : slices, sizeof(double));
    if (energy == NULL) {
        return -1;
    }

    double state[2][4] = {{0}};
    for (size_t index = 0; index < count; index++) {
        double value = samples[index] / 32768.0;
        for (int stage = 0; stage < 2; stage++) {
            const double *c = filter->stages[stage];
            double *s = state[stage];
            double out = c[0] * value + c[1] * s[0] + c[2] * s[1] - c[3] * s[2] - c[4] * s[3];
            s[1] = s[0];
            s[0] = value;
            s[3] = s[2];
            s[2] = out;
            value = out;
        }
        energy[index / slice] += value * value;
    }

    size_t per_block = block / slice;
    size_t per_hop = hop / slice;
    size_t block_count = loudness_block_count(count, hop);
    for (size_t index = 0; index < block_count; index++) {
        size_t first = index * per_hop;
        double sum = 0.0;
        for (size_t each = first; each < first + per_block && each < slices; each++) {
            sum += energy[each];
        }
        blocks[index] += sum / (double)block;
    }
    free(energy);
    return 0;
}
