#ifndef PYSAR_CORE_RATIOS_H
#define PYSAR_CORE_RATIOS_H

#include <stdint.h>

#define DB_MIN (-90.4f)

#define PITCH_STEPS_PER_SEMITONE 256
#define SEMITONES_PER_OCTAVE     12
#define PITCH_LIMIT              (32.0f * SEMITONES_PER_OCTAVE)

#define DSP_ONE        32768.0f
#define VOLUME_SCALE   32767.0f
#define DSP_VOLUME_MAX 0xFFFF

void ratios_build_tables(void);


float ratios_decibel(float decibels);
float ratios_pitch(int pitch);
float ratios_pan(float pan, int curve);

uint16_t ratios_dsp_value(float value, float scale);

#endif
