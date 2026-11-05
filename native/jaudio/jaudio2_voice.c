// JAudio2 stores library values in single precision and DSP volumes in 16 bits.
// Computed mix-line and vibrato sines can differ from the game's tables in the last bits.

#include "jaudio/jaudio2_voice.h"

#include "jaudio/jaudio2_tables.h"
#include "common/integers.h"
#include "render/render.h"

#include <math.h>
#include <string.h>

#define PI 3.14159265358979323846

#define LINE_BUS_SHIFT    8
#define LINE_PART_SHIFT   4
#define LINE_PART_MASK    0xF
#define PART_PAN          1
#define PART_FX_MIX       2
#define PART_DOLBY        3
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

#define AUTO_MIXER_STEPS 127.5f
#define AUTO_MIXER_LAST  0x7F
#define AUTO_MIXER_SHIFT 15

#define DSP_PITCH_ONE     4096.0f
#define DSP_PITCH_MAX     0x7FFF
#define DSP_PITCH_TO_16   4
#define RATIO_16_ONE      65536.0f

#define LFO_STEPS_PER_CYCLE  72.0f
#define SEMITONES_PER_OCTAVE 12.0f

//
// Voices
//

void jaudio2_voice_start(Jaudio2Voice *voice, const JaudioNote *note, const JaudioTrack *track)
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

void jaudio2_voice_set_oscillators(Jaudio2Voice *voice, const TableOscillatorData *oscillators, int count,
                                  uint16_t direct_release, uint16_t stop_release)
{
    for (int i = 0; i < JAUDIO_OSCILLATORS; i++) {
        jaudio2_oscillator_start(&voice->oscillators[i], i < count ? &oscillators[i] : NULL);
        voice->oscillators[i].stop_release = stop_release;
    }

    voice->oscillators[0].direct_release = direct_release;
    voice->has_oscillators = count > 0;
}

void jaudio2_voice_release(Jaudio2Voice *voice, const JaudioTrack *track, uint16_t direct_release)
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
        jaudio2_oscillator_release(&voice->oscillators[i]);
    }
}

const JaudioTrack *jaudio2_voice_track(const Jaudio2Voice *voice, const JaudioTrack *track)
{
    return voice->detached ? &voice->released_track : track;
}

static void default_effects(float effects[TABLE_TARGETS])
{
    static const float DEFAULTS[TABLE_TARGETS] = {1.0f, 1.0f, 0.5f, 0.0f, 0.0f, 1.0f, 1.0f};
    memcpy(effects, DEFAULTS, sizeof(DEFAULTS));
}

static void apply_oscillator(const Jaudio2Oscillator *oscillator, float effects[TABLE_TARGETS])
{
    float value = jaudio2_oscillator_value(oscillator);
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

static void lfo_advance(Jaudio2Lfo *lfo, float steps, float rate)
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

static float lfo_value(const Jaudio2Lfo *lfo, float depth)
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

static void set_volumes(Jaudio2Voice *voice, float volume, float pan, float fx_mix, float dolby)
{
    if (voice->mix[0] == JAUDIO2_AUTO_MIXER) {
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

static uint32_t pitch_ratio(const Jaudio2System *system, float pitch)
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

int jaudio2_voice_update(Jaudio2Voice *voice, const JaudioTrack *track, const Jaudio2System *system, float pitch,
                        float semitones, float envelope, JaudioFrame *frame)
{
    float effects[TABLE_TARGETS];
    default_effects(effects);
    if (voice->started) {
        lfo_advance(&voice->vibrato, system->lfo_steps, track->vibrato_rate);
        lfo_advance(&voice->tremolo, system->lfo_steps, track->tremolo_rate);
    }

    for (int i = 0; voice->has_oscillators && i < JAUDIO_OSCILLATORS; i++) {
        Jaudio2Oscillator *oscillator = &voice->oscillators[i];
        if (!oscillator->valid) {
            continue;
        }

        if (voice->started) {
            jaudio2_oscillator_advance(oscillator, system->oscillator_ticks);
        } else {
            jaudio2_oscillator_update(oscillator);
        }

        apply_oscillator(oscillator, effects);
        if (i == 0 && jaudio2_oscillator_stopped(oscillator)) {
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
    frame->ratio = pitch_ratio(system, effects[TABLE_TARGET_PITCH] * jaudio2_pow2(exponent) * pitch);
    voice->started = 1;
    return 1;
}

//
// Mixing
//

static void mix_auto(Jaudio2Voice *voice, const Jaudio2System *system, const float *samples, int count,
                     float *out)
{
    int64_t whole[RENDER_MAX_FRAME_SAMPLES];
    jaudio_whole_samples(system->dsp, samples, count, whole);
    const int16_t *sine = jaudio2_tables()->sine;
    int pan = voice->auto_pan & AUTO_MIXER_LAST;
    int front = sine[(voice->auto_dolby & AUTO_MIXER_LAST) ^ AUTO_MIXER_LAST];
    int sides[2] = {sine[pan ^ AUTO_MIXER_LAST], sine[pan]};
    int delta = (int16_t)(voice->auto_target - voice->auto_current);
    for (int side = 0; side < 2; side++) {
        int quadrant = (int16_t)((sides[side] * front) >> AUTO_MIXER_SHIFT);
        int step = (int16_t)shift_right_bounded((int64_t)quadrant * delta, AUTO_MIXER_SHIFT);
        int volume = (int16_t)((quadrant * voice->auto_current) >> AUTO_MIXER_SHIFT);
        jaudio_ramp_side(system->dsp, system->output_scale, samples, whole, count, volume, step, out + side);
    }

    voice->auto_current = voice->auto_target;
}

void jaudio2_voice_mix(Jaudio2Voice *voice, const Jaudio2System *system, const float *samples, int count,
                      float *out)
{
    if (voice->mix[0] == JAUDIO2_AUTO_MIXER) {
        mix_auto(voice, system, samples, count, out);
        return;
    }

    jaudio_mix_lines(voice->lines, system->dsp, system->output_scale, samples, count, out);
}

float jaudio2_pow2(float x)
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
