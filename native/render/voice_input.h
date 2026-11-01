#ifndef PYSAR_CORE_VOICE_INPUT_H
#define PYSAR_CORE_VOICE_INPUT_H

#include "render/render.h"
#include <stdint.h>


#define RATIO_FRACTION_BITS 16
#define RATIO_ONE           (1u << RATIO_FRACTION_BITS)
#define RATIO_MAX           65535.0f


#define SRC_TAPS 4

#define SINC_REACH 134
#define SINC_SPAN  (2 * SINC_REACH)

typedef struct {
    uint32_t next;      // the next sample to read
    uint32_t fraction;
    int finished;
    uint32_t silence_read;
    float history[SRC_TAPS];
    float window[SINC_SPAN];
    float lpf_y1;      // filter states
    float x1, x2, y1, y2;
    uint16_t gains[RENDER_OUTPUT_CHANNELS]; // The left and right gain at the start of the next frame
} VoiceInput;


void voice_input_build_tables(void);
int voice_input_filter_set(RenderInterpolation interpolation, float ratio);

void voice_input_start(VoiceInput *source, const RenderWave *wave, const RenderSystem *system);
int voice_input_done(const VoiceInput *source, const RenderSystem *system);

void voice_input_resample(VoiceInput *source, const RenderWave *wave, const RenderSystem *system,
                          int filter_set, uint32_t ratio, int samples, float *out);

#endif
