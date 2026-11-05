#ifndef PYSAR_CORE_JAUDIO_SHARED_H
#define PYSAR_CORE_JAUDIO_SHARED_H

#include <stdint.h>

#define JAUDIO_OSCILLATORS      2
#define JAUDIO_MIX_LINES        6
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
    int bus;
    int current;
    int target;
} JaudioLine;

typedef struct {
    float volume;
    float pan;
    float fx_mix;
    float dolby;
} JaudioNote;

typedef struct {
    uint32_t ratio;
} JaudioFrame;

void jaudio_track_reset(JaudioTrack *track);
void jaudio_track_set(JaudioTrack *track, JaudioTrackParameter parameter, int line, int value);
void jaudio_mix_lines(JaudioLine lines[JAUDIO_MIX_LINES], int dsp, float scale, const float *samples, int count,
                      float *out);
float jaudio_output_scale(float scale, float output_gain);

int64_t jaudio_ramp_side(int dsp, float scale, const float *samples, const int64_t *whole, int count, int current,
                         int delta, float *out);
void jaudio_whole_samples(int dsp, const float *samples, int count, int64_t *whole);

#endif
