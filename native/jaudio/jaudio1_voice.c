#include "jaudio/jaudio1_voice.h"
#include "jaudio/jaudio1_tables.h"
#include <string.h>

#define FIXED_ONE 65536.0f
static const float DEFAULT_PAN_POWERS[JAUDIO1_PAN_POWERS] = {0.0f, 1.0f, 1.0f};
#define EVEN_PAN_POWER (1.0f / 3.0f)

#define LINE_BUS_SHIFT  8
#define LINE_PART_SHIFT 4
#define LINE_PART_MASK  0xF

#define PART_PAN          1
#define PART_FX_MIX       2
#define PART_DOLBY        3
#define PART_INVERSE_PAN  5
#define PART_INVERSE_FX   6
#define PART_INVERSE_BACK 7

enum { PAN, FX_MIX, DOLBY };
enum { FROM_NOTE, FROM_OSCILLATORS, FROM_TRACK };

#define TARGET_VOLUME 0
#define TARGET_PITCH  1
#define TARGET_PAN    2
#define TARGET_FX_MIX 3
#define TARGET_DOLBY  4

#define ROUTE_COPY        8
#define ROUTE_COPY_ATTACK 4
#define ROUTE_SLOT_MASK   3

#define DSP_PITCH_ONE   4096.0f
#define DSP_PITCH_MAX   0x7FFF
#define DSP_PITCH_TO_16 4
#define RATIO_16_ONE    65536.0f

//
// Tracks
//

void jaudio1_track_reset(Jaudio1Track *track)
{
    memset(track, 0, sizeof(*track));
    for (int i = 0; i < JAUDIO1_TRACK_OSCILLATORS; i++) {
        track->routes[i] = JAUDIO1_NO_ROUTE;
    }

    memcpy(track->pan_powers, DEFAULT_PAN_POWERS, sizeof(DEFAULT_PAN_POWERS));
}

void jaudio1_track_set(Jaudio1Track *track, Jaudio1TrackParameter parameter, int index, int value)
{
    switch (parameter) {
        case JAUDIO1_BEND:
            track->bend = (float)value / FIXED_ONE;
            break;

        case JAUDIO1_PAN_POWER:
            if (index >= 0 && index < JAUDIO1_PAN_POWERS) {
                track->pan_powers[index] = (float)(uint16_t)value;
            }

            break;

        case JAUDIO1_OSC_ROUTE:
            if (index >= 0 && index < JAUDIO1_TRACK_OSCILLATORS) {
                track->routes[index] = value & LINE_PART_MASK;
            }

            break;

        default:
            break;
    }
}

//
// Voices
//

static void reset_effects(Jaudio1Effects *effects)
{
    effects->volume = 1.0f;
    effects->pitch = 1.0f;
    effects->pans[PAN] = 0.5f;
    effects->pans[FX_MIX] = 0.0f;
    effects->pans[DOLBY] = 0.0f;
}

void jaudio1_voice_start(Jaudio1Voice *voice, const JaudioNote *note, const JaudioTrack *track,
                         const Jaudio1Track *track1, float base_pitch, int key)
{
    memset(voice, 0, sizeof(*voice));
    voice->note = *note;
    voice->base_pitch = base_pitch;
    voice->pitch = base_pitch * jaudio1_key_pitch(key);
    memcpy(voice->mix, track->mix, sizeof(voice->mix));
    for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
        voice->lines[line].bus = voice->mix[line] >> LINE_BUS_SHIFT;
    }

    const float *powers = track1->pan_powers;
    float sum = powers[0] + powers[1] + powers[2];
    for (int i = 0; i < JAUDIO1_PAN_POWERS; i++) {
        voice->pan_powers[i] = sum == 0.0f ? EVEN_PAN_POWER : powers[i] / sum;
    }

    for (int slot = 0; slot < JAUDIO1_SLOTS; slot++) {
        voice->track_slots[slot] = -1;
    }

    reset_effects(&voice->first);
}

static void apply(Jaudio1Effects *effects, int target, float value)
{
    switch (target) {
        case TARGET_VOLUME:
            effects->volume *= value;
            break;

        case TARGET_PITCH:
            effects->pitch *= value;
            break;

        case TARGET_PAN:
        case TARGET_FX_MIX:
        case TARGET_DOLBY:
            effects->pans[target - TARGET_PAN] = value;
            break;

        default:
            break;
    }
}

static void start_slot(Jaudio1Voice *voice, int slot, const TableOscillatorData *data,
                       const Jaudio1System *system)
{
    Jaudio1Oscillator *oscillator = &voice->slots[slot];
    uint16_t direct_release = oscillator->direct_release;
    jaudio1_oscillator_start(oscillator, data);
    oscillator->direct_release = direct_release;
    float value = jaudio1_oscillator_update(oscillator, system->updates);
    apply(&voice->first, data->target, value);
}

static void route(Jaudio1Voice *voice, Jaudio1Track *track1, const Jaudio1System *system)
{
    for (int i = 0; i < JAUDIO1_TRACK_OSCILLATORS; i++) {
        int routing = track1->routes[i];
        if (routing > ROUTE_COPY + ROUTE_SLOT_MASK) {
            continue;
        }

        int slot = routing & ROUTE_SLOT_MASK;
        const TableOscillatorData *played = voice->slots[slot].data;
        if (routing >= ROUTE_COPY_ATTACK && played != NULL) {
            const TablePoint *release = track1->oscillators[i].release;
            uint32_t release_count = track1->oscillators[i].release_count;
            track1->oscillators[i] = *played;
            if (routing < ROUTE_COPY) {
                track1->oscillators[i].release = release;
                track1->oscillators[i].release_count = release_count;
            }
        }

        voice->track_slots[slot] = i;
        start_slot(voice, slot, &track1->oscillators[i], system);
    }
}

void jaudio1_voice_set_oscillators(Jaudio1Voice *voice, const TableOscillatorData *oscillators, int count,
                                   uint16_t direct_release, Jaudio1Track *track1, const Jaudio1System *system)
{
    voice->slots[0].direct_release = direct_release;
    for (int i = 0; i < count && i < JAUDIO1_OWN_OSCILLATORS; i++) {
        voice->own[i] = oscillators[i];
        start_slot(voice, i, &voice->own[i], system);
    }

    route(voice, track1, system);
    voice->plays_note = 1;
    for (int slot = 0; slot < JAUDIO1_SLOTS; slot++) {
        voice->has_oscillators |= voice->slots[slot].data != NULL;
    }
}

void jaudio1_voice_continue(Jaudio1Voice *voice, int key, float volume)
{
    voice->pitch = voice->base_pitch * jaudio1_key_pitch(key);
    voice->note.volume = volume;
}

void jaudio1_voice_sweep(Jaudio1Voice *voice, int key, uint32_t updates)
{
    float target = voice->base_pitch * jaudio1_key_pitch(key);
    if (updates == 0) {
        voice->pitch = target;
    }

    voice->sweep_target = target;
    voice->sweep_updates = updates;
}

void jaudio1_voice_release(Jaudio1Voice *voice, uint16_t direct_release)
{
    if (direct_release != 0) {
        voice->slots[0].direct_release = direct_release;
    }

    for (int slot = 0; slot < JAUDIO1_SLOTS; slot++) {
        jaudio1_oscillator_release(&voice->slots[slot]);
    }
}

void jaudio1_voice_detach(Jaudio1Voice *voice, const JaudioTrack *track, const Jaudio1Track *track1)
{
    if (voice->detached) {
        return;
    }

    voice->kept_track = *track;
    voice->kept_track1 = *track1;
    voice->detached = 1;
    for (int i = 0; i < JAUDIO1_TRACK_OSCILLATORS; i++) {
        voice->kept[i] = track1->oscillators[i];
    }

    for (int slot = 0; slot < JAUDIO1_SLOTS; slot++) {
        int played = voice->track_slots[slot];
        if (played >= 0) {
            voice->slots[slot].data = &voice->kept[played];
        }
    }
}

//
// Updates
//

static float part_share(int part, const float pans[JAUDIO1_PAN_POWERS])
{
    switch (part) {
        case PART_PAN:
            return pans[PAN];
        case PART_FX_MIX:
            return pans[FX_MIX];
        case PART_DOLBY:
            return pans[DOLBY];
        case PART_INVERSE_PAN:
            return 1.0f - pans[PAN];
        case PART_INVERSE_FX:
            return 1.0f - pans[FX_MIX];
        case PART_INVERSE_BACK:
            return 1.0f - pans[DOLBY];
        default:
            return 1.0f;
    }
}

static float clamp01(float value)
{
    return value < 0.0f ? 0.0f : value > 1.0f ? 1.0f : value;
}

static void set_lines(Jaudio1Voice *voice, const Jaudio1Effects *effects, const JaudioTrack *track,
                      float level)
{
    const float values[JAUDIO1_PAN_POWERS][JAUDIO1_PAN_POWERS] = {
        {voice->note.pan, effects->pans[PAN], track->pan},
        {voice->note.fx_mix, effects->pans[FX_MIX], track->fx_mix},
        {voice->note.dolby, effects->pans[DOLBY], track->dolby},
    };

    float pans[JAUDIO1_PAN_POWERS];
    pans[PAN] = 0.0f;
    for (int i = 0; i < JAUDIO1_PAN_POWERS; i++) {
        pans[PAN] += values[PAN][i] * voice->pan_powers[i];
    }

    pans[FX_MIX] = values[FX_MIX][FROM_TRACK];
    pans[DOLBY] = values[DOLBY][FROM_TRACK];
    for (int i = 0; i < JAUDIO1_PAN_POWERS; i++) {
        pans[i] = clamp01(pans[i]);
    }

    float volume = voice->note.volume * effects->volume * track->volume;
    for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
        uint16_t mix = voice->mix[line];
        if (voice->lines[line].bus == 0) {
            voice->lines[line].target = 0;
            continue;
        }

        float share = volume;
        int first = (mix >> LINE_PART_SHIFT) & LINE_PART_MASK;
        int second = mix & LINE_PART_MASK;
        if (first != 0) {
            share *= jaudio1_sine(part_share(first, pans));
        }

        if (second != 0) {
            share *= jaudio1_sine(part_share(second, pans));
        }

        voice->lines[line].target = (int)(uint16_t)(clamp01(share) * level);
    }
}

static uint32_t pitch_ratio(const Jaudio1System *system, float pitch)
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


static uint32_t voice_ratio(const Jaudio1Voice *voice, const Jaudio1Effects *effects,
                            const Jaudio1Track *track1, const Jaudio1System *system)
{
    float bend = jaudio1_bend_pitch(track1->bend);
    return pitch_ratio(system, voice->pitch * effects->pitch * bend);
}

int jaudio1_voice_update(Jaudio1Voice *voice, const JaudioTrack *track, const Jaudio1Track *track1,
                         const Jaudio1System *system, JaudioFrame *frame)
{
    if (voice->detached) {
        track = &voice->kept_track;
        track1 = &voice->kept_track1;
    }

    float level = voice->plays_note ? system->note_level : system->stream_level;
    if (!voice->started) {
        set_lines(voice, &voice->first, track, level);
        for (int line = 0; line < JAUDIO_MIX_LINES; line++) {
            voice->lines[line].current = voice->lines[line].target;
        }

        voice->ratio = voice_ratio(voice, &voice->first, track1, system);
        voice->started = 1;
    }

    if (!voice->has_oscillators) {
        frame->ratio = voice->ratio;
        return 1;
    }

    Jaudio1Effects effects;
    reset_effects(&effects);
    for (int slot = 0; slot < JAUDIO1_SLOTS; slot++) {
        Jaudio1Oscillator *oscillator = &voice->slots[slot];
        if (oscillator->data == NULL) {
            continue;
        }

        float value = jaudio1_oscillator_update(oscillator, system->updates);
        apply(&effects, oscillator->data->target, value);
        if (jaudio1_oscillator_stopped(oscillator)) {
            return 0;
        }
    }

    set_lines(voice, &effects, track, level);
    frame->ratio = voice->ratio = voice_ratio(voice, &effects, track1, system);

    if (voice->sweep_updates > 0) {
        voice->pitch += (voice->sweep_target - voice->pitch) / (float)voice->sweep_updates;
        voice->sweep_updates--;
    }

    return 1;
}
