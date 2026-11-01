#ifndef PYSAR_CORE_JAI_CLOCK_H
#define PYSAR_CORE_JAI_CLOCK_H

#include <stdint.h>

typedef struct {
    int64_t subframe;
    float accumulator;
} JaiClockState;

// Each operation returns -1 if a sub-frame would overflow int64_t.
int jai_clock_next(JaiClockState *state, float step);
int64_t jai_clock_advance(JaiClockState *state, float step, int64_t ticks);
int64_t jai_clock_count(JaiClockState state, float step, int skip_next, int64_t most, int64_t limit);

#endif
