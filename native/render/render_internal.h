#ifndef PYSAR_CORE_RENDER_INTERNAL_H
#define PYSAR_CORE_RENDER_INTERNAL_H

#include "render/render.h"

#include "render/biquad.h"
#include "render/envelope.h"
#include "jaudio/jaudio1_voice.h"
#include "jaudio/jaudio2_voice.h"
#include "render/lfo.h"
#include "render/low_pass.h"
#include "render/voice_input.h"

#include <stdint.h>

typedef struct {
    int volume;
    int volume2;
    float gain;
    int pitch_bend;
    int bend_range;
    float pitch;
    float pan;
    float lpf;
    int biquad_type;
    float biquad_value;
    float main_gain;
    LfoSettings lfos[RENDER_LFOS];
    JaudioTrack jaudio;
    Jaudio1Track jaudio1;
} Track;

typedef struct {
    int active;
    int id;
    int track;
    int channels;
    const RenderWave *waves[RENDER_WAVE_CHANNELS];
    VoiceInput inputs[RENDER_WAVE_CHANNELS];
    int key;
    int original_key;
    float tune;
    float volume;
    float pan;
    int pan_mode;
    int pan_curve;
    Envelope envelope;
    Lfo lfos[RENDER_LFOS];
    float sweep_pitch;
    int sweep_length;
    int sweep_counter;
    int sweep_auto;
    RenderInterpolation interpolation;
    int filter_set;
    uint32_t ratio;
    uint16_t ramp_start;
    int16_t ramp_delta;
    int started;
    LowPass low_pass;
    Biquad biquad;
    union {
        Jaudio2Voice jaudio2;
        Jaudio1Voice jaudio1;
    };
} Voice;

struct RenderEngine {
    RenderSystem system;
    uint32_t random;
    Voice voices[RENDER_MAX_VOICES];
    Track tracks[RENDER_MAX_TRACKS];
    int track_count;
    Jaudio2System jaudio2;
    Jaudio1System jaudio1;
    int sounding;
    float sound_volume;
    float main_volume;
    int pan_mode;
    int pan_curve;
};

void render_track_reset(Track *track);

void render_jaudio1_system(RenderEngine *engine);
void render_jaudio1_start(RenderEngine *engine, Voice *voice, const RenderNote *note);
void render_jaudio1_set_oscillators(RenderEngine *engine, Voice *voice,
                                    const TableOscillatorData *oscillators, int count,
                                    uint16_t direct_release);
void render_jaudio1_continue(Voice *voice, const RenderNote *note);
void render_jaudio1_release(Voice *voice, int release);
int render_jaudio1_update(RenderEngine *engine, Voice *voice);
void render_jaudio1_mix(RenderEngine *engine, Voice *voice, float *out);

#endif
