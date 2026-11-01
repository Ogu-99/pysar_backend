#ifndef PYSAR_CORE_JAUDIO_TABLES_H
#define PYSAR_CORE_JAUDIO_TABLES_H

#include <stdint.h>

#define JAUDIO_CURVES      4
#define JAUDIO_CURVE_STEPS 16

#define JAUDIO_RESAMPLING_PHASES 64
#define JAUDIO_RESAMPLING_TAPS   4

#define JAUDIO_SINE_STEPS 128

typedef struct {
    float curves[JAUDIO_CURVES][JAUDIO_CURVE_STEPS + 1];
    int16_t resampling[JAUDIO_RESAMPLING_PHASES][JAUDIO_RESAMPLING_TAPS];
    int16_t sine[JAUDIO_SINE_STEPS];
} JaudioTables;

void jaudio_tables_build(void);

const JaudioTables *jaudio_tables(void);

#endif
