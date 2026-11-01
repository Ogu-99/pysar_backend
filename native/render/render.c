#include "render/render_internal.h"
#include "jaudio/jaudio1_tables.h"
#include "jaudio/jaudio_tables.h"
#include "render/ratios.h"

#include <stdlib.h>
#include <string.h>

//
// Tables and engines
//

static int tables_ready;

void render_build_tables(void)
{
    if (tables_ready) {
        return;
    }

    ratios_build_tables();
    envelope_build_tables();
    lfo_build_tables();
    voice_input_build_tables();
    jaudio_tables_build();
    jaudio1_tables_build();
    tables_ready = 1;
}

#define JAUDIO_OSCILLATOR_RATE 48000.0f
#define JAUDIO_LFO_RATE        32028.5f
#define JAUDIO_MIXER_SCALE     16384.0f

static void set_jaudio_system(RenderEngine *engine)
{
    const RenderSystem *system = &engine->system;
    float frame = (float)system->frame_samples / (float)JAUDIO_SUBFRAME_SAMPLES;
    float rate = (float)system->sample_rate;
    engine->jaudio.oscillator_ticks = JAUDIO_OSCILLATOR_RATE / rate * frame;
    engine->jaudio.lfo_steps = JAUDIO_LFO_RATE / rate * frame;
    engine->jaudio.frame_samples = system->frame_samples;
    engine->jaudio.dsp = !system->sinc_resampling;
    engine->jaudio.output_scale = jaudio_output_scale(JAUDIO_MIXER_SCALE, system->output_gain);
    render_jaudio1_system(engine);
}

RenderEngine *render_new(const RenderSystem *system)
{
    render_build_tables();

    RenderEngine *engine = calloc(1, sizeof(RenderEngine));
    if (engine == NULL) {
        return NULL;
    }

    engine->system = *system;
    engine->random = LFO_RANDOM_SEED;
    engine->sound_volume = 1.0f;
    engine->main_volume = 1.0f;
    int tracks = system->tracks > 0 ? system->tracks : RENDER_TRACKS;
    engine->track_count = tracks < RENDER_MAX_TRACKS ? tracks : RENDER_MAX_TRACKS;
    for (int track = 0; track < engine->track_count; track++) {
        render_track_reset(&engine->tracks[track]);
    }

    set_jaudio_system(engine);
    return engine;
}

void render_free(RenderEngine *engine)
{
    free(engine);
}

//
// Voices
//

static Voice *find_voice(RenderEngine *engine, int id)
{
    for (int i = 0; i < RENDER_MAX_VOICES; i++) {
        if (engine->voices[i].active && engine->voices[i].id == id) {
            return &engine->voices[i];
        }
    }

    return NULL;
}

static void voice_set_sweep(Voice *voice, const RenderNote *note)
{
    voice->sweep_pitch = note->sweep_pitch;
    voice->sweep_length = note->sweep_length;
    voice->sweep_auto = note->sweep_auto;
    voice->sweep_counter = 0;
}

static void voice_update_sweep(Voice *voice, int steps)
{
    int remaining = voice->sweep_length - voice->sweep_counter;
    if (remaining > 0) {
        voice->sweep_counter += steps < remaining ? steps : remaining;
    }
}

int render_note_on(RenderEngine *engine, int id, const RenderNote *note)
{
    Voice *voice = NULL;
    for (int i = 0; i < RENDER_MAX_VOICES && voice == NULL; i++) {
        if (!engine->voices[i].active) {
            voice = &engine->voices[i];
        }
    }

    if (voice == NULL) {
        return -1;
    }

    memset(voice, 0, sizeof(*voice));
    voice->id = id;
    voice->track = note->track >= 0 && note->track < engine->track_count ? note->track : 0;
    voice->channels = note->channels == RENDER_WAVE_CHANNELS ? RENDER_WAVE_CHANNELS : 1;
    voice->key = note->key;
    voice->original_key = note->original_key;
    voice->tune = note->tune;
    voice->volume = note->volume;
    voice->pan = note->pan;
    voice->pan_mode = engine->pan_mode;
    voice->pan_curve = engine->pan_curve;
    voice->interpolation = note->interpolation;
    envelope_start(&voice->envelope);
    for (int lfo = 0; lfo < RENDER_LFOS; lfo++) {
        lfo_reset(&voice->lfos[lfo]);
    }

    envelope_set(&voice->envelope, note->attack, note->hold, note->decay, note->sustain, note->release);
    voice_set_sweep(voice, note);

    for (int channel = 0; channel < voice->channels; channel++) {
        voice->waves[channel] = note->waves[channel];
        voice_input_start(&voice->inputs[channel], note->waves[channel], &engine->system);
    }

    // The Wii chooses the resampling filter once
    float rate = (float)((double)note->waves[0]->sample_rate / engine->system.sample_rate);
    voice->filter_set = voice_input_filter_set(voice->interpolation, rate);

    if (engine->system.jaudio1) {
        render_jaudio1_start(engine, voice, note);
    } else if (engine->system.jaudio) {
        // JAudio2 pans from 0 for left to 1 for right
        JaudioNote played = {.volume = note->volume, .pan = (note->pan + 1.0f) / 2.0f};
        jaudio_voice_start(&voice->jaudio, &played, &engine->tracks[voice->track].jaudio);
    }

    voice->active = 1;
    engine->sounding++;
    return 0;
}

int render_set_oscillators(RenderEngine *engine, int id, const TableOscillatorData *oscillators, int count,
                           uint16_t direct_release)
{
    Voice *voice = find_voice(engine, id);
    if (!engine->system.jaudio || voice == NULL) {
        return -1;
    }

    if (engine->system.jaudio1) {
        render_jaudio1_set_oscillators(engine, voice, oscillators, count, direct_release);
    } else {
        jaudio_voice_set_oscillators(&voice->jaudio, oscillators, count, direct_release,
                                     (uint16_t)engine->system.stop_release);
    }

    return 0;
}

void render_note_continue(RenderEngine *engine, int id, const RenderNote *note)
{
    Voice *voice = find_voice(engine, id);
    if (voice == NULL) {
        return;
    }

    voice->key = note->key;
    voice->volume = note->volume;
    envelope_set(&voice->envelope, note->attack, note->hold, note->decay, note->sustain, note->release);
    voice_set_sweep(voice, note);
    if (engine->system.jaudio1) {
        render_jaudio1_continue(voice, note);
    }
}

void render_release(RenderEngine *engine, int id, int release)
{
    Voice *voice = find_voice(engine, id);
    if (voice == NULL) {
        return;
    }

    if (engine->system.jaudio1) {
        render_jaudio1_release(voice, release);
        return;
    }

    if (engine->system.jaudio) {
        const JaudioTrack *track = &engine->tracks[voice->track].jaudio;
        jaudio_voice_release(&voice->jaudio, track, release == RENDER_KEEP ? 0 : (uint16_t)release);
        if (voice->jaudio.has_oscillators) {
            return;
        }

        // A voice without oscillators fades with its own envelope
        release = RENDER_KEEP;
    }

    if (release != RENDER_KEEP) {
        envelope_set(&voice->envelope, RENDER_KEEP, RENDER_KEEP, RENDER_KEEP, RENDER_KEEP, release);
    }

    voice->envelope.status = ENVELOPE_RELEASE;
}

void render_stop(RenderEngine *engine, int id)
{
    Voice *voice = find_voice(engine, id);
    if (voice != NULL) {
        voice->active = 0;
        engine->sounding--;
    }
}

void render_tick(RenderEngine *engine)
{
    for (int i = 0; i < RENDER_MAX_VOICES; i++) {
        Voice *voice = &engine->voices[i];
        if (voice->active && !voice->sweep_auto) {
            voice_update_sweep(voice, 1);
        }
    }
}

int render_ticks_sweep(const RenderEngine *engine)
{
    for (int i = 0; i < RENDER_MAX_VOICES; i++) {
        const Voice *voice = &engine->voices[i];
        if (voice->active && !voice->sweep_auto && voice->sweep_counter < voice->sweep_length) {
            return 1;
        }
    }

    return 0;
}

//
// Frames
//

typedef struct {
    int volume;
    int volume_delta;
    int gains[RENDER_WAVE_CHANNELS][RENDER_OUTPUT_CHANNELS];
    int gain_deltas[RENDER_WAVE_CHANNELS][RENDER_OUTPUT_CHANNELS];
} FrameMix;

static float sweep_value(const Voice *voice)
{
    if (voice->sweep_pitch == 0.0f || voice->sweep_counter >= voice->sweep_length) {
        return 0.0f;
    }

    float remaining = (float)(voice->sweep_length - voice->sweep_counter);
    return voice->sweep_pitch * remaining / (float)voice->sweep_length;
}

static void ramp_volume(Voice *voice, uint16_t target, int samples, FrameMix *mix)
{
    int start = voice->ramp_start;
    int difference = (int)target - start;
    int step = (int16_t)(difference / samples);

    int other = step != 0 ? 1 : -1;
    int miss = abs(difference - samples * step);
    int other_miss = abs(difference - samples * other);
    if (miss >= other_miss) {
        step = other;
    }

    int end = start + samples * step;
    if (end < 0) {
        step = -start / samples;
    } else if (end > DSP_VOLUME_MAX) {
        step = (DSP_VOLUME_MAX - start) / samples;
    }

    if (step == 0 && voice->ramp_delta == 0) {
        start = target;
    }

    voice->ramp_delta = (int16_t)step;
    mix->volume = start;
    mix->volume_delta = step;
    voice->ramp_start = (uint16_t)(start + samples * step);
}

static uint16_t ramp_gain(uint16_t previous, uint16_t target, int samples, int *start, int *delta)
{
    int difference = (int)target - previous;
    *start = previous;
    *delta = difference / samples;
    if (target == 0 || *delta == 0) {
        return target;
    }

    return (uint16_t)(previous + samples * *delta);
}

static float lfo_sum(RenderEngine *engine, Voice *voice, int target)
{
    const LfoSettings *settings = engine->tracks[voice->track].lfos;
    float sum = target == LFO_TARGET_VOLUME ? 1.0f : 0.0f;
    for (int lfo = 0; lfo < RENDER_LFOS; lfo++) {
        if (settings[lfo].target != target) {
            continue;
        }

        float value =
            lfo_value(&voice->lfos[lfo], &settings[lfo], engine->system.smooth_lfo, &engine->random);
        if (target == LFO_TARGET_VOLUME) {
            sum *= ratios_decibel(value * LFO_DECIBELS);
        } else {
            sum += value;
        }
    }

    return sum;
}

static int voice_ended(const RenderSystem *system, const Voice *voice, float envelope)
{
    if (voice->envelope.status == ENVELOPE_RELEASE) {
        float decibels = envelope_decibels(&voice->envelope);
        int silent = system->stops_when_envelope_silent ? decibels < DB_MIN : envelope == 0.0f;
        if (silent) {
            return 1;
        }
    }

    return voice_input_done(&voice->inputs[0], system);
}

static float voice_pitch_ratio(RenderEngine *engine, Voice *voice, const Track *track)
{
    float semitones = (float)(voice->key - voice->original_key) + sweep_value(voice) + track->pitch;
    semitones += lfo_sum(engine, voice, LFO_TARGET_PITCH);

    if (!(semitones > -PITCH_LIMIT)) {
        semitones = -PITCH_LIMIT;
    } else if (semitones > PITCH_LIMIT) {
        semitones = PITCH_LIMIT;
    }

    return ratios_pitch((int)(semitones * PITCH_STEPS_PER_SEMITONE)) * voice->tune;
}

static void voice_advance(const RenderSystem *system, Voice *voice, const Track *track)
{
    if (voice->sweep_auto) {
        voice_update_sweep(voice, system->update_milliseconds);
    }

    for (int lfo = 0; lfo < RENDER_LFOS; lfo++) {
        lfo_update(&voice->lfos[lfo], &track->lfos[lfo], system->update_milliseconds);
    }

    envelope_update(&voice->envelope, system->update_milliseconds);
}

static void voice_set_ratio(const RenderSystem *system, Voice *voice, float ratio)
{
    float dsp_ratio = ratio * (float)((double)voice->waves[0]->sample_rate / system->sample_rate);
    if (!(dsp_ratio > 0.0f)) {
        dsp_ratio = 0.0f;
    } else if (dsp_ratio > RATIO_MAX) {
        dsp_ratio = RATIO_MAX;
    }

    voice->ratio = (uint32_t)(dsp_ratio * RATIO_ONE);
    if (system->filters_follow_pitch) {
        voice->filter_set = voice_input_filter_set(voice->interpolation, dsp_ratio);
    }
}

static void voice_ramp(const RenderSystem *system, Voice *voice, float before, float after, FrameMix *mix)
{
    uint16_t target = ratios_dsp_value(after, VOLUME_SCALE);
    if (system->ramps_envelope) {
        if (!voice->started) {
            voice->ramp_start = ratios_dsp_value(before, VOLUME_SCALE);
        }

        ramp_volume(voice, target, system->frame_samples, mix);
        return;
    }

    uint16_t previous = voice->started ? voice->ramp_start : target;
    voice->ramp_start = ramp_gain(previous, target, system->frame_samples, &mix->volume, &mix->volume_delta);
}

static void voice_pan(const RenderSystem *system, Voice *voice, float main_gain, float pan, FrameMix *mix)
{
    int stereo = voice->channels == RENDER_WAVE_CHANNELS;
    for (int channel = 0; channel < voice->channels; channel++) {
        float left, right;
        if (stereo && voice->pan_mode == RENDER_PAN_BALANCE) {
            left = channel == 0 ? ratios_pan(pan, voice->pan_curve) : 0.0f;
            right = channel == 1 ? ratios_pan(-pan, voice->pan_curve) : 0.0f;
        } else {
            float offset = stereo ? (channel == 0 ? -1.0f : 1.0f) : 0.0f;
            left = ratios_pan(pan + offset, voice->pan_curve);
            right = ratios_pan(-(pan + offset), voice->pan_curve);
        }

        VoiceInput *input = &voice->inputs[channel];
        uint16_t targets[RENDER_OUTPUT_CHANNELS] = {ratios_dsp_value(main_gain * left, DSP_ONE),
                                                    ratios_dsp_value(main_gain * right, DSP_ONE)};
        for (int side = 0; side < RENDER_OUTPUT_CHANNELS; side++) {
            uint16_t previous = voice->started ? input->gains[side] : targets[side];
            input->gains[side] = ramp_gain(previous, targets[side], system->frame_samples,
                                           &mix->gains[channel][side], &mix->gain_deltas[channel][side]);
        }
    }
}

static void voice_set_filters(const RenderSystem *system, Voice *voice, const Track *track)
{
    if (low_pass_set(&voice->low_pass, low_pass_frequency(1.0f + track->lpf))) {
        for (int channel = 0; channel < voice->channels; channel++) {
            voice->inputs[channel].lpf_y1 = 0.0f;
        }
    }

    // The 3DS turns a biquad filter off at the value 0
    int biquad_type = track->biquad_type;
    if (system->biquad_needs_value && !(track->biquad_value > 0.0f)) {
        biquad_type = BIQUAD_NONE;
    }

    if (biquad_set(&voice->biquad, biquad_type, track->biquad_value)) {
        for (int channel = 0; channel < voice->channels; channel++) {
            VoiceInput *input = &voice->inputs[channel];
            input->x1 = input->x2 = input->y1 = input->y2 = 0.0f;
        }
    }
}

static int voice_update(RenderEngine *engine, Voice *voice, FrameMix *mix)
{
    const RenderSystem *system = &engine->system;
    const Track *track = &engine->tracks[voice->track];
    float volume = voice->volume * track->gain * engine->main_volume * engine->sound_volume;
    float envelope_before = ratios_decibel(envelope_decibels(&voice->envelope));
    if (system->ramps_envelope) {
        envelope_before *= lfo_sum(engine, voice, LFO_TARGET_VOLUME);
    }

    if (voice_ended(system, voice, envelope_before)) {
        return 0;
    }

    float ratio = voice_pitch_ratio(engine, voice, track);
    float pan = voice->pan + track->pan + lfo_sum(engine, voice, LFO_TARGET_PAN);
    voice_advance(system, voice, track);
    float envelope_after = ratios_decibel(envelope_decibels(&voice->envelope));
    envelope_after *= lfo_sum(engine, voice, LFO_TARGET_VOLUME);

    voice_set_ratio(system, voice, ratio);
    voice_ramp(system, voice, volume * envelope_before, volume * envelope_after, mix);
    voice_pan(system, voice, track->main_gain, pan, mix);
    voice_set_filters(system, voice, track);
    voice->started = 1;
    return 1;
}

static void mix_channel(Voice *voice, int channel, const FrameMix *mix, int count, float *samples,
                        float *restrict out)
{
    VoiceInput *input = &voice->inputs[channel];
    for (int i = 0; i < count; i++) {
        samples[i] *= (float)(mix->volume + i * mix->volume_delta) / DSP_ONE;
    }

    if (voice->low_pass.on || voice->biquad.on) {
        const LowPass low_pass = voice->low_pass;
        const Biquad biquad = voice->biquad;
        float lpf_y1 = input->lpf_y1;
        float x1 = input->x1;
        float x2 = input->x2;
        float y1 = input->y1;
        float y2 = input->y2;
        for (int i = 0; i < count; i++) {
            float x = samples[i];
            if (low_pass.on) {
                x = low_pass.a0 * x + low_pass.b0 * lpf_y1;
                lpf_y1 = x;
            }

            if (biquad.on) {
                float y = biquad.b0 * x + biquad.b1 * x1 + biquad.b2 * x2 + biquad.a2 * y2 + biquad.a1 * y1;
                x2 = x1;
                x1 = x;
                y2 = y1;
                y1 = y;
                x = y;
            }

            samples[i] = x;
        }

        input->lpf_y1 = lpf_y1;
        input->x1 = x1;
        input->x2 = x2;
        input->y1 = y1;
        input->y2 = y2;
    }

    const int *gains = mix->gains[channel];
    const int *deltas = mix->gain_deltas[channel];
    for (int i = 0; i < count; i++) {
        out[RENDER_OUTPUT_CHANNELS * i] += samples[i] * (float)(gains[0] + i * deltas[0]);
        out[RENDER_OUTPUT_CHANNELS * i + 1] += samples[i] * (float)(gains[1] + i * deltas[1]);
    }
}

//
// JAudio2's voices
//

static int jaudio_update(RenderEngine *engine, Voice *voice)
{
    const RenderSystem *system = &engine->system;
    float envelope = 1.0f;
    if (!voice->jaudio.has_oscillators) {
        if (voice->started) {
            envelope_update(&voice->envelope, system->update_milliseconds);
        }

        float decibels = envelope_decibels(&voice->envelope);
        if (voice->envelope.status == ENVELOPE_RELEASE && decibels < DB_MIN) {
            return 0;
        }

        envelope = ratios_decibel(decibels);
    }

    if (voice_input_done(&voice->inputs[0], system)) {
        return 0;
    }

    float semitones = (float)(voice->key - voice->original_key) + sweep_value(voice);
    float pitch = voice->tune * ((float)voice->waves[0]->sample_rate / (float)system->sample_rate);
    voice->jaudio.note.volume = voice->volume * engine->sound_volume * engine->main_volume;
    const JaudioTrack *track = jaudio_voice_track(&voice->jaudio, &engine->tracks[voice->track].jaudio);
    JaudioFrame frame;
    if (!jaudio_voice_update(&voice->jaudio, track, &engine->jaudio, pitch, semitones, envelope, &frame)) {
        return 0;
    }

    if (voice->started && voice->sweep_auto) {
        voice_update_sweep(voice, 1);
    }

    voice->ratio = frame.ratio;
    voice->started = 1;
    return 1;
}

static void jaudio_mix_voice(RenderEngine *engine, Voice *voice, float *out)
{
    const int samples = engine->system.frame_samples;
    float resampled[RENDER_MAX_FRAME_SAMPLES];
    voice_input_resample(&voice->inputs[0], voice->waves[0], &engine->system, voice->filter_set, voice->ratio,
                         samples, resampled);
    jaudio_voice_mix(&voice->jaudio, &engine->jaudio, resampled, samples, out);
}

//
// Rendering
//

uint32_t render_frames(RenderEngine *engine, float *out, uint32_t frames, int until_silent,
                       int ended[RENDER_MAX_VOICES], uint32_t *ended_count)
{
    const float scale = 1.0f / (DSP_ONE * DSP_ONE);
    const int samples = engine->system.frame_samples;
    const int frame_values = RENDER_OUTPUT_CHANNELS * samples;
    float frame[RENDER_OUTPUT_CHANNELS * RENDER_MAX_FRAME_SAMPLES];
    *ended_count = 0;

    uint32_t rendered = 0;
    for (; rendered < frames && !(until_silent && engine->sounding == 0); rendered++) {
        memset(frame, 0, (size_t)frame_values * sizeof(float));
        for (int i = 0; i < RENDER_MAX_VOICES; i++) {
            Voice *voice = &engine->voices[i];
            if (!voice->active) {
                continue;
            }

            FrameMix mix;
            int jaudio = engine->system.jaudio;
            int jaudio1 = engine->system.jaudio1;
            int updated = jaudio1  ? render_jaudio1_update(engine, voice)
                          : jaudio ? jaudio_update(engine, voice)
                                   : voice_update(engine, voice, &mix);
            if (!updated) {
                voice->active = 0;
                engine->sounding--;
                ended[(*ended_count)++] = voice->id;
                continue;
            }

            if (jaudio1) {
                render_jaudio1_mix(engine, voice, frame);
                continue;
            }

            if (jaudio) {
                jaudio_mix_voice(engine, voice, frame);
                continue;
            }

            for (int channel = 0; channel < voice->channels; channel++) {
                float resampled[RENDER_MAX_FRAME_SAMPLES];
                voice_input_resample(&voice->inputs[channel], voice->waves[channel], &engine->system,
                                     voice->filter_set, voice->ratio, samples, resampled);
                mix_channel(voice, channel, &mix, samples, resampled, frame);
            }
        }

        float *destination = out + (size_t)rendered * (size_t)frame_values;
        for (int i = 0; i < frame_values; i++) {
            destination[i] = frame[i] * scale;
        }
    }

    return rendered;
}

int render_sounding(const RenderEngine *engine)
{
    return engine->sounding;
}

int render_frame_samples(const RenderEngine *engine)
{
    return engine->system.frame_samples;
}

int render_track_count(const RenderEngine *engine)
{
    return engine->track_count;
}

int render_plays_jaudio(const RenderEngine *engine)
{
    return engine->system.jaudio;
}
