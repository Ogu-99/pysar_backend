#ifndef PYSAR_CORE_JAUDIO2_VOICE_H
#define PYSAR_CORE_JAUDIO2_VOICE_H

#include "jaudio/jaudio_shared.h"
#include "jaudio/jaudio2_oscillator.h"
#include <stdint.h>

#define JAUDIO2_AUTO_MIXER       0xFFFF

typedef struct {
    float phase;
    uint32_t delay;
} Jaudio2Lfo;

typedef struct {
    float oscillator_ticks;
    float lfo_steps;
    int dsp;
    float output_scale;
} Jaudio2System;

typedef struct {
    JaudioNote note;
    Jaudio2Oscillator oscillators[JAUDIO_OSCILLATORS];
    int has_oscillators;
    Jaudio2Lfo vibrato;
    Jaudio2Lfo tremolo;
    uint16_t mix[JAUDIO_MIX_LINES];
    JaudioLine lines[JAUDIO_MIX_LINES];
    float factors[JAUDIO_MIX_LINES][2];
    float factors_for[3];
    int has_factors;
    int auto_current;
    int auto_target;
    int auto_pan;
    int auto_dolby;
    int started;
    JaudioTrack released_track;
    int detached;
} Jaudio2Voice;

void jaudio2_voice_start(Jaudio2Voice *voice, const JaudioNote *note, const JaudioTrack *track);

void jaudio2_voice_set_oscillators(Jaudio2Voice *voice, const TableOscillatorData *oscillators, int count,
                                  uint16_t direct_release, uint16_t stop_release);

void jaudio2_voice_release(Jaudio2Voice *voice, const JaudioTrack *track, uint16_t direct_release);

const JaudioTrack *jaudio2_voice_track(const Jaudio2Voice *voice, const JaudioTrack *track);

int jaudio2_voice_update(Jaudio2Voice *voice, const JaudioTrack *track, const Jaudio2System *system, float pitch,
                        float semitones, float envelope, JaudioFrame *frame);

void jaudio2_voice_mix(Jaudio2Voice *voice, const Jaudio2System *system, const float *samples, int count,
                      float *out);

float jaudio2_pow2(float x);

#endif
