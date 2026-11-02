#include "codec/ima_adpcm.h"

#include "common/integers.h"

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#define NIBBLE_BITS 4
#define NIBBLE_MASK 0xF

#define SIGN_BIT       0x8
#define MAGNITUDE_MASK 0x7
#define QUARTER_BIT    0x1
#define HALF_BIT       0x2
#define WHOLE_BIT      0x4

#define MAX_SAMPLE 0x7FFF
#define MIN_SAMPLE (-0x7FFF)

#define HEADER_INDEX_BYTE 2
#define HEADER_INDEX_MASK 0x7F
#define SIGN_16           0x8000
#define WRAP_16           0x10000
#define BYTE_BITS         8
#define BYTE_MASK         0xFF

static const int32_t STEPS[IMA_ADPCM_MAX_INDEX + 1] = {
    0x0007, 0x0008, 0x0009, 0x000A, 0x000B, 0x000C, 0x000D, 0x000E, 0x0010, 0x0011, 0x0013, 0x0015, 0x0017,
    0x0019, 0x001C, 0x001F, 0x0022, 0x0025, 0x0029, 0x002D, 0x0032, 0x0037, 0x003C, 0x0042, 0x0049, 0x0050,
    0x0058, 0x0061, 0x006B, 0x0076, 0x0082, 0x008F, 0x009D, 0x00AD, 0x00BE, 0x00D1, 0x00E6, 0x00FD, 0x0117,
    0x0133, 0x0151, 0x0173, 0x0198, 0x01C1, 0x01EE, 0x0220, 0x0256, 0x0292, 0x02D4, 0x031C, 0x036C, 0x03C3,
    0x0424, 0x048E, 0x0502, 0x0583, 0x0610, 0x06AB, 0x0756, 0x0812, 0x08E0, 0x09C3, 0x0ABD, 0x0BD0, 0x0CFF,
    0x0E4C, 0x0FBA, 0x114C, 0x1307, 0x14EE, 0x1706, 0x1954, 0x1BDC, 0x1EA5, 0x21B6, 0x2515, 0x28CA, 0x2CDF,
    0x315B, 0x364B, 0x3BB9, 0x41B2, 0x4844, 0x4F7E, 0x5771, 0x602F, 0x69CE, 0x7462, 0x7FFF,
};

static const int32_t INDEX_MOVES[MAGNITUDE_MASK + 1] = {-1, -1, -1, -1, 2, 4, 6, 8};

size_t ima_adpcm_needed_size(size_t start_sample, size_t sample_count)
{
    return (start_sample + sample_count + 1) / 2;
}

void ima_adpcm_read_header(const uint8_t *header, ImaAdpcmState *state)
{
    int32_t sample = (int32_t)header[0] | (int32_t)header[1] << 8;
    if (sample >= SIGN_16) {
        sample -= WRAP_16;
    }

    state->sample = sample;
    state->index = header[HEADER_INDEX_BYTE] & HEADER_INDEX_MASK;
}

static int32_t step_of(int32_t index)
{
    return index <= IMA_ADPCM_MAX_INDEX ? STEPS[index] : 0;
}

static void decode_code(int32_t code, ImaAdpcmState *state)
{
    int32_t step = step_of(state->index);
    int32_t difference = step >> 3;
    if (code & QUARTER_BIT) {
        difference += step >> 2;
    }

    if (code & HALF_BIT) {
        difference += step >> 1;
    }

    if (code & WHOLE_BIT) {
        difference += step;
    }

    if (code & SIGN_BIT) {
        state->sample -= difference;
        if (state->sample < MIN_SAMPLE) {
            state->sample = MIN_SAMPLE;
        }
    } else {
        state->sample += difference;
        if (state->sample > MAX_SAMPLE) {
            state->sample = MAX_SAMPLE;
        }
    }

    state->index += INDEX_MOVES[code & MAGNITUDE_MASK];
    if (state->index < 0) {
        state->index = 0;
    } else if (state->index > IMA_ADPCM_MAX_INDEX) {
        state->index = IMA_ADPCM_MAX_INDEX;
    }
}

int ima_adpcm_decode(const uint8_t *codes, size_t codes_size, size_t sample_count, size_t start_sample,
                     ImaAdpcmState *state, int16_t *out)
{
    if (sample_count > 0 && codes_size < ima_adpcm_needed_size(start_sample, sample_count)) {
        return -1;
    }

    for (size_t i = 0; i < sample_count; i++) {
        size_t position = start_sample + i;
        uint8_t byte = codes[position / 2];
        int32_t code = position % 2 ? byte >> NIBBLE_BITS : byte & NIBBLE_MASK;
        decode_code(code, state);
        out[i] = (int16_t)state->sample;
    }

    return 0;
}

//
// Encoding
//

#define START_SAMPLES    32
#define CLOSE_PATHS      16
#define CLOSE_CANDIDATES 3
#define CLOSE_WINDOW     4096
#define HEADER_PADDING   3

typedef struct {
    ImaAdpcmState state;
    int64_t missed;
    uint8_t from;
    uint8_t code;
} ClosePath;

static int64_t squared_distance(int32_t a, int32_t b)
{
    int64_t difference = (int64_t)a - (int64_t)b;
    return difference * difference;
}

static int32_t nearest_code(int32_t sample, const ImaAdpcmState *state, ImaAdpcmState *after)
{
    int32_t sign = sample < state->sample ? SIGN_BIT : 0;
    int32_t best = sign;
    int64_t best_distance = INT64_MAX;
    for (int32_t magnitude = 0; magnitude <= MAGNITUDE_MASK; magnitude++) {
        ImaAdpcmState trial = *state;
        decode_code(sign | magnitude, &trial);
        int64_t distance = squared_distance(trial.sample, sample);
        if (distance >= best_distance) {
            break;
        }

        best = sign | magnitude;
        best_distance = distance;
        *after = trial;
    }

    ImaAdpcmState away = *state;
    decode_code(sign ^ SIGN_BIT, &away);
    if (squared_distance(away.sample, sample) < best_distance) {
        best = sign ^ SIGN_BIT;
        *after = away;
    }

    return best;
}

static void put_code(uint8_t *codes, size_t position, int32_t code)
{
    uint8_t nibble = (uint8_t)(code & NIBBLE_MASK);
    codes[position / 2] |= position % 2 ? (uint8_t)(nibble << NIBBLE_BITS) : nibble;
}

static int64_t encode_nearest(const int16_t *samples, size_t count, ImaAdpcmState *state, uint8_t *codes,
                              int64_t limit)
{
    int64_t missed = 0;
    for (size_t i = 0; i < count && missed < limit; i++) {
        ImaAdpcmState after = *state;
        int32_t code = nearest_code(samples[i], state, &after);
        missed += squared_distance(after.sample, samples[i]);
        *state = after;
        if (codes != NULL) {
            put_code(codes, i, code);
        }
    }

    return missed;
}

static int32_t start_index(const int16_t *samples, size_t count, int32_t sample)
{
    size_t judged = min_size(count, START_SAMPLES);
    int32_t best = 0;
    int64_t best_missed = INT64_MAX;
    for (int32_t index = 0; index <= IMA_ADPCM_MAX_INDEX; index++) {
        ImaAdpcmState state = {sample, index};
        int64_t missed = encode_nearest(samples, judged, &state, NULL, best_missed);
        if (missed < best_missed) {
            best = index;
            best_missed = missed;
        }
    }

    return best;
}

static int keep_closest(ClosePath *grown, int count, ClosePath *kept)
{
    for (int i = 1; i < count; i++) {
        ClosePath path = grown[i];
        int j = i;
        for (; j > 0 && grown[j - 1].missed > path.missed; j--) {
            grown[j] = grown[j - 1];
        }

        grown[j] = path;
    }

    int kept_count = 0;
    for (int i = 0; i < count && kept_count < CLOSE_PATHS; i++) {
        bool same = false;
        for (int k = 0; k < kept_count && !same; k++) {
            same =
                kept[k].state.sample == grown[i].state.sample && kept[k].state.index == grown[i].state.index;
        }

        if (!same) {
            kept[kept_count++] = grown[i];
        }
    }

    return kept_count;
}

static int grow(const ClosePath *before, int before_count, int32_t sample, ClosePath *grown)
{
    int grown_count = 0;
    for (int from = 0; from < before_count; from++) {
        ImaAdpcmState nearest_state = before[from].state;
        int32_t nearest = nearest_code(sample, &before[from].state, &nearest_state);
        int32_t sign = nearest & SIGN_BIT;
        int32_t magnitude = nearest & MAGNITUDE_MASK;
        for (int32_t tried = magnitude - 1; tried <= magnitude + 1; tried++) {
            if (tried < 0 || tried > MAGNITUDE_MASK) {
                continue;
            }

            ImaAdpcmState after = before[from].state;
            decode_code(sign | tried, &after);
            int64_t missed = before[from].missed + squared_distance(after.sample, sample);
            grown[grown_count++] = (ClosePath){after, missed, (uint8_t)from, (uint8_t)(sign | tried)};
        }
    }

    return grown_count;
}

static int64_t encode_closely(const int16_t *samples, size_t count, ImaAdpcmState *state, uint8_t *codes,
                              ClosePath *ways)
{
    int64_t missed = 0;
    int way_counts[CLOSE_WINDOW];
    for (size_t window = 0; window < count; window += CLOSE_WINDOW) {
        size_t length = min_size(CLOSE_WINDOW, count - window);
        const ClosePath first = {*state, 0, 0, 0};
        for (size_t i = 0; i < length; i++) {
            const ClosePath *before = i > 0 ? ways + (i - 1) * CLOSE_PATHS : &first;
            int before_count = i > 0 ? way_counts[i - 1] : 1;
            ClosePath grown[CLOSE_PATHS * CLOSE_CANDIDATES];
            int grown_count = grow(before, before_count, samples[window + i], grown);
            way_counts[i] = keep_closest(grown, grown_count, ways + i * CLOSE_PATHS);
        }

        *state = ways[(length - 1) * CLOSE_PATHS].state;
        missed += ways[(length - 1) * CLOSE_PATHS].missed;
        int at = 0;
        for (size_t i = length; i-- > 0;) {
            const ClosePath *way = ways + i * CLOSE_PATHS + at;
            put_code(codes, window + i, way->code);
            at = way->from;
        }
    }

    return missed;
}

static void write_header(const ImaAdpcmState *state, uint8_t *header)
{
    uint16_t sample = (uint16_t)state->sample;
    header[0] = (uint8_t)(sample & BYTE_MASK);
    header[1] = (uint8_t)(sample >> BYTE_BITS);
    header[HEADER_INDEX_BYTE] = (uint8_t)state->index;
    header[HEADER_PADDING] = 0;
}

size_t ima_adpcm_blocks_size(size_t sample_count, size_t block_samples)
{
    if (sample_count == 0) {
        return 0;
    }

    size_t per_block = block_samples == 0 ? sample_count : min_size(block_samples, sample_count);
    size_t full = sample_count / per_block;
    size_t rest = sample_count % per_block;
    size_t block_size = IMA_ADPCM_HEADER_SIZE + per_block / 2 + per_block % 2;
    if (full > SIZE_MAX / block_size) {
        return SIZE_MAX;
    }

    size_t size = full * block_size;
    if (rest > 0) {
        size_t rest_size = IMA_ADPCM_HEADER_SIZE + rest / 2 + rest % 2;
        if (rest_size > SIZE_MAX - size) {
            return SIZE_MAX;
        }

        size += rest_size;
    }

    return size;
}

int ima_adpcm_encode_blocks(const int16_t *samples, size_t sample_count, size_t block_samples, int closely,
                            uint8_t *out)
{
    if (sample_count == 0) {
        return 0;
    }

    // The final block may be shorter than the requested size
    size_t per_block = block_samples == 0 ? sample_count : min_size(block_samples, sample_count);
    ClosePath *ways = NULL;
    uint8_t *nearest = NULL;
    if (closely) {
        ways = malloc(CLOSE_WINDOW * CLOSE_PATHS * sizeof(ClosePath));
        nearest = malloc(ima_adpcm_needed_size(0, per_block) + 1);
        if (ways == NULL || nearest == NULL) {
            free(ways);
            free(nearest);
            return -1;
        }
    }

    for (size_t start = 0; start < sample_count; start += per_block) {
        size_t count = min_size(per_block, sample_count - start);
        int32_t before = start > 0 ? samples[start - 1] : 0;
        ImaAdpcmState state = {before, start_index(samples + start, count, before)};
        write_header(&state, out);

        uint8_t *codes = out + IMA_ADPCM_HEADER_SIZE;
        size_t size = ima_adpcm_needed_size(0, count);
        memset(codes, 0, size);
        if (closely) {
            ImaAdpcmState nearest_state = state;
            memset(nearest, 0, size);
            int64_t missed_closely = encode_closely(samples + start, count, &state, codes, ways);
            int64_t missed_nearest =
                encode_nearest(samples + start, count, &nearest_state, nearest, INT64_MAX);
            if (missed_nearest < missed_closely) {
                memcpy(codes, nearest, size);
            }
        } else {
            encode_nearest(samples + start, count, &state, codes, INT64_MAX);
        }

        out = codes + size;
    }

    free(nearest);
    free(ways);
    return 0;
}
