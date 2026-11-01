// The voices of JAudio2, see jaudio_voice.h.
//
// The library keeps its values in single precision and the DSP its volumes in 16 bits, and so does this. The
// sines of the mix lines and of the vibrato come from tables in the game. Here they use the platform math
// library, which can differ in the last bits.

#include "jaudio/jaudio_voice.h"

#include "jaudio/jaudio_tables.h"
#include "common/integers.h"
#include "render/render.h"

#include <math.h>
#include <string.h>

#define PI 3.14159265358979323846

#define FIXED_ONE 65536.0f
static const uint16_t DEFAULT_MIX[JAUDIO_MIX_LINES] = {0x0150, 0x0210, 0x0352, 0x0412, 0x0000, 0x0000};
#define LINE_BUS_SHIFT    8
#define LINE_PART_SHIFT   4
#define LINE_PART_MASK    0xF
#define PART_PAN          1
#define PART_FX_MIX       2
#define PART_DOLBY        3
#define PART_INVERTED     4
#define PART_INVERSE_PAN  5
#define PART_INVERSE_FX   6
#define PART_INVERSE_BACK 7

#define BACK_CURVE_SCALE  0.34776f
#define BACK_CURVE_OFFSET 0.32612f

#define BUS_FRONT_LEFT  1
#define BUS_FRONT_RIGHT 2
#define BUS_BACK_LEFT   8
#define BUS_STEREO_BACK 11

#define CHANNEL_LEVEL   0x2EE0
#define LEVEL_TO_OUTPUT 8.0f

#define AUTO_MIXER_STEPS 127.5f
#define AUTO_MIXER_LAST  0x7F
#define AUTO_MIXER_SHIFT 15

#define DSP_PITCH_ONE     4096.0f
#define DSP_PITCH_MAX     0x7FFF
#define DSP_PITCH_TO_16   4
#define RATIO_16_ONE      65536.0f
#define VOLUME_STEP_SHIFT 16

#define LFO_STEPS_PER_CYCLE  72.0f
#define SEMITONES_PER_OCTAVE 12.0f

//
// Tracks
//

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

//
// Voices
//

void jaudio_voice_start(JaudioVoice *voice, const JaudioNote *note, const JaudioTrack *track)
{
    memset(voice, 0, sizeof(*voice));
    voice->note = *note;
    memcpy(voice->mix, track->mix, sizeof(voice->mix));
    voice->vibrato.delay = (uint32_t)track->vibrato_delay;
    voice->tremolo.delay = (uint32_t)track->tremolo_delay;
    for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
        int bus = voice->mix[line] >> LINE_BUS_SHIFT;
        voice->lines[line].bus = bus == BUS_BACK_LEFT ? BUS_STEREO_BACK : bus;
    }
}

void jaudio_voice_set_oscillators(JaudioVoice *voice, const TableOscillatorData *oscillators, int count,
                                  uint16_t direct_release, uint16_t stop_release)
{
    for (int i = 0; i < JAUDIO_OSCILLATORS; i++) {
        table_envelope_start(&voice->oscillators[i], i < count ? &oscillators[i] : NULL);
        voice->oscillators[i].stop_release = stop_release;
    }

    voice->oscillators[0].direct_release = direct_release;
    voice->has_oscillators = count > 0;
}

void jaudio_voice_release(JaudioVoice *voice, const JaudioTrack *track, uint16_t direct_release)
{
    if (!voice->detached) {
        voice->released_track = *track;
        voice->detached = 1;
    }

    if (!voice->has_oscillators) {
        return;
    }

    if (direct_release != 0) {
        voice->oscillators[0].direct_release = direct_release;
    }

    for (int i = 0; i < JAUDIO_OSCILLATORS; i++) {
        table_envelope_release(&voice->oscillators[i]);
    }
}

const JaudioTrack *jaudio_voice_track(const JaudioVoice *voice, const JaudioTrack *track)
{
    return voice->detached ? &voice->released_track : track;
}

static void default_effects(float effects[TABLE_TARGETS])
{
    static const float DEFAULTS[TABLE_TARGETS] = {1.0f, 1.0f, 0.5f, 0.0f, 0.0f, 1.0f, 1.0f};
    memcpy(effects, DEFAULTS, sizeof(DEFAULTS));
}

static void apply_oscillator(const TableEnvelope *oscillator, float effects[TABLE_TARGETS])
{
    float value = table_envelope_value(oscillator);
    int target = oscillator->data.target;
    switch (target) {
        case TABLE_TARGET_VOLUME:
        case TABLE_TARGET_PITCH:
        case TABLE_TARGET_VIBRATO:
        case TABLE_TARGET_TREMOLO:
            effects[target] *= value;
            break;

        case TABLE_TARGET_PAN:
            effects[target] += value - 0.5f;
            break;

        case TABLE_TARGET_FX_MIX:
        case TABLE_TARGET_DOLBY:
            effects[target] += value;
            break;

        default:
            break;
    }
}

static void lfo_advance(JaudioLfo *lfo, float steps, float rate)
{
    if (lfo->delay > 0) {
        lfo->delay--;
        return;
    }

    lfo->phase += steps * ((1.0f / LFO_STEPS_PER_CYCLE) * rate);
    if (lfo->phase >= 1.0f) {
        lfo->phase -= 1.0f;
    }
}

static float lfo_value(const JaudioLfo *lfo, float depth)
{
    if (lfo->delay > 0 || depth == 0.0f) {
        return 0.0f;
    }

    return depth * (float)sin(2.0 * PI * (double)lfo->phase);
}

static float clamp01(float value)
{
    return !(value > 0.0f) ? 0.0f : value > 1.0f ? 1.0f : value;
}

static float sine_quarter(float share)
{
    return (float)sin((double)share * PI / 2.0);
}

static float part_share(int part, float pan, float fx_mix, float dolby)
{
    switch (part) {
        case PART_PAN:
            return pan;
        case PART_FX_MIX:
            return fx_mix;
        case PART_DOLBY:
            return dolby;
        case PART_INVERSE_PAN:
            return 1.0f - pan;
        case PART_INVERSE_FX:
            return 1.0f - fx_mix;
        case PART_INVERSE_BACK:
            return 1.0f - dolby;
        default:
            return 1.0f;
    }
}

static void line_factors(uint16_t mix, float pan, float fx_mix, float dolby, float factors[2])
{
    int first = (mix >> LINE_PART_SHIFT) & LINE_PART_MASK;
    int second = mix & LINE_PART_MASK;
    factors[0] = factors[1] = 1.0f;
    if (first != 0) {
        float share = part_share(first, pan, fx_mix, dolby);
        int linear = first == PART_FX_MIX || first == PART_INVERSE_FX;
        factors[0] = linear ? share : sine_quarter(share);
    }

    if (second != 0) {
        float share = part_share(second, pan, fx_mix, dolby);
        if (second == PART_DOLBY || second == PART_INVERSE_BACK) {
            factors[1] = sine_quarter(share * BACK_CURVE_SCALE + BACK_CURVE_OFFSET);
        } else if (second == PART_FX_MIX || second == PART_INVERSE_FX) {
            factors[1] = share;
        } else {
            factors[1] = sine_quarter(share);
        }
    }
}

static int line_volume(uint16_t mix, float volume, const float factors[2])
{
    if (((mix >> LINE_PART_SHIFT) & LINE_PART_MASK) != 0) {
        volume *= factors[0];
    }

    if ((mix & LINE_PART_MASK) != 0) {
        volume *= factors[1];
    }

    return (int)(uint16_t)(clamp01(volume) * (float)CHANNEL_LEVEL);
}

static void set_volumes(JaudioVoice *voice, float volume, float pan, float fx_mix, float dolby)
{
    if (voice->mix[0] == JAUDIO_AUTO_MIXER) {
        voice->auto_target = (int)(uint16_t)(clamp01(volume) * (float)CHANNEL_LEVEL);
        voice->auto_pan = (int)(uint8_t)(pan * AUTO_MIXER_STEPS);
        voice->auto_dolby = (int)(uint8_t)(dolby * AUTO_MIXER_STEPS);
        if (!voice->started) {
            voice->auto_current = 0;
        }

        return;
    }

    const float parts[3] = {pan, fx_mix, dolby};
    if (!voice->has_factors || memcmp(parts, voice->factors_for, sizeof(parts)) != 0) {
        for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
            line_factors(voice->mix[line], pan, fx_mix, dolby, voice->factors[line]);
        }

        memcpy(voice->factors_for, parts, sizeof(parts));
        voice->has_factors = 1;
    }

    for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
        JaudioLine *mixed = &voice->lines[line];
        mixed->target = mixed->bus == 0 ? 0 : line_volume(voice->mix[line], volume, voice->factors[line]);
        if (!voice->started) {
            mixed->current = mixed->target;
        }
    }
}

static uint32_t pitch_ratio(const JaudioSystem *system, float pitch)
{
    float scaled = pitch * DSP_PITCH_ONE;
    if (!(scaled > 0.0f)) {
        return 0;
    }

    if (scaled >= (float)DSP_PITCH_MAX) {
        return (uint32_t)DSP_PITCH_MAX << DSP_PITCH_TO_16;
    }

    if (system->dsp) {
        return (uint32_t)(uint16_t)scaled << DSP_PITCH_TO_16;
    }

    return (uint32_t)(pitch * RATIO_16_ONE);
}

int jaudio_voice_update(JaudioVoice *voice, const JaudioTrack *track, const JaudioSystem *system, float pitch,
                        float semitones, float envelope, JaudioFrame *frame)
{
    float effects[TABLE_TARGETS];
    default_effects(effects);
    if (voice->started) {
        lfo_advance(&voice->vibrato, system->lfo_steps, track->vibrato_rate);
        lfo_advance(&voice->tremolo, system->lfo_steps, track->tremolo_rate);
    }

    for (int i = 0; voice->has_oscillators && i < JAUDIO_OSCILLATORS; i++) {
        TableEnvelope *oscillator = &voice->oscillators[i];
        if (!oscillator->valid) {
            continue;
        }

        if (voice->started) {
            table_envelope_advance(oscillator, system->oscillator_ticks);
        } else {
            table_envelope_update(oscillator);
        }

        apply_oscillator(oscillator, effects);
        if (i == 0 && table_envelope_stopped(oscillator)) {
            return 0;
        }
    }

    if (!voice->has_oscillators) {
        effects[TABLE_TARGET_VOLUME] *= envelope;
    }

    float tremolo = lfo_value(&voice->tremolo, track->tremolo_depth);
    float volume = track->volume * effects[TABLE_TARGET_VOLUME] * voice->note.volume *
                   (effects[TABLE_TARGET_TREMOLO] * tremolo + 1.0f);
    float pan = 0.5f + (track->pan - 0.5f) + (effects[TABLE_TARGET_PAN] - 0.5f) + (voice->note.pan - 0.5f);
    float fx_mix = track->fx_mix + effects[TABLE_TARGET_FX_MIX] + voice->note.fx_mix;
    float dolby = 0.0f;
    set_volumes(voice, !(volume > 0.0f) ? 0.0f : volume, clamp01(pan), clamp01(fx_mix), dolby);

    float vibrato = lfo_value(&voice->vibrato, track->vibrato_depth);
    float exponent =
        track->pitch + semitones / SEMITONES_PER_OCTAVE + effects[TABLE_TARGET_VIBRATO] * vibrato;
    frame->ratio = pitch_ratio(system, effects[TABLE_TARGET_PITCH] * jaudio_pow2(exponent) * pitch);
    voice->started = 1;
    return 1;
}

//
// Mixing
//

static int32_t ramp_into(int dsp, float scale, const float *samples, const int64_t *whole, int count,
                         int32_t start, int32_t step, float *out)
{
    int32_t volume = start;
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

static int32_t ramp_side(int dsp, float scale, const float *samples, const int64_t *whole, int count,
                         int current, int delta, float *out)
{
    int32_t step = delta * (int32_t)RATIO_16_ONE / count;
    return ramp_into(dsp, scale, samples, whole, count, current * (int32_t)RATIO_16_ONE, step, out);
}

static void whole_samples(int dsp, const float *samples, int count, int64_t *whole)
{
    for (int i = 0; dsp && i < count; i++) {
        whole[i] = (int64_t)samples[i];
    }
}

static void mix_auto(JaudioVoice *voice, const JaudioSystem *system, const float *samples, int count,
                     float *out)
{
    int64_t whole[RENDER_MAX_FRAME_SAMPLES];
    whole_samples(system->dsp, samples, count, whole);
    const int16_t *sine = jaudio_tables()->sine;
    int pan = voice->auto_pan & AUTO_MIXER_LAST;
    int front = sine[(voice->auto_dolby & AUTO_MIXER_LAST) ^ AUTO_MIXER_LAST];
    int sides[2] = {sine[pan ^ AUTO_MIXER_LAST], sine[pan]};
    int delta = (int16_t)(voice->auto_target - voice->auto_current);
    for (int side = 0; side < 2; side++) {
        int quadrant = (int16_t)((sides[side] * front) >> AUTO_MIXER_SHIFT);
        int step = (int16_t)shift_right_bounded((int64_t)quadrant * delta, AUTO_MIXER_SHIFT);
        int volume = (int16_t)((quadrant * voice->auto_current) >> AUTO_MIXER_SHIFT);
        ramp_side(system->dsp, system->output_scale, samples, whole, count, volume, step, out + side);
    }

    voice->auto_current = voice->auto_target;
}

void jaudio_voice_mix(JaudioVoice *voice, const JaudioSystem *system, const float *samples, int count,
                      float *out)
{
    if (voice->mix[0] == JAUDIO_AUTO_MIXER) {
        mix_auto(voice, system, samples, count, out);
        return;
    }

    jaudio_mix_lines(voice->lines, system->dsp, system->output_scale, samples, count, out);
}

void jaudio_mix_lines(JaudioLine lines[JAUDIO_MIX_LINES], int dsp, float scale, const float *samples,
                      int count, float *out)
{
    int64_t whole[RENDER_MAX_FRAME_SAMPLES];
    whole_samples(dsp, samples, count, whole);
    for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
        JaudioLine *mixed = &lines[line];
        float *side = mixed->bus == BUS_FRONT_LEFT ? out : mixed->bus == BUS_FRONT_RIGHT ? out + 1 : NULL;
        if (side == NULL) {
            continue;
        }

        int delta = (int16_t)(mixed->target - mixed->current);
        int32_t end = ramp_side(dsp, scale, samples, whole, count, mixed->current, delta, side);
        mixed->current = (int)shift_right_bounded(end, VOLUME_STEP_SHIFT);
    }
}

float jaudio_output_scale(float scale, float output_gain)
{
    return (float)(uint16_t)(scale * output_gain) * LEVEL_TO_OUTPUT;
}

float jaudio_pow2(float x)
{
    static const float SHIFTS[2] = {0.0f, 0.5f};
    static const float SCALES[2] = {1.0f, 0.70710677f};
    static const float SERIES[6] = {0.6931472f,   0.24022661f,   0.055502914f,
                                    0.009625022f, 0.0013131053f, 1.8300806e-4f};
    // Beyond the exponents of a float
    if (!(x > -126.0f)) {
        return 0.0f;
    }

    if (x >= 128.0f) {
        return INFINITY;
    }

    int exponent = x >= 0.0f ? (int)(x - 0.5f) : (int)(x + 0.5f);
    float fraction = x - (float)exponent;
    int below = fraction < 0.0f;
    float t = fraction + SHIFTS[below];
    float series =
        t *
        (t * (t * (t * (t * (t * SERIES[5] + SERIES[4]) + SERIES[3]) + SERIES[2]) + SERIES[1]) + SERIES[0]);
    return ldexpf(1.0f, exponent) * (0.75f * SCALES[below] + ((0.25f + series) * SCALES[below]));
}
