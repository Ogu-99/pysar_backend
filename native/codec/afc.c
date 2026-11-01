#include "codec/afc.h"
#include "common/integers.h"
#include <stdlib.h>

#define COEFFICIENT_BITS 11
#define NIBBLE_BITS      4
#define NIBBLE_MASK      0xF
#define HEADER_SIZE      1
#define BYTE_BITS        8

#define ADPCM4_SHIFT COEFFICIENT_BITS
#define ADPCM2_SHIFT (COEFFICIENT_BITS + 2)


#define MAX_EXPONENT  15
#define WRAPPED_SCALE (-32768)
#define MAX_ENCODED_EXPONENT 12

static const int64_t COEFFICIENTS[AFC_COEFFICIENT_PAIRS][2] = {
    {0, 0},        {2048, 0},     {0, 2048},     {1024, 1024},  {4096, -2048}, {3584, -1536},
    {3072, -1024}, {4608, -2560}, {4200, -2248}, {4800, -2300}, {5120, -3072}, {2048, -2048},
    {1024, -1024}, {-1024, 1024}, {-1024, 0},    {-2048, 0},
};

static int64_t scale_of(int exponent)
{
    return exponent == MAX_EXPONENT ? WRAPPED_SCALE : (int64_t)1 << exponent;
}

static int64_t predict(int pair, AfcHistory history)
{
    int64_t sum = COEFFICIENTS[pair][0] * history.hist1 + COEFFICIENTS[pair][1] * history.hist2;
    return shift_right(sum, COEFFICIENT_BITS);
}

size_t afc_frame_size(int bits)
{
    if (bits == 4) {
        return AFC_ADPCM4_FRAME_SIZE;
    }

    return bits == 2 ? AFC_ADPCM2_FRAME_SIZE : 0;
}

size_t afc_encoded_size(size_t sample_count, int bits)
{
    size_t frames = (sample_count + AFC_SAMPLES_PER_FRAME - 1) / AFC_SAMPLES_PER_FRAME;
    return frames * afc_frame_size(bits);
}

size_t afc_needed_size(size_t start_sample, size_t sample_count, int bits)
{
    size_t frame = start_sample / AFC_SAMPLES_PER_FRAME;
    size_t index = start_sample % AFC_SAMPLES_PER_FRAME;
    return frame * afc_frame_size(bits) + afc_encoded_size(index + sample_count, bits);
}

static int64_t residual_at(const uint8_t *residuals, int bits, size_t index)
{
    size_t per_byte = BYTE_BITS / (size_t)bits;
    uint8_t byte = residuals[index / per_byte];
    int shift = BYTE_BITS - bits * (int)(index % per_byte + 1);
    int64_t value = (byte >> shift) & ((1 << bits) - 1);
    return value >= (1 << (bits - 1)) ? value - (1 << bits) : value;
}

int afc_decode(const uint8_t *data, size_t data_size, int bits, size_t sample_count, size_t start_sample,
               AfcHistory *history, int16_t *out)
{
    size_t frame_size = afc_frame_size(bits);
    if (frame_size == 0) {
        return -1;
    }

    if (sample_count > 0 && data_size < afc_needed_size(start_sample, sample_count, bits)) {
        return -1;
    }

    int shift = bits == 4 ? ADPCM4_SHIFT : ADPCM2_SHIFT;
    int64_t hist1 = history->hist1;
    int64_t hist2 = history->hist2;
    size_t index = start_sample % AFC_SAMPLES_PER_FRAME;
    size_t offset = start_sample / AFC_SAMPLES_PER_FRAME * frame_size;
    size_t written = 0;

    while (written < sample_count) {
        uint8_t header = data[offset];
        int64_t scale = scale_of(header >> NIBBLE_BITS);
        int64_t coef1 = COEFFICIENTS[header & NIBBLE_MASK][0];
        int64_t coef2 = COEFFICIENTS[header & NIBBLE_MASK][1];

        for (; index < AFC_SAMPLES_PER_FRAME && written < sample_count; index++) {
            int64_t residual = residual_at(data + offset + HEADER_SIZE, bits, index);
            int64_t sum = scale * residual * ((int64_t)1 << shift) + coef1 * hist1 + coef2 * hist2;
            int64_t sample = clamp16(shift_right(sum, COEFFICIENT_BITS));

            out[written++] = (int16_t)sample;
            hist2 = hist1;
            hist1 = sample;
        }

        index = 0;
        offset += frame_size;
    }

    history->hist1 = hist1;
    history->hist2 = hist2;
    return 0;
}

typedef struct {
    int pair;
    int exponent;
    int64_t error;
    int64_t residuals[AFC_SAMPLES_PER_FRAME];
    AfcHistory history;
} FrameAttempt;

typedef struct {
    int64_t min;
    int64_t max;
    int64_t step;
} Residuals;

static Residuals residuals_of(int bits, int exponent)
{
    int shift = bits == 4 ? ADPCM4_SHIFT : ADPCM2_SHIFT;
    int64_t step = scale_of(exponent) * ((int64_t)1 << (shift - COEFFICIENT_BITS));
    Residuals range = {-((int64_t)1 << (bits - 1)), ((int64_t)1 << (bits - 1)) - 1, step};
    return range;
}

static int64_t clamp_residual(int64_t value, Residuals range)
{
    return value < range.min ? range.min : value > range.max ? range.max : value;
}

static void quantize(const int64_t *frame, size_t count, int bits, int pair, int exponent, AfcHistory start,
                     int64_t limit, FrameAttempt *attempt)
{
    Residuals range = residuals_of(bits, exponent);
    AfcHistory history = start;
    attempt->pair = pair;
    attempt->exponent = exponent;
    attempt->error = 0;

    for (size_t i = 0; i < count; i++) {
        int64_t prediction = predict(pair, history);
        int64_t nearest = floor_divide(2 * (frame[i] - prediction) + range.step, 2 * range.step);
        int64_t residual = clamp_residual(nearest, range);
        int64_t decoded = clamp16(residual * range.step + prediction);
        int64_t deviation = frame[i] - decoded;

        attempt->residuals[i] = residual;
        attempt->error += deviation * deviation;
        history.hist2 = history.hist1;
        history.hist1 = decoded;
        if (attempt->error > limit) {
            return;
        }
    }

    attempt->history = history;
}

#define CLOSE_PATHS      8
#define CLOSE_CANDIDATES 2

typedef struct {
    AfcHistory history;
    int64_t error;
    int from;
    int64_t residual;
} ClosePath;

static int keep_closest(ClosePath *grown, int count, ClosePath *kept)
{
    for (int i = 1; i < count; i++) {
        ClosePath path = grown[i];
        int j = i;
        for (; j > 0 && grown[j - 1].error > path.error; j--) {
            grown[j] = grown[j - 1];
        }

        grown[j] = path;
    }

    int kept_count = 0;
    for (int i = 0; i < count && kept_count < CLOSE_PATHS; i++) {
        bool same = false;
        for (int k = 0; k < kept_count && !same; k++) {
            same = kept[k].history.hist1 == grown[i].history.hist1 &&
                   kept[k].history.hist2 == grown[i].history.hist2;
        }

        if (!same) {
            kept[kept_count++] = grown[i];
        }
    }

    return kept_count;
}

static void search_closely(const int64_t *frame, size_t count, int bits, int pair, int exponent,
                           AfcHistory start, FrameAttempt *attempt)
{
    ClosePath ways[AFC_SAMPLES_PER_FRAME][CLOSE_PATHS];
    int way_counts[AFC_SAMPLES_PER_FRAME];
    const ClosePath first = {start, 0, 0, 0};
    Residuals range = residuals_of(bits, exponent);

    for (size_t i = 0; i < count; i++) {
        const ClosePath *before = i > 0 ? ways[i - 1] : &first;
        int before_count = i > 0 ? way_counts[i - 1] : 1;
        ClosePath grown[CLOSE_PATHS * CLOSE_CANDIDATES];
        int grown_count = 0;
        for (int from = 0; from < before_count; from++) {
            AfcHistory history = before[from].history;
            int64_t prediction = predict(pair, history);
            int64_t lower = floor_divide(frame[i] - prediction, range.step);
            int64_t candidates[CLOSE_CANDIDATES] = {clamp_residual(lower, range),
                                                    clamp_residual(lower + 1, range)};
            int candidate_count = candidates[0] == candidates[1] ? 1 : CLOSE_CANDIDATES;
            for (int candidate = 0; candidate < candidate_count; candidate++) {
                int64_t residual = candidates[candidate];
                int64_t decoded = clamp16(residual * range.step + prediction);
                int64_t deviation = frame[i] - decoded;
                AfcHistory after = {decoded, history.hist1};
                int64_t error = before[from].error + deviation * deviation;
                grown[grown_count++] = (ClosePath){after, error, from, residual};
            }
        }

        way_counts[i] = keep_closest(grown, grown_count, ways[i]);
    }

    attempt->pair = pair;
    attempt->exponent = exponent;
    attempt->error = ways[count - 1][0].error;
    attempt->history = ways[count - 1][0].history;
    int at = 0;
    for (size_t i = count; i-- > 0;) {
        attempt->residuals[i] = ways[i][at].residual;
        at = ways[i][at].from;
    }
}

static void write_frame(const FrameAttempt *attempt, size_t count, int bits, uint8_t *out)
{
    size_t frame_size = afc_frame_size(bits);
    size_t per_byte = BYTE_BITS / (size_t)bits;
    uint8_t mask = (uint8_t)((1u << bits) - 1);
    out[0] = (uint8_t)(attempt->exponent << NIBBLE_BITS | attempt->pair);
    for (size_t i = HEADER_SIZE; i < frame_size; i++) {
        out[i] = 0;
    }

    for (size_t i = 0; i < count; i++) {
        int shift = BYTE_BITS - bits * (int)(i % per_byte + 1);
        uint8_t value = (uint8_t)((uint8_t)(attempt->residuals[i] & mask) << shift);
        out[HEADER_SIZE + i / per_byte] = (uint8_t)(out[HEADER_SIZE + i / per_byte] | value);
    }
}

static AfcHistory encode_frame(const int64_t *frame, size_t count, int bits, AfcHistory history, bool closely,
                               bool plain, uint8_t *out)
{
    FrameAttempt best = {0, 0, INT64_MAX, {0}, history};
    int best_exponents[AFC_COEFFICIENT_PAIRS];
    int pairs = plain ? 1 : AFC_COEFFICIENT_PAIRS;
    for (int pair = 0; pair < pairs; pair++) {
        int64_t pair_best = INT64_MAX;
        best_exponents[pair] = 0;
        for (int exponent = 0; exponent <= MAX_ENCODED_EXPONENT; exponent++) {
            FrameAttempt attempt;
            quantize(frame, count, bits, pair, exponent, history, pair_best, &attempt);
            if (attempt.error < pair_best) {
                pair_best = attempt.error;
                best_exponents[pair] = exponent;
                if (attempt.error < best.error) {
                    best = attempt;
                }
            }
        }
    }

    for (int pair = 0; closely && pair < pairs; pair++) {
        for (int exponent = best_exponents[pair] - 1; exponent <= best_exponents[pair] + 1; exponent++) {
            if (exponent < 0 || exponent > MAX_ENCODED_EXPONENT) {
                continue;
            }

            FrameAttempt searched;
            search_closely(frame, count, bits, pair, exponent, history, &searched);
            if (searched.error < best.error) {
                best = searched;
            }
        }
    }

    write_frame(&best, count, bits, out);
    return best.history;
}

int afc_encode(const int16_t *samples, size_t sample_count, int bits, AfcHistory *history, bool closely,
               size_t plain_frame, uint8_t *out)
{
    size_t frame_size = afc_frame_size(bits);
    if (frame_size == 0) {
        return -1;
    }

    int64_t frame[AFC_SAMPLES_PER_FRAME];
    for (size_t start = 0; start < sample_count; start += AFC_SAMPLES_PER_FRAME) {
        size_t count = sample_count - start;
        if (count > AFC_SAMPLES_PER_FRAME) {
            count = AFC_SAMPLES_PER_FRAME;
        }

        for (size_t i = 0; i < count; i++) {
            frame[i] = samples[start + i];
        }

        bool plain = start / AFC_SAMPLES_PER_FRAME == plain_frame;
        *history = encode_frame(frame, count, bits, *history, closely, plain, out);
        out += frame_size;
    }

    return 0;
}
