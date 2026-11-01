#ifndef PYSAR_CORE_JAUDIO1_OSCILLATOR_H
#define PYSAR_CORE_JAUDIO1_OSCILLATOR_H

#include "jaudio/table_envelope.h"

#include <stdint.h>

typedef enum {
    JAUDIO1_STOPPED,
    JAUDIO1_STARTING,
    JAUDIO1_ATTACK,
    JAUDIO1_HOLD,
    JAUDIO1_RELEASING,
    JAUDIO1_RELEASE,
    JAUDIO1_DIRECT_RELEASE,
} Jaudio1OscillatorState;

typedef struct {
    const TableOscillatorData *data;
    Jaudio1OscillatorState state;
    float level;
    float target;
    float step;
    float counter;
    int curve;
    uint32_t index;
    uint16_t direct_release;
} Jaudio1Oscillator;


void jaudio1_oscillator_start(Jaudio1Oscillator *oscillator, const TableOscillatorData *data);
float jaudio1_oscillator_update(Jaudio1Oscillator *oscillator, float updates);
void jaudio1_oscillator_release(Jaudio1Oscillator *oscillator);
int jaudio1_oscillator_stopped(const Jaudio1Oscillator *oscillator);

#endif
