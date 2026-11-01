#include "sequence/jai_clock.h"

// What a tick takes off the accumulator
#define TICK 1.0f

int jai_clock_next(JaiClockState *state, float step)
{
    float left = state->accumulator - TICK;
    if (left < TICK && step <= 0.0f) {
        return 0;
    }

    int64_t later = 0;
    while (left < TICK) {
        left = left + step;
        later++;
    }

    if (state->subframe > INT64_MAX - later) {
        return -1;
    }

    state->subframe += later;
    state->accumulator = left;
    return 1;
}

int64_t jai_clock_advance(JaiClockState *state, float step, int64_t ticks)
{
    int64_t moved = 0;
    while (moved < ticks) {
        int next = jai_clock_next(state, step);
        if (next < 0) {
            return -1;
        }

        if (!next) {
            break;
        }

        moved++;
    }

    return moved;
}

int64_t jai_clock_count(JaiClockState state, float step, int skip_next, int64_t most, int64_t limit)
{
    int64_t count = 0;
    if (!skip_next) {
        if (most <= 0 || state.subframe >= limit) {
            return 0;
        }

        count = 1;
    }

    while (count < most) {
        int next = jai_clock_next(&state, step);
        if (next < 0) {
            return -1;
        }

        if (!next || state.subframe >= limit) {
            break;
        }

        count++;
    }

    return count;
}
