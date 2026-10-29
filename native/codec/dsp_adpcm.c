#include "codec/dsp_adpcm.h"

#include "common/integers.h"

#include <float.h>
#include <math.h>
#include <stdbool.h>
#include <stdlib.h>


#define COEFFICIENT_BITS DSP_ADPCM_COEFFICIENT_BITS
#define COEFFICIENT_ONE  (1 << COEFFICIENT_BITS)
#define COEFFICIENT_HALF (1 << (COEFFICIENT_BITS - 1))


#define NIBBLE_BITS 4
#define NIBBLE_MASK 0xF
#define NIBBLE_MIN  (-8)
#define NIBBLE_MAX  7

#define NIBBLE_WRAP     (-16)
#define PREDICTOR_MASK  7
#define PREDICTORS      DSP_ADPCM_PREDICTORS
#define MAX_SCALE       12
#define RESIDUAL_BYTE_0 1


static const double ROUNDING = (double)0.4999999f;


#define ACCEPTED_OVERFLOW 1
#define OVERFLOW_OFFSET   8
#define OVERFLOW_SKIP     256

size_t dsp_adpcm_encoded_size(size_t sample_count)
{
    size_t frames = (sample_count + DSP_ADPCM_SAMPLES_PER_FRAME - 1) / DSP_ADPCM_SAMPLES_PER_FRAME;
    return frames * DSP_ADPCM_FRAME_SIZE;
}

size_t dsp_adpcm_needed_size(size_t start_sample, size_t sample_count)
{
    size_t frame = start_sample / DSP_ADPCM_SAMPLES_PER_FRAME;
    size_t nibble = start_sample % DSP_ADPCM_SAMPLES_PER_FRAME;
    return frame * DSP_ADPCM_FRAME_SIZE + dsp_adpcm_encoded_size(nibble + sample_count);
}

//
// Decoding
//

int dsp_adpcm_decode(const uint8_t *data, size_t data_size,
                     const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT], size_t sample_count,
                     size_t start_sample, DspAdpcmHistory *history, int16_t *out)
{
    if (sample_count > 0 && data_size < dsp_adpcm_needed_size(start_sample, sample_count)) {
        return -1;
    }

    int64_t hist1 = history->hist1;
    int64_t hist2 = history->hist2;
    size_t nibble = start_sample % DSP_ADPCM_SAMPLES_PER_FRAME;
    size_t offset = start_sample / DSP_ADPCM_SAMPLES_PER_FRAME * DSP_ADPCM_FRAME_SIZE;
    size_t written = 0;

    while (written < sample_count) {
        uint8_t header = data[offset];
        int predictor = (header >> NIBBLE_BITS) & PREDICTOR_MASK;
        int64_t coef1 = coefficients[2 * predictor];
        int64_t coef2 = coefficients[2 * predictor + 1];
        int scale = header & NIBBLE_MASK;

        for (; nibble < DSP_ADPCM_SAMPLES_PER_FRAME && written < sample_count; nibble++) {
            uint8_t byte = data[offset + RESIDUAL_BYTE_0 + nibble / 2];
            int64_t residual = nibble % 2 ? byte & NIBBLE_MASK : byte >> NIBBLE_BITS;
            if (residual > NIBBLE_MAX) {
                residual += NIBBLE_WRAP;
            }

            int64_t prediction =
                shift_right(coef1 * hist1 + coef2 * hist2 + COEFFICIENT_HALF, COEFFICIENT_BITS);
            int64_t sample = clamp16(prediction + residual * ((int64_t)1 << scale));

            out[written++] = (int16_t)sample;
            hist2 = hist1;
            hist1 = sample;
        }

        nibble = 0;
        offset += DSP_ADPCM_FRAME_SIZE;
    }

    history->hist1 = hist1;
    history->hist2 = hist2;
    return 0;
}

//
// Encoding
//

typedef struct {
    double error;
    int scale;
    int64_t residuals[DSP_ADPCM_SAMPLES_PER_FRAME];
    DspAdpcmHistory history;
} FrameAttempt;


static int first_scale(const int64_t *frame, size_t count, int64_t coef1, int64_t coef2,
                       DspAdpcmHistory start)
{
    int64_t distance = 0;
    int64_t older = start.hist2;
    int64_t newer = start.hist1;
    for (size_t i = 0; i < count; i++) {
        int64_t difference = clamp16(frame[i] - (older * coef2 + newer * coef1) / COEFFICIENT_ONE);
        if (llabs(difference) > llabs(distance)) {
            distance = difference;
        }

        older = newer;
        newer = frame[i];
    }

    int scale = 0;
    while (scale <= MAX_SCALE && (distance > NIBBLE_MAX || distance < NIBBLE_MIN)) {
        scale++;
        distance /= 2;
    }

    return scale <= 1 ? -1 : scale - 2;
}


static int64_t quantize(const int64_t *frame, size_t count, int64_t coef1, int64_t coef2, int scale,
                        DspAdpcmHistory start, FrameAttempt *attempt)
{
    int64_t step = (int64_t)1 << scale;
    double reciprocal = 1.0 / (double)step; // step is a power of two
    int64_t overflow = 0;
    int64_t older = start.hist2;
    int64_t newer = start.hist1;
    attempt->error = 0.0;

    for (size_t i = 0; i < count; i++) {
        int64_t prediction = older * coef2 + newer * coef1;
        int64_t difference = (frame[i] * COEFFICIENT_ONE - prediction) / COEFFICIENT_ONE;
        double scaled = (double)difference * reciprocal;
        int64_t residual = difference > 0 ? (int64_t)(scaled + ROUNDING) : (int64_t)(scaled - ROUNDING);

        if (residual < NIBBLE_MIN) {
            if (NIBBLE_MIN - residual > overflow) {
                overflow = NIBBLE_MIN - residual;
            }

            residual = NIBBLE_MIN;
        } else if (residual > NIBBLE_MAX) {
            if (residual - NIBBLE_MAX > overflow) {
                overflow = residual - NIBBLE_MAX;
            }

            residual = NIBBLE_MAX;
        }

        attempt->residuals[i] = residual;
        int64_t residual_value = residual * step * COEFFICIENT_ONE;
        int64_t decoded =
            clamp16(shift_right(prediction + residual_value + COEFFICIENT_HALF, COEFFICIENT_BITS));
        double deviation = (double)(frame[i] - decoded);
        attempt->error += deviation * deviation;
        older = newer;
        newer = decoded;
    }

    attempt->history.hist1 = newer;
    attempt->history.hist2 = older;
    return overflow;
}


static FrameAttempt try_coefficients(const int64_t *frame, size_t count, int64_t coef1, int64_t coef2,
                                     DspAdpcmHistory start)
{
    FrameAttempt attempt = {0};
    int scale = first_scale(frame, count, coef1, coef2, start);
    while (true) {
        scale++;
        int64_t overflow = quantize(frame, count, coef1, coef2, scale, start, &attempt);

        if (scale == MAX_SCALE) {
            break;
        }

        for (int64_t x = overflow + OVERFLOW_OFFSET; x > OVERFLOW_SKIP; x >>= 1) {
            scale++;
            if (scale >= MAX_SCALE) {
                scale = MAX_SCALE - 1;
            }
        }

        if (overflow <= ACCEPTED_OVERFLOW) {
            break;
        }
    }

    attempt.scale = scale;
    return attempt;
}


#define CLOSE_PATHS      8
#define CLOSE_CANDIDATES 2

typedef struct {
    DspAdpcmHistory history;
    double error;
    int from;
    int64_t residual;
} ClosePath;

static int64_t clamp_nibble(int64_t value)
{
    return value < NIBBLE_MIN ? NIBBLE_MIN : value > NIBBLE_MAX ? NIBBLE_MAX : value;
}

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


static FrameAttempt search_closely(const int64_t *frame, size_t count, int64_t coef1, int64_t coef2,
                                   int scale, DspAdpcmHistory start)
{
    ClosePath ways[DSP_ADPCM_SAMPLES_PER_FRAME][CLOSE_PATHS];
    int way_counts[DSP_ADPCM_SAMPLES_PER_FRAME];
    const ClosePath first = {start, 0.0, 0, 0};
    const int64_t step = ((int64_t)1 << scale) * COEFFICIENT_ONE;

    for (size_t i = 0; i < count; i++) {
        const ClosePath *before = i > 0 ? ways[i - 1] : &first;
        int before_count = i > 0 ? way_counts[i - 1] : 1;
        ClosePath grown[CLOSE_PATHS * CLOSE_CANDIDATES];
        int grown_count = 0;
        for (int from = 0; from < before_count; from++) {
            DspAdpcmHistory history = before[from].history;
            int64_t prediction = history.hist2 * coef2 + history.hist1 * coef1;
            int64_t lower = floor_divide(frame[i] * COEFFICIENT_ONE - prediction, step);
            int64_t candidates[CLOSE_CANDIDATES] = {clamp_nibble(lower), clamp_nibble(lower + 1)};
            int candidate_count = candidates[0] == candidates[1] ? 1 : CLOSE_CANDIDATES;
            for (int candidate = 0; candidate < candidate_count; candidate++) {
                int64_t residual = candidates[candidate];
                int64_t decoded =
                    clamp16(shift_right(prediction + residual * step + COEFFICIENT_HALF, COEFFICIENT_BITS));
                double deviation = (double)(frame[i] - decoded);
                DspAdpcmHistory after = {decoded, history.hist1};
                double error = before[from].error + deviation * deviation;
                grown[grown_count++] = (ClosePath){after, error, from, residual};
            }
        }

        way_counts[i] = keep_closest(grown, grown_count, ways[i]);
    }

    FrameAttempt attempt = {
        .error = ways[count - 1][0].error, .scale = scale, .history = ways[count - 1][0].history};
    int at = 0;
    for (size_t i = count; i-- > 0;) {
        attempt.residuals[i] = ways[i][at].residual;
        at = ways[i][at].from;
    }

    return attempt;
}

static DspAdpcmHistory encode_frame(const int64_t *frame, size_t count,
                                    const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT],
                                    DspAdpcmHistory history, bool closely, uint8_t *out)
{
    FrameAttempt best = {0};
    int best_predictor = 0;
    best.error = HUGE_VAL;
    best.history = history;

    for (int predictor = 0; predictor < PREDICTORS; predictor++) {
        int64_t coef1 = coefficients[2 * predictor];
        int64_t coef2 = coefficients[2 * predictor + 1];
        FrameAttempt attempt = try_coefficients(frame, count, coef1, coef2, history);
        if (attempt.error < best.error) {
            best = attempt;
            best_predictor = predictor;
        }

        for (int scale = attempt.scale - 1; closely && scale <= attempt.scale + 1; scale++) {
            if (scale < 0 || scale > MAX_SCALE) {
                continue;
            }

            FrameAttempt searched = search_closely(frame, count, coef1, coef2, scale, history);
            if (searched.error < best.error) {
                best = searched;
                best_predictor = predictor;
            }
        }
    }

    out[0] = (uint8_t)(best_predictor << NIBBLE_BITS | (best.scale & NIBBLE_MASK));
    for (size_t i = 0; i < DSP_ADPCM_SAMPLES_PER_FRAME; i += 2) {
        int64_t high = i < count ? best.residuals[i] : 0;
        int64_t low = i + 1 < count ? best.residuals[i + 1] : 0;
        out[RESIDUAL_BYTE_0 + i / 2] = (uint8_t)((high & NIBBLE_MASK) << NIBBLE_BITS | (low & NIBBLE_MASK));
    }

    return best.history;
}

static void encode_frames(const int16_t *samples, size_t sample_count,
                          const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT], DspAdpcmHistory *history,
                          bool closely, uint8_t *out)
{
    int64_t frame[DSP_ADPCM_SAMPLES_PER_FRAME];

    for (size_t start = 0; start < sample_count; start += DSP_ADPCM_SAMPLES_PER_FRAME) {
        size_t count = min_size(sample_count - start, DSP_ADPCM_SAMPLES_PER_FRAME);
        for (size_t i = 0; i < count; i++) {
            frame[i] = samples[start + i];
        }

        *history = encode_frame(frame, count, coefficients, *history, closely, out);
        out += DSP_ADPCM_FRAME_SIZE;
    }
}

void dsp_adpcm_encode(const int16_t *samples, size_t sample_count,
                      const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT], DspAdpcmHistory *history,
                      uint8_t *out)
{
    encode_frames(samples, sample_count, coefficients, history, false, out);
}

void dsp_adpcm_encode_closely(const int16_t *samples, size_t sample_count,
                              const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT],
                              DspAdpcmHistory *history, uint8_t *out)
{
    encode_frames(samples, sample_count, coefficients, history, true, out);
}
