#include "render/render_internal.h"
#include <string.h>

#define COMMAND_MAX        127.0f
#define DEFAULT_VOLUME     127
#define PAN_RANGE          63.0f
#define LPF_OPEN           64.0f
#define BEND_FULL          128.0f
#define BEND_MIN           (-128)
#define BEND_MAX           127
#define MOD_DEPTH_FULL     128.0f
#define DEFAULT_BEND_RANGE 2

#define MOD_SPEED_STEP    0.390625f
#define MOD_DELAY_STEP    5
#define DEFAULT_MOD_SPEED 6.25f
#define DEFAULT_MOD_RANGE 1

static float squared_share(int value)
{
    float share = (float)value / COMMAND_MAX;
    return share * share;
}

static void track_update_gain(Track *track)
{
    track->gain = squared_share(track->volume) * squared_share(track->volume2);
}

static void track_update_pitch(Track *track)
{
    track->pitch = (float)track->pitch_bend / BEND_FULL * (float)track->bend_range;
}

void render_track_reset(Track *track)
{
    memset(track, 0, sizeof(*track));
    track->volume = DEFAULT_VOLUME;
    track->volume2 = DEFAULT_VOLUME;
    track->bend_range = DEFAULT_BEND_RANGE;
    track->main_gain = 1.0f;
    for (int lfo = 0; lfo < RENDER_LFOS; lfo++) {
        track->lfos[lfo].speed = DEFAULT_MOD_SPEED;
        track->lfos[lfo].range = DEFAULT_MOD_RANGE;
    }

    track_update_gain(track);
    jaudio_track_reset(&track->jaudio);
    jaudio1_track_reset(&track->jaudio1);
}

void render_set_sound(RenderEngine *engine, float volume, int pan_mode, int pan_curve)
{
    engine->sound_volume = volume;
    engine->pan_mode = pan_mode;
    engine->pan_curve = pan_curve;
}

void render_set_main_volume(RenderEngine *engine, int value)
{
    engine->main_volume = squared_share((uint8_t)value);
}

static void track_set(Track *track, RenderTrackParameter parameter, int value)
{
    switch (parameter) {
        case RENDER_VOLUME:
            track->volume = (uint8_t)value;
            track_update_gain(track);
            break;

        case RENDER_VOLUME2:
            track->volume2 = (uint8_t)value;
            track_update_gain(track);
            break;

        case RENDER_PAN: {
            float pan = (float)(int8_t)value / PAN_RANGE;
            track->pan = pan < -1.0f ? -1.0f : pan > 1.0f ? 1.0f : pan;
            break;
        }

        case RENDER_PITCH_BEND:
            track->pitch_bend = value < BEND_MIN ? BEND_MIN : value > BEND_MAX ? BEND_MAX : value;
            track_update_pitch(track);
            break;

        case RENDER_BEND_RANGE:
            track->bend_range = (uint8_t)value;
            track_update_pitch(track);
            break;

        case RENDER_LPF_CUTOFF:
            track->lpf = ((float)(uint8_t)value - LPF_OPEN) / LPF_OPEN;
            break;

        case RENDER_BIQUAD_TYPE:
            track->biquad_type = (uint8_t)value;
            break;

        case RENDER_BIQUAD_VALUE:
            track->biquad_value = (float)(uint8_t)value / COMMAND_MAX;
            break;

        case RENDER_MAIN_SEND: {
            float gain = (float)(uint8_t)value / COMMAND_MAX;
            track->main_gain = gain > 1.0f ? 1.0f : gain;
            break;
        }

        default:
            break;
    }
}

static void lfo_set(LfoSettings *lfo, RenderTrackParameter parameter, int value)
{
    switch (parameter) {
        case RENDER_MOD_DEPTH:
            lfo->depth = (float)(uint8_t)value / MOD_DEPTH_FULL;
            break;

        case RENDER_MOD_SPEED:
            lfo->speed = (float)(uint8_t)value * MOD_SPEED_STEP;
            break;

        case RENDER_MOD_RANGE:
            lfo->range = (uint8_t)value;
            break;

        case RENDER_MOD_TYPE:
            lfo->target = (uint8_t)value;
            break;

        case RENDER_MOD_DELAY:
            lfo->delay = (uint32_t)((uint16_t)value * MOD_DELAY_STEP);
            break;

        case RENDER_MOD_PHASE:
            lfo->phase = (uint8_t)value;
            break;

        case RENDER_MOD_CURVE:
            lfo->curve = (uint8_t)value;
            break;

        case RENDER_MOD_PERIOD:
            value = (int16_t)value;
            lfo->speed = value == 0 ? 0.0f : LFO_PERIOD_HZ / (float)value;
            break;

        default:
            break;
    }
}

void render_set_track(RenderEngine *engine, int track, RenderTrackParameter parameter, int lfo, int value)
{
    if (track < 0 || track >= engine->track_count) {
        return;
    }

    Track *settings = &engine->tracks[track];
    if (parameter >= RENDER_JAI_BEND && parameter < RENDER_TRACK_PARAMETERS) {
        Jaudio1TrackParameter jaudio1 = (Jaudio1TrackParameter)(parameter - RENDER_JAI_BEND);
        jaudio1_track_set(&settings->jaudio1, jaudio1, lfo, value);
    } else if (parameter >= RENDER_JAI_VOLUME && parameter < RENDER_JAI_BEND) {
        JaudioTrackParameter jaudio = (JaudioTrackParameter)(parameter - RENDER_JAI_VOLUME);
        jaudio_track_set(&settings->jaudio, jaudio, lfo, value);
    } else if (parameter >= RENDER_MOD_DEPTH && parameter <= RENDER_MOD_PERIOD) {
        if (lfo >= 0 && lfo < RENDER_LFOS) {
            lfo_set(&settings->lfos[lfo], parameter, value);
        }
    } else {
        track_set(settings, parameter, value);
    }
}

_Static_assert(RENDER_JAI_BEND - RENDER_JAI_VOLUME == JAUDIO_TRACK_PARAMETERS,
               "JaudioTrackParameter matches RenderTrackParameter from RENDER_JAI_VOLUME");
_Static_assert(RENDER_TRACK_PARAMETERS - RENDER_JAI_BEND == JAUDIO1_TRACK_PARAMETERS,
               "Jaudio1TrackParameter matches RenderTrackParameter from RENDER_JAI_BEND");
