#include "jaudio/jaudio_shared.h"
#include "common/integers.h"
#include "render/render.h"

#include <string.h>

#define FIXED_ONE 65536.0f
static const uint16_t DEFAULT_MIX[JAUDIO_MIX_LINES] = {0x0150, 0x0210, 0x0352, 0x0412, 0x0000, 0x0000};
#define LEVEL_TO_OUTPUT   8.0f
#define RATIO_16_ONE      65536.0f
#define VOLUME_STEP_SHIFT 16
#define BUS_FRONT_LEFT    1
#define BUS_FRONT_RIGHT   2

void jaudio_track_reset(JaudioTrack *track)
{
    memset(track, 0, sizeof(*track));
    track->volume = 1.0f;
    track->pan = 0.5f;
    track->vibrato_rate = 1.0f;
    track->tremolo_rate = 1.0f;
    track->iir_cutoff = -1;
    memcpy(track->mix, DEFAULT_MIX, sizeof(DEFAULT_MIX));
}

void jaudio_track_set(JaudioTrack *track, JaudioTrackParameter parameter, int line, int value)
{
    float fixed = (float)value / FIXED_ONE;
    switch (parameter) {
        case JAUDIO_VOLUME:
            track->volume = fixed;
            break;

        case JAUDIO_PITCH:
            track->pitch = fixed;
            break;

        case JAUDIO_PAN:
            track->pan = fixed;
            break;

        case JAUDIO_FX_MIX:
            track->fx_mix = fixed;
            break;

        case JAUDIO_DOLBY:
            track->dolby = fixed;
            break;

        case JAUDIO_DIST_FILTER:
            track->dist_filter = fixed;
            break;

        case JAUDIO_VIBRATO_DEPTH:
            track->vibrato_depth = fixed;
            break;

        case JAUDIO_VIBRATO_RATE:
            track->vibrato_rate = fixed;
            break;

        case JAUDIO_VIBRATO_DELAY:
            track->vibrato_delay = value < 0 ? 0 : value;
            break;

        case JAUDIO_TREMOLO_DEPTH:
            track->tremolo_depth = fixed;
            break;

        case JAUDIO_TREMOLO_RATE:
            track->tremolo_rate = fixed;
            break;

        case JAUDIO_TREMOLO_DELAY:
            track->tremolo_delay = value < 0 ? 0 : value;
            break;

        case JAUDIO_IIR_CUTOFF:
            track->iir_cutoff = value;
            break;

        case JAUDIO_MIX:
            if (line >= 0 && line < JAUDIO_MIX_LINES) {
                track->mix[line] = (uint16_t)value;
            }

            break;

        default:
            break;
    }
}

static int64_t ramp_into(int dsp, float scale, const float *samples, const int64_t *whole, int count, int64_t start,
                         int64_t step, float *out)
{
    int64_t volume = start;
    if (volume == 0 && step == 0) {
        return volume;
    }

    if (dsp) {
        for (int i = 0; i < count; i++) {
            int64_t product = shift_right_bounded(volume, VOLUME_STEP_SHIFT) * whole[i];
            float mixed = (float)shift_right_bounded(product, VOLUME_STEP_SHIFT);
            out[2 * i] += mixed * scale;
            volume += step;
        }

        return volume;
    }

    for (int i = 0; i < count; i++) {
        float mixed = (float)volume / (RATIO_16_ONE * RATIO_16_ONE) * samples[i];
        out[2 * i] += mixed * scale;
        volume += step;
    }

    return volume;
}

int64_t jaudio_ramp_side(int dsp, float scale, const float *samples, const int64_t *whole, int count, int current,
                         int delta, float *out)
{
    int64_t step = delta * (int64_t)RATIO_16_ONE / count;
    return ramp_into(dsp, scale, samples, whole, count, current * (int64_t)RATIO_16_ONE, step, out);
}

void jaudio_whole_samples(int dsp, const float *samples, int count, int64_t *whole)
{
    for (int i = 0; dsp && i < count; i++) {
        whole[i] = (int64_t)samples[i];
    }
}

void jaudio_mix_lines(JaudioLine lines[JAUDIO_MIX_LINES], int dsp, float scale, const float *samples, int count,
                      float *out)
{
    int64_t whole[RENDER_MAX_FRAME_SAMPLES];
    jaudio_whole_samples(dsp, samples, count, whole);
    for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
        JaudioLine *mixed = &lines[line];
        float *side = mixed->bus == BUS_FRONT_LEFT ? out : mixed->bus == BUS_FRONT_RIGHT ? out + 1 : NULL;
        if (side == NULL) {
            continue;
        }

        int delta = (int16_t)(mixed->target - mixed->current);
        int64_t end = jaudio_ramp_side(dsp, scale, samples, whole, count, mixed->current, delta, side);
        mixed->current = (uint16_t)shift_right_bounded(end, VOLUME_STEP_SHIFT);
    }
}

float jaudio_output_scale(float scale, float output_gain)
{
    return (float)(uint16_t)(scale * output_gain) * LEVEL_TO_OUTPUT;
}
