#ifndef PYSAR_CORE_JAUDIO2_TABLES_H
#define PYSAR_CORE_JAUDIO2_TABLES_H

#include <stdint.h>

#define JAUDIO2_CURVES      4
#define JAUDIO2_CURVE_STEPS 16

#define JAUDIO2_RESAMPLING_PHASES 64
#define JAUDIO2_RESAMPLING_TAPS   4

#define JAUDIO2_SINE_STEPS 128

typedef struct {
    float curves[JAUDIO2_CURVES][JAUDIO2_CURVE_STEPS + 1];
    int16_t resampling[JAUDIO2_RESAMPLING_PHASES][JAUDIO2_RESAMPLING_TAPS];
    int16_t sine[JAUDIO2_SINE_STEPS];
} Jaudio2Tables;

void jaudio2_tables_build(void);

const Jaudio2Tables *jaudio2_tables(void);

#endif
