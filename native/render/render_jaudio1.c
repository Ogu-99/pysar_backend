#include "render/render_internal.h"
#include "jaudio/jaudio1_voice.h"
#include "jaudio/jaudio1_tables.h"

#include <math.h>

#define DAC_RATE           32028.5
#define INPUT_GAIN_SCALE   16384.0f
#define OUTPUT_GAIN_SCALE  4096.0f
#define STREAM_LEVEL       0x7FFF
#define ORIGINAL_KEY_INDEX 60

void render_jaudio1_system(RenderEngine *engine)
{
    const RenderSystem *system = &engine->system;
    Jaudio1System *voices = &engine->jaudio1;
    double subframes = system->frame_samples * DAC_RATE / (JAUDIO_SUBFRAME_SAMPLES * system->sample_rate);
    voices->updates = (float)subframes;
    voices->note_level = (float)(uint16_t)(system->input_gain * INPUT_GAIN_SCALE);
    voices->stream_level = (float)STREAM_LEVEL;
    voices->output_scale = jaudio_output_scale(OUTPUT_GAIN_SCALE, system->output_gain);
    voices->dsp = !system->sinc_resampling;
}

static int key_index(const Voice *voice, int key, float sweep)
{
    float index = (float)(key + ORIGINAL_KEY_INDEX - voice->original_key) + truncf(sweep);
    return index <= 0.0f ? 0 : index >= JAUDIO1_KEYS - 1 ? JAUDIO1_KEYS - 1 : (int)index;
}

void render_jaudio1_start(RenderEngine *engine, Voice *voice, const RenderNote *note)
{
    Track *track = &engine->tracks[voice->track];
    JaudioNote played = {.volume = note->volume, .pan = (note->pan + 1.0f) / 2.0f};
    float rate = (float)note->waves[0]->sample_rate / (float)engine->system.sample_rate;
    int start = key_index(voice, note->key, note->sweep_pitch);
    jaudio1_voice_start(&voice->jaudio1, &played, &track->jaudio, &track->jaudio1, note->tune * rate, start);
    if (note->sweep_pitch != 0.0f || note->sweep_length > 0) {
        jaudio1_voice_sweep(&voice->jaudio1, key_index(voice, note->key, 0.0f), (uint32_t)note->sweep_length);
    }
}

void render_jaudio1_set_oscillators(RenderEngine *engine, Voice *voice,
                                    const TableOscillatorData *oscillators, int count,
                                    uint16_t direct_release)
{
    Jaudio1Track *track1 = &engine->tracks[voice->track].jaudio1;
    jaudio1_voice_set_oscillators(&voice->jaudio1, oscillators, count, direct_release, track1,
                                  &engine->jaudio1);
}

void render_jaudio1_continue(Voice *voice, const RenderNote *note)
{
    int start = key_index(voice, note->key, note->sweep_pitch);
    jaudio1_voice_continue(&voice->jaudio1, start, note->volume);
    if (note->sweep_pitch != 0.0f || note->sweep_length > 0) {
        jaudio1_voice_sweep(&voice->jaudio1, key_index(voice, note->key, 0.0f), (uint32_t)note->sweep_length);
    }
}

void render_jaudio1_release(Voice *voice, int release)
{
    jaudio1_voice_release(&voice->jaudio1, release == RENDER_KEEP ? 0 : (uint16_t)release);
}

int render_jaudio1_update(RenderEngine *engine, Voice *voice)
{
    if (voice_input_done(&voice->inputs[0], &engine->system)) {
        return 0;
    }

    Track *track = &engine->tracks[voice->track];
    voice->jaudio1.note.volume = voice->volume * engine->sound_volume * engine->main_volume;
    JaudioFrame frame;
    if (!jaudio1_voice_update(&voice->jaudio1, &track->jaudio, &track->jaudio1, &engine->jaudio1, &frame)) {
        return 0;
    }

    voice->ratio = frame.ratio;
    voice->started = 1;
    return 1;
}

void render_jaudio1_mix(RenderEngine *engine, Voice *voice, float *out)
{
    const int samples = engine->system.frame_samples;
    const Jaudio1System *system = &engine->jaudio1;
    float resampled[RENDER_MAX_FRAME_SAMPLES];
    voice_input_resample(&voice->inputs[0], voice->waves[0], &engine->system, voice->filter_set, voice->ratio,
                         samples, resampled);
    jaudio_mix_lines(voice->jaudio1.lines, system->dsp, system->output_scale, resampled, samples, out);
}

int render_set_track_oscillator(RenderEngine *engine, int track, int slot, const TableOscillatorData *data)
{
    if (!engine->system.jaudio1 || track < 0 || track >= engine->track_count || slot < 0 ||
        slot >= JAUDIO1_TRACK_OSCILLATORS) {
        return -1;
    }

    engine->tracks[track].jaudio1.oscillators[slot] = *data;
    return 0;
}

void render_end_track(RenderEngine *engine, int track)
{
    if (!engine->system.jaudio1 || track < 0 || track >= engine->track_count) {
        return;
    }

    const Track *ended = &engine->tracks[track];
    for (int i = 0; i < RENDER_MAX_VOICES; i++) {
        Voice *voice = &engine->voices[i];
        if (voice->active && voice->track == track) {
            jaudio1_voice_detach(&voice->jaudio1, &ended->jaudio, &ended->jaudio1);
        }
    }
}
