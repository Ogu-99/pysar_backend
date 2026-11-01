#ifndef PYSAR_CORE_LFO_H
#define PYSAR_CORE_LFO_H

#include <stdint.h>


#define LFO_TARGET_PITCH  0
#define LFO_TARGET_VOLUME 1
#define LFO_TARGET_PAN    2

#define LFO_DECIBELS 6.0f

#define LFO_PERIOD_HZ 100.0f

#define LFO_RANDOM_SEED 0x12345678u

typedef struct {
    float depth;
    float speed;
    uint32_t delay;
    int range;
    int target;
    int curve;
    int phase;
} LfoSettings;

typedef struct {
    float counter;
    int started;
    int new_cycle;
    float random_value;
    uint32_t delay_counter;
} Lfo;


void lfo_build_tables(void);
void lfo_reset(Lfo *lfo);
float lfo_value(Lfo *lfo, const LfoSettings *settings, int smooth, uint32_t *random);
void lfo_update(Lfo *lfo, const LfoSettings *settings, int milliseconds);

#endif
