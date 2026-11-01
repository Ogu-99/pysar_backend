#ifndef PYSAR_CORE_JAUDIO_VOICE_H
#define PYSAR_CORE_JAUDIO_VOICE_H

#include "jaudio/table_envelope.h"
#include <stdint.h>

#define JAUDIO_OSCILLATORS 2
#define JAUDIO_MIX_LINES   6
#define JAUDIO_AUTO_MIXER 0xFFFF
#define JAUDIO_SUBFRAME_SAMPLES 80

typedef struct {
    float volume;
    float pitch;
    float pan;
    float fx_mix;
    float dolby;
    float dist_filter;
    float vibrato_depth;
    float vibrato_rate;
    int vibrato_delay;
    float tremolo_depth;
    float tremolo_rate;
    int tremolo_delay;
    int iir_cutoff;
    uint16_t mix[JAUDIO_MIX_LINES];
} JaudioTrack;

typedef enum {
    JAUDIO_VOLUME,
    JAUDIO_PITCH,
    JAUDIO_PAN,
    JAUDIO_FX_MIX,
    JAUDIO_DOLBY,
    JAUDIO_DIST_FILTER,
    JAUDIO_VIBRATO_DEPTH,
    JAUDIO_VIBRATO_RATE,
    JAUDIO_VIBRATO_DELAY,
    JAUDIO_TREMOLO_DEPTH,
    JAUDIO_TREMOLO_RATE,
    JAUDIO_TREMOLO_DELAY,
    JAUDIO_IIR_CUTOFF,
    JAUDIO_MIX,
    JAUDIO_TRACK_PARAMETERS
} JaudioTrackParameter;

typedef struct {
    float phase;
    uint32_t delay;
} JaudioLfo;

typedef struct {
    int bus;
    int current;
    int target;
} JaudioLine;

typedef struct {
    float oscillator_ticks;
    float lfo_steps;
    int frame_samples;
    int dsp;
    float output_scale;
} JaudioSystem;

typedef struct {
    float volume;
    float pan;
    float fx_mix;
    float dolby;
} JaudioNote;

typedef struct {
    JaudioNote note;
    TableEnvelope oscillators[JAUDIO_OSCILLATORS];
    int has_oscillators;
    JaudioLfo vibrato;
    JaudioLfo tremolo;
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
} JaudioVoice;

typedef struct {
    uint32_t ratio;
} JaudioFrame;

void jaudio_track_reset(JaudioTrack *track);
void jaudio_track_set(JaudioTrack *track, JaudioTrackParameter parameter, int line, int value);
void jaudio_voice_start(JaudioVoice *voice, const JaudioNote *note, const JaudioTrack *track);

void jaudio_voice_set_oscillators(JaudioVoice *voice, const TableOscillatorData *oscillators, int count,
                                  uint16_t direct_release, uint16_t stop_release);

void jaudio_voice_release(JaudioVoice *voice, const JaudioTrack *track, uint16_t direct_release);


const JaudioTrack *jaudio_voice_track(const JaudioVoice *voice, const JaudioTrack *track);


int jaudio_voice_update(JaudioVoice *voice, const JaudioTrack *track, const JaudioSystem *system, float pitch,
                        float semitones, float envelope, JaudioFrame *frame);

void jaudio_voice_mix(JaudioVoice *voice, const JaudioSystem *system, const float *samples, int count,
                      float *out);


void jaudio_mix_lines(JaudioLine lines[JAUDIO_MIX_LINES], int dsp, float scale, const float *samples,
                      int count, float *out);

float jaudio_output_scale(float scale, float output_gain);
float jaudio_pow2(float x);

#endif
