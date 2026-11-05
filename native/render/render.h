#ifndef PYSAR_CORE_RENDER_H
#define PYSAR_CORE_RENDER_H

#include "render/envelope.h"
#include "jaudio/oscillator_data.h"

#include <stddef.h>
#include <stdint.h>

#define RENDER_TRACKS     16
#define RENDER_MAX_TRACKS 256
#define RENDER_MAX_VOICES 256

// 1 on Wii and 4 on 3DS
#define RENDER_LFOS              4
#define RENDER_MAX_FRAME_SAMPLES 512

typedef struct {
    double sample_rate;
    int frame_samples;
    int update_milliseconds;
    int ramps_envelope;
    int stops_when_envelope_silent;
    int smooth_lfo;
    int filters_follow_pitch;
    int biquad_needs_value;
    int known_resampling_filters;
    int sinc_resampling;
    int jaudio;
    int jaudio1;
    float input_gain;
    float output_gain;
    int tracks;
    int stop_release;
} RenderSystem;

#define RENDER_WAVE_CHANNELS   2
#define RENDER_OUTPUT_CHANNELS 2

#define RENDER_KEY_MAX      127
#define RENDER_ENVELOPE_MAX ENVELOPE_MAX

#define RENDER_PAN_DUAL    0
#define RENDER_PAN_BALANCE 1

typedef struct {
    const int16_t *samples;
    uint32_t length;
    uint32_t loop_start;
    int loops;
    uint32_t sample_rate;
} RenderWave;

typedef enum {
    RENDER_VOLUME,
    RENDER_VOLUME2,
    RENDER_PAN,
    RENDER_SURROUND_PAN,
    RENDER_PITCH_BEND,
    RENDER_BEND_RANGE,
    RENDER_LPF_CUTOFF,
    RENDER_BIQUAD_TYPE,
    RENDER_BIQUAD_VALUE,
    RENDER_MAIN_SEND,
    RENDER_FX_SEND_A,
    RENDER_FX_SEND_B,
    RENDER_FX_SEND_C,
    RENDER_MOD_DEPTH,
    RENDER_MOD_SPEED,
    RENDER_MOD_RANGE,
    RENDER_MOD_TYPE,
    RENDER_MOD_DELAY,
    RENDER_MOD_PHASE,
    RENDER_MOD_CURVE,
    RENDER_MOD_PERIOD,
    RENDER_JAI_VOLUME,
    RENDER_JAI_PITCH,
    RENDER_JAI_PAN,
    RENDER_JAI_FX_MIX,
    RENDER_JAI_DOLBY,
    RENDER_JAI_DIST_FILTER,
    RENDER_JAI_VIBRATO_DEPTH,
    RENDER_JAI_VIBRATO_RATE,
    RENDER_JAI_VIBRATO_DELAY,
    RENDER_JAI_TREMOLO_DEPTH,
    RENDER_JAI_TREMOLO_RATE,
    RENDER_JAI_TREMOLO_DELAY,
    RENDER_JAI_IIR_CUTOFF,
    RENDER_JAI_MIX,
    RENDER_JAI_BEND,
    RENDER_JAI_PAN_POWER,
    RENDER_JAI_OSC_ROUTE,
    RENDER_TRACK_PARAMETERS
} RenderTrackParameter;

#define RENDER_JAI_MIX_LINES 6
#define RENDER_KEEP          ENVELOPE_KEEP

typedef enum { RENDER_POLYPHASE, RENDER_LINEAR, RENDER_NO_INTERPOLATION } RenderInterpolation;

typedef struct {
    int track;
    const RenderWave *waves[RENDER_WAVE_CHANNELS];
    int channels;
    int key;
    int original_key;
    float tune;
    float volume;
    float pan;
    int attack;
    int hold;
    int decay;
    int sustain;
    int release;
    float sweep_pitch;
    int sweep_length;
    int sweep_auto;
    RenderInterpolation interpolation;
} RenderNote;

typedef struct RenderEngine RenderEngine;

void render_build_tables(void);

RenderEngine *render_new(const RenderSystem *system);
void render_free(RenderEngine *engine);

void render_set_sound(RenderEngine *engine, float volume, int pan_mode, int pan_curve);
void render_set_main_volume(RenderEngine *engine, int value);
void render_set_track(RenderEngine *engine, int track, RenderTrackParameter parameter, int lfo, int value);

int render_note_on(RenderEngine *engine, int id, const RenderNote *note);
void render_note_continue(RenderEngine *engine, int id, const RenderNote *note);

int render_set_oscillators(RenderEngine *engine, int id, const TableOscillatorData *oscillators, int count,
                           uint16_t direct_release);

int render_set_track_oscillator(RenderEngine *engine, int track, int slot, const TableOscillatorData *data);

void render_end_track(RenderEngine *engine, int track);

void render_release(RenderEngine *engine, int id, int release);
void render_stop(RenderEngine *engine, int id);

void render_tick(RenderEngine *engine);

int render_ticks_sweep(const RenderEngine *engine);

uint32_t render_frames(RenderEngine *engine, float *out, uint32_t frames, int until_silent,
                       int ended[RENDER_MAX_VOICES], uint32_t *ended_count);

int render_sounding(const RenderEngine *engine);

int render_frame_samples(const RenderEngine *engine);

int render_track_count(const RenderEngine *engine);
int render_plays_jaudio(const RenderEngine *engine);

#endif
