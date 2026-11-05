#ifndef PYSAR_CORE_JAUDIO2_OSCILLATOR_H
#define PYSAR_CORE_JAUDIO2_OSCILLATOR_H

#include "jaudio/oscillator_data.h"

typedef enum {
    JAUDIO2_OSC_STOPPED,
    JAUDIO2_OSC_ATTACK,
    JAUDIO2_OSC_HOLD,
    JAUDIO2_OSC_RELEASE,
    JAUDIO2_OSC_DIRECT_RELEASE,
} Jaudio2OscillatorState;

typedef struct {
    TableOscillatorData data;
    int valid;
    Jaudio2OscillatorState state;
    float counter;
    float level;
    float from;
    float to;
    uint32_t index;
    int curve;
    uint16_t direct_release;
    uint16_t stop_release;
} Jaudio2Oscillator;

void jaudio2_oscillator_start(Jaudio2Oscillator *envelope, const TableOscillatorData *data);
void jaudio2_oscillator_update(Jaudio2Oscillator *envelope);
void jaudio2_oscillator_advance(Jaudio2Oscillator *envelope, float ticks);
void jaudio2_oscillator_release(Jaudio2Oscillator *envelope);
float jaudio2_oscillator_value(const Jaudio2Oscillator *envelope);
int jaudio2_oscillator_stopped(const Jaudio2Oscillator *envelope);

#endif
