#include "render/voice_input.h"
#include "jaudio/jaudio2_tables.h"
#include "common/integers.h"
#include "common/filter_math.h"
#include "render/src_tables.h"

#include <string.h>

#define SRC_PHASE_BITS  7
#define SRC_PHASES      (1 << SRC_PHASE_BITS)
#define SRC_PHASE_SHIFT (RATIO_FRACTION_BITS - SRC_PHASE_BITS)
#define SRC_FILTERS     3
#define SRC_SETS        (SRC_FILTERS + 2)

#define SRC_8_KHZ        0
#define SRC_12_KHZ       1
#define SRC_16_KHZ       2
#define SRC_LINEAR       3
#define SRC_NONE         4
#define SRC_8_KHZ_ABOVE  (4.0f / 3.0f)
#define SRC_12_KHZ_ABOVE 1.0f

#define SRC_BEFORE 1
#define SRC_AFTER  2

typedef const float (*SrcTaps)[SRC_TAPS];

#define FRAME_READS_MAX (RENDER_MAX_FRAME_SAMPLES * 8)

#define SINC_ZERO_CROSSINGS 16
#define SINC_PASSBAND       (31.0f / 32.0f)
#define SINC_STEPS          512
#define SINC_TABLE_SIZE     (SINC_ZERO_CROSSINGS * SINC_STEPS + 2)

#define SINC_RATIO_LIMIT 8

_Static_assert((SINC_REACH - 1) * 31 >= SINC_ZERO_CROSSINGS * SINC_RATIO_LIMIT * 32,
               "SINC_REACH holds every sample the sinc filter needs at SINC_RATIO_LIMIT");

static float src_coefficients[SRC_SETS][SRC_PHASES][SRC_TAPS];
static float dsp_src_coefficients[DSP_SRC_FILTERS][SRC_PHASES][SRC_TAPS];
static float sinc_table[SINC_TABLE_SIZE];

#define JAUDIO_PHASE_SHIFT (RATIO_FRACTION_BITS - 6)
#define JAUDIO_NEAREST     (4u << RATIO_FRACTION_BITS)

#define JAUDIO_TAPS_SHIFT 15
#define JAUDIO_SAMPLE_MIN (-32768)
#define JAUDIO_SAMPLE_MAX 32767

static const double src_cutoffs[SRC_FILTERS] = {0.5, 0.8, 1.0};
#define DSP_SRC_ONE 32768.0f

_Static_assert(DSP_SRC_FILTERS == SRC_FILTERS && DSP_SRC_PHASES == SRC_PHASES && DSP_SRC_TAPS == SRC_TAPS,
               "DSP_SRC_TABLES has as many filters, phases and taps as the designed filters");

static void build_resampling_tables(void)
{
    for (int set = 0; set < SRC_FILTERS; set++) {
        double cutoff = src_cutoffs[set];
        for (int phase = 0; phase < SRC_PHASES; phase++) {
            double fraction = (double)phase / SRC_PHASES;
            double taps[SRC_TAPS];
            double sum = 0;
            for (int tap = 0; tap < SRC_TAPS; tap++) {
                double x = tap - 1 - fraction;
                taps[tap] = cutoff * normalized_sinc(cutoff * x) * blackman_window(x, SRC_TAPS);
                sum += taps[tap];
            }

            for (int tap = 0; tap < SRC_TAPS; tap++) {
                src_coefficients[set][phase][tap] = (float)(taps[tap] / sum);
            }
        }
    }

    // The filters of the DSPs whose own are known
    for (int set = 0; set < DSP_SRC_FILTERS; set++) {
        for (int phase = 0; phase < SRC_PHASES; phase++) {
            for (int tap = 0; tap < SRC_TAPS; tap++) {
                dsp_src_coefficients[set][phase][tap] = (float)DSP_SRC_TABLES[set][phase][tap] / DSP_SRC_ONE;
            }
        }
    }

    for (int phase = 0; phase < SRC_PHASES; phase++) {
        float fraction = (float)phase / SRC_PHASES;
        src_coefficients[SRC_LINEAR][phase][SRC_BEFORE] = 1.0f - fraction;
        src_coefficients[SRC_LINEAR][phase][SRC_AFTER] = fraction;
        src_coefficients[SRC_NONE][phase][SRC_BEFORE] = 1.0f;
    }
}

static void build_sinc_table(void)
{
    for (int step = 0; step < SINC_TABLE_SIZE; step++) {
        double x = (double)step / SINC_STEPS;
        sinc_table[step] = (float)(normalized_sinc(x) * blackman_window(x, 2 * SINC_ZERO_CROSSINGS));
    }
}

void voice_input_build_tables(void)
{
    build_resampling_tables();
    build_sinc_table();
}

int voice_input_filter_set(RenderInterpolation interpolation, float ratio)
{
    if (interpolation == RENDER_LINEAR) {
        return SRC_LINEAR;
    }

    if (interpolation == RENDER_NO_INTERPOLATION) {
        return SRC_NONE;
    }

    return ratio > SRC_8_KHZ_ABOVE ? SRC_8_KHZ : ratio > SRC_12_KHZ_ABOVE ? SRC_12_KHZ : SRC_16_KHZ;
}

static SrcTaps filter_taps(const RenderSystem *system, int set)
{
    if (system->known_resampling_filters && set < DSP_SRC_FILTERS) {
        return dsp_src_coefficients[set];
    }

    return src_coefficients[set];
}

static void source_read(VoiceInput *source, const RenderWave *wave, float *buffer, uint32_t count)
{
    uint32_t done = 0;
    while (done < count && !source->finished) {
        uint32_t remaining = wave->length - source->next;
        uint32_t run = count - done < remaining ? count - done : remaining;
        const int16_t *samples = wave->samples + source->next;
        for (uint32_t i = 0; i < run; i++) {
            buffer[done + i] = (float)samples[i];
        }

        done += run;
        source->next += run;
        if (source->next == wave->length) {
            source->next = wave->loop_start;
            source->finished = !wave->loops;
        }
    }

    source->silence_read += count - done;
    for (; done < count; done++) {
        buffer[done] = 0.0f;
    }
}

static void source_skip(VoiceInput *source, const RenderWave *wave, uint32_t count)
{
    if (source->finished) {
        source->silence_read += count;
        return;
    }

    uint64_t position = (uint64_t)source->next + count;
    if (position < wave->length) {
        source->next = (uint32_t)position;
    } else if (wave->loops) {
        uint32_t loop_length = wave->length - wave->loop_start;
        source->next = wave->loop_start + (uint32_t)((position - wave->length) % loop_length);
    } else {
        source->next = wave->loop_start;
        source->finished = 1;
    }
}

void voice_input_start(VoiceInput *source, const RenderWave *wave, const RenderSystem *system)
{
    source->finished = wave->length == 0;
    if (system->sinc_resampling) {
        source_read(source, wave, source->window + SINC_REACH, SINC_REACH);
    }
}

int voice_input_done(const VoiceInput *source, const RenderSystem *system)
{
    if (!system->sinc_resampling) {
        return source->finished;
    }

    return source->finished && source->silence_read >= SINC_SPAN;
}

static void resample_by_sample(VoiceInput *source, const RenderWave *wave, SrcTaps coefficients,
                               uint32_t ratio, int samples, float *out)
{
    float *history = source->history;
    for (int i = 0; i < samples; i++) {
        const float *taps = coefficients[source->fraction >> SRC_PHASE_SHIFT];
        out[i] = taps[0] * history[0] + taps[1] * history[1] + taps[2] * history[2] + taps[3] * history[3];

        uint32_t position = source->fraction + ratio;
        uint32_t reads = position >> RATIO_FRACTION_BITS;
        source->fraction = position & (RATIO_ONE - 1);
        if (reads >= SRC_TAPS) {
            source_skip(source, wave, reads - SRC_TAPS);
            source_read(source, wave, history, SRC_TAPS);
        } else if (reads > 0) {
            memmove(history, history + reads, (SRC_TAPS - reads) * sizeof(float));
            source_read(source, wave, history + SRC_TAPS - reads, reads);
        }
    }
}

static void resample_frame(VoiceInput *source, const RenderWave *wave, SrcTaps coefficients, uint32_t ratio,
                           int samples, float *out)
{
    uint64_t end = source->fraction + (uint64_t)ratio * (uint32_t)samples;
    uint32_t reads = (uint32_t)(end >> RATIO_FRACTION_BITS);
    if (reads > FRAME_READS_MAX) {
        resample_by_sample(source, wave, coefficients, ratio, samples, out);
        return;
    }

    float input[SRC_TAPS + FRAME_READS_MAX];
    memcpy(input, source->history, sizeof(source->history));
    source_read(source, wave, input + SRC_TAPS, reads);

    for (uint32_t i = 0; i < (uint32_t)samples; i++) {
        uint32_t position = source->fraction + i * ratio;
        const float *window = input + (position >> RATIO_FRACTION_BITS);
        const float *taps = coefficients[(position & (RATIO_ONE - 1)) >> SRC_PHASE_SHIFT];
        out[i] = taps[0] * window[0] + taps[1] * window[1] + taps[2] * window[2] + taps[3] * window[3];
    }

    memcpy(source->history, input + reads, sizeof(source->history));
    source->fraction = (uint32_t)end & (RATIO_ONE - 1);
}

static float sinc_cutoff(uint32_t ratio)
{
    float speed = (float)ratio / (float)RATIO_ONE;
    if (speed < 1.0f) {
        speed = 1.0f;
    } else if (speed > (float)SINC_RATIO_LIMIT) {
        speed = (float)SINC_RATIO_LIMIT;
    }

    return SINC_PASSBAND / speed;
}

static int sinc_reach(float cutoff)
{
    int reach = (int)((float)SINC_ZERO_CROSSINGS / cutoff) + 1;
    return reach < SINC_REACH - 1 ? reach : SINC_REACH - 1;
}

static float sinc_at(float distance)
{
    float position = (distance < 0 ? -distance : distance) * SINC_STEPS;
    int step = (int)position;
    if (step + 1 >= SINC_TABLE_SIZE) {
        return 0.0f;
    }

    float fraction = position - (float)step;
    return sinc_table[step] + (sinc_table[step + 1] - sinc_table[step]) * fraction;
}

static float sinc_sample(const float *place, float fraction, float cutoff, int reach)
{
    float sum = 0.0f;
    float weights = 0.0f;
    for (int offset = 1 - reach; offset <= reach; offset++) {
        float weight = sinc_at(((float)offset - fraction) * cutoff);
        sum += weight * place[offset];
        weights += weight;
    }

    return weights != 0.0f ? sum / weights : 0.0f;
}

static void resample_sinc_by_sample(VoiceInput *source, const RenderWave *wave, uint32_t ratio, int samples,
                                    float *out)
{
    float cutoff = sinc_cutoff(ratio);
    int reach = sinc_reach(cutoff);
    float *window = source->window;
    for (int i = 0; i < samples; i++) {
        float fraction = (float)source->fraction / (float)RATIO_ONE;
        out[i] = sinc_sample(window + SINC_REACH, fraction, cutoff, reach);

        uint32_t position = source->fraction + ratio;
        uint32_t reads = position >> RATIO_FRACTION_BITS;
        source->fraction = position & (RATIO_ONE - 1);
        if (reads >= SINC_SPAN) {
            source_skip(source, wave, reads - SINC_SPAN);
            source_read(source, wave, window, SINC_SPAN);
        } else if (reads > 0) {
            memmove(window, window + reads, (SINC_SPAN - reads) * sizeof(float));
            source_read(source, wave, window + SINC_SPAN - reads, reads);
        }
    }
}

static void resample_sinc(VoiceInput *source, const RenderWave *wave, uint32_t ratio, int samples, float *out)
{
    uint64_t end = source->fraction + (uint64_t)ratio * (uint32_t)samples;
    uint32_t reads = (uint32_t)(end >> RATIO_FRACTION_BITS);
    if (reads > FRAME_READS_MAX) {
        resample_sinc_by_sample(source, wave, ratio, samples, out);
        return;
    }

    float input[SINC_SPAN + FRAME_READS_MAX];
    memcpy(input, source->window, sizeof(source->window));
    source_read(source, wave, input + SINC_SPAN, reads);

    const float *place = input + SINC_REACH;
    if (ratio == RATIO_ONE && source->fraction == 0) {
        memcpy(out, place, (size_t)samples * sizeof(float));
    } else {
        float cutoff = sinc_cutoff(ratio);
        int reach = sinc_reach(cutoff);
        for (uint32_t i = 0; i < (uint32_t)samples; i++) {
            uint64_t position = source->fraction + (uint64_t)i * ratio;
            float fraction = (float)(position & (RATIO_ONE - 1)) / (float)RATIO_ONE;
            out[i] = sinc_sample(place + (position >> RATIO_FRACTION_BITS), fraction, cutoff, reach);
        }
    }

    memcpy(source->window, input + reads, sizeof(source->window));
    source->fraction = (uint32_t)end & (RATIO_ONE - 1);
}

static void resample_jaudio(VoiceInput *source, const RenderWave *wave, uint32_t ratio, int samples,
                            float *out)
{
    uint64_t end = source->fraction + (uint64_t)ratio * (uint32_t)samples;
    uint32_t reads = (uint32_t)(end >> RATIO_FRACTION_BITS);
    if (reads > FRAME_READS_MAX) {
        reads = FRAME_READS_MAX;
    }

    float input[SRC_TAPS + FRAME_READS_MAX];
    memcpy(input, source->history, sizeof(source->history));
    source_read(source, wave, input + SRC_TAPS, reads);

    const uint32_t count = SRC_TAPS + reads;
    if (ratio >= JAUDIO_NEAREST) {
        for (uint32_t i = 0; i < (uint32_t)samples; i++) {
            uint64_t position = source->fraction + (uint64_t)i * ratio;
            uint64_t place = (position + ratio) >> RATIO_FRACTION_BITS;
            out[i] = input[place < count ? place : count - 1];
        }
    } else {
        int64_t whole[SRC_TAPS + FRAME_READS_MAX];
        for (uint32_t i = 0; i < count; i++) {
            whole[i] = (int64_t)input[i];
        }

        const int16_t (*filter)[SRC_TAPS] = jaudio2_tables()->resampling;
        for (uint32_t i = 0; i < (uint32_t)samples; i++) {
            uint64_t position = source->fraction + (uint64_t)i * ratio;
            const int64_t *window = whole + (position >> RATIO_FRACTION_BITS);
            const int16_t *taps = filter[(position & (RATIO_ONE - 1)) >> JAUDIO_PHASE_SHIFT];
            int64_t sum = 0;
            for (int tap = 0; tap < SRC_TAPS; tap++) {
                sum += (int64_t)taps[tap] * window[tap];
            }

            int64_t sample = shift_right_bounded(sum, JAUDIO_TAPS_SHIFT);
            sample = sample < JAUDIO_SAMPLE_MIN   ? JAUDIO_SAMPLE_MIN
                     : sample > JAUDIO_SAMPLE_MAX ? JAUDIO_SAMPLE_MAX
                                                  : sample;
            out[i] = (float)sample;
        }
    }

    memcpy(source->history, input + reads, sizeof(source->history));
    source->fraction = (uint32_t)end & (RATIO_ONE - 1);
}

void voice_input_resample(VoiceInput *source, const RenderWave *wave, const RenderSystem *system,
                          int filter_set, uint32_t ratio, int samples, float *out)
{
    if (system->sinc_resampling) {
        resample_sinc(source, wave, ratio, samples, out);
    } else if (system->jaudio) {
        resample_jaudio(source, wave, ratio, samples, out);
    } else {
        resample_frame(source, wave, filter_taps(system, filter_set), ratio, samples, out);
    }
}
