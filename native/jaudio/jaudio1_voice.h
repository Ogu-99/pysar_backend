#ifndef PYSAR_CORE_JAUDIO1_VOICE_H
#define PYSAR_CORE_JAUDIO1_VOICE_H

#include "jaudio/jaudio1_oscillator.h"
#include "jaudio/jaudio_voice.h"

#include <stdint.h>

#define JAUDIO1_SLOTS             4
#define JAUDIO1_OWN_OSCILLATORS   2
#define JAUDIO1_TRACK_OSCILLATORS 2
#define JAUDIO1_PAN_POWERS        3
#define JAUDIO1_NO_ROUTE 15

typedef struct {
    TableOscillatorData oscillators[JAUDIO1_TRACK_OSCILLATORS];
    int routes[JAUDIO1_TRACK_OSCILLATORS];
    float bend;
    float pan_powers[JAUDIO1_PAN_POWERS];
} Jaudio1Track;

typedef enum {
    JAUDIO1_BEND,
    JAUDIO1_PAN_POWER,
    JAUDIO1_OSC_ROUTE,
    JAUDIO1_TRACK_PARAMETERS
} Jaudio1TrackParameter;

typedef struct {
    float updates;
    float note_level;
    float stream_level;
    float output_scale;
    int dsp;
} Jaudio1System;

typedef struct {
    float volume;
    float pitch;
    float pans[JAUDIO1_PAN_POWERS];
} Jaudio1Effects;

typedef struct {
    JaudioNote note;
    TableOscillatorData own[JAUDIO1_OWN_OSCILLATORS];
    TableOscillatorData kept[JAUDIO1_TRACK_OSCILLATORS];
    Jaudio1Oscillator slots[JAUDIO1_SLOTS];
    int track_slots[JAUDIO1_SLOTS];
    int has_oscillators;
    int plays_note;
    float base_pitch;
    float pitch;
    float sweep_target;
    uint32_t sweep_updates;
    uint32_t ratio;
    float pan_powers[JAUDIO1_PAN_POWERS];
    uint16_t mix[JAUDIO_MIX_LINES];
    JaudioLine lines[JAUDIO_MIX_LINES];
    Jaudio1Effects first;
    int started;
    JaudioTrack kept_track;
    Jaudio1Track kept_track1;
    int detached;
} Jaudio1Voice;

void jaudio1_track_reset(Jaudio1Track *track);

void jaudio1_track_set(Jaudio1Track *track, Jaudio1TrackParameter parameter, int index, int value);

void jaudio1_voice_start(Jaudio1Voice *voice, const JaudioNote *note, const JaudioTrack *track,
                         const Jaudio1Track *track1, float base_pitch, int key);

void jaudio1_voice_set_oscillators(Jaudio1Voice *voice, const TableOscillatorData *oscillators, int count,
                                   uint16_t direct_release, Jaudio1Track *track1,
                                   const Jaudio1System *system);

void jaudio1_voice_continue(Jaudio1Voice *voice, int key, float volume);
void jaudio1_voice_sweep(Jaudio1Voice *voice, int key, uint32_t updates);

void jaudio1_voice_release(Jaudio1Voice *voice, uint16_t direct_release);

void jaudio1_voice_detach(Jaudio1Voice *voice, const JaudioTrack *track, const Jaudio1Track *track1);

int jaudio1_voice_update(Jaudio1Voice *voice, const JaudioTrack *track, const Jaudio1Track *track1,
                         const Jaudio1System *system, JaudioFrame *frame);

#endif
