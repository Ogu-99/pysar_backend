#include "jaudio/jaudio1_oscillator.h"

#include <math.h>
#include <string.h>

#define LEVEL_ONE                  32768.0f
#define UPDATES_PER_TICK           ((32028.5f / 80.0f) / 600.0f)
#define SHORTEST_RELEASE           1.0f
#define DIRECT_RELEASE_CURVE_SHIFT 14
#define DIRECT_RELEASE_CURVE_MASK  3
#define DIRECT_RELEASE_TICKS_MASK  0x3FFF

#define CURVE_SQUARE      1
#define CURVE_SQUARE_ROOT 2

#define MAX_POINTS_AN_UPDATE 4096

void jaudio1_oscillator_start(Jaudio1Oscillator *oscillator, const TableOscillatorData *data)
{
    memset(oscillator, 0, sizeof(*oscillator));
    oscillator->data = data;
    oscillator->state = JAUDIO1_STARTING;
}

static void begin_release(Jaudio1Oscillator *oscillator)
{
    const TableOscillatorData *data = oscillator->data;
    if (data->release != data->attack) {
        oscillator->index = 0;
        oscillator->counter = 0.0f;
        oscillator->target = oscillator->level;
    }

    if (data->release != NULL) {
        oscillator->state = JAUDIO1_RELEASE;
        return;
    }

    uint16_t release = oscillator->direct_release;
    float updates = (float)(release & DIRECT_RELEASE_TICKS_MASK) * UPDATES_PER_TICK;
    oscillator->state = JAUDIO1_DIRECT_RELEASE;
    oscillator->curve = (release >> DIRECT_RELEASE_CURVE_SHIFT) & DIRECT_RELEASE_CURVE_MASK;
    oscillator->counter = updates < SHORTEST_RELEASE ? SHORTEST_RELEASE : updates;
    oscillator->target = 0.0f;
    oscillator->step = (oscillator->target - oscillator->level) / oscillator->counter;
}

static float output(const Jaudio1Oscillator *oscillator, float value)
{
    return value * oscillator->data->scale + oscillator->data->vertex;
}

static float shaped(int curve, float value)
{
    switch (curve) {
        case CURVE_SQUARE:
            return value > 0.0f ? value * value : -value * value;
        case CURVE_SQUARE_ROOT:
            return value > 0.0f ? sqrtf(value) : -sqrtf(-value);
        default:
            return value;
    }
}

static int go_through(Jaudio1Oscillator *oscillator, const TablePoint *points, uint32_t count)
{
    for (int passed = 0; oscillator->counter <= 0.0f; passed++) {
        oscillator->level = oscillator->target;
        if (oscillator->state == JAUDIO1_DIRECT_RELEASE) {
            oscillator->state = JAUDIO1_STOPPED;
            return 0;
        }

        if (passed == MAX_POINTS_AN_UPDATE || oscillator->index >= count) {
            oscillator->state = JAUDIO1_HOLD;
            return 1;
        }

        const TablePoint *point = &points[oscillator->index];
        switch (point->mode) {
            case TABLE_MODE_LOOP:
                if (point->value < 0 || (uint32_t)point->value >= count) {
                    oscillator->state = JAUDIO1_HOLD;
                    return 1;
                }

                oscillator->index = (uint32_t)point->value;
                continue;

            case TABLE_MODE_STOP:
                oscillator->state = JAUDIO1_STOPPED;
                return 0;

            case TABLE_MODE_HOLD:
                oscillator->state = JAUDIO1_HOLD;
                return 1;

            default:
                break;
        }

        oscillator->curve = point->mode;
        oscillator->target = (float)point->value / LEVEL_ONE;
        oscillator->index++;
        if (point->time != 0) {
            oscillator->counter = (float)(uint16_t)point->time * UPDATES_PER_TICK;
            oscillator->step = (oscillator->target - oscillator->level) / oscillator->counter;
        }
    }

    return 0;
}

float jaudio1_oscillator_update(Jaudio1Oscillator *oscillator, float updates)
{
    const TableOscillatorData *data = oscillator->data;
    if (data == NULL) {
        return 1.0f;
    }

    if (oscillator->state == JAUDIO1_RELEASING) {
        begin_release(oscillator);
    }

    int releasing = oscillator->state == JAUDIO1_RELEASE;
    const TablePoint *points = releasing ? data->release : data->attack;
    uint32_t count = releasing ? data->release_count : data->attack_count;
    if (points == NULL && oscillator->state != JAUDIO1_DIRECT_RELEASE) {
        oscillator->level = 1.0f;
        return 1.0f;
    }

    if (oscillator->state == JAUDIO1_STOPPED) {
        return 1.0f;
    }

    if (oscillator->state == JAUDIO1_HOLD) {
        return output(oscillator, oscillator->level);
    }

    if (oscillator->state == JAUDIO1_STARTING) {
        oscillator->state = JAUDIO1_ATTACK;
        oscillator->index = 0;
        oscillator->counter = 0.0f;
        oscillator->target = 0.0f;
    }

    oscillator->counter -= data->rate * updates;
    if (go_through(oscillator, points, count)) {
        return output(oscillator, oscillator->level);
    }

    float value = oscillator->target - oscillator->step * oscillator->counter;
    oscillator->level = value;
    return output(oscillator, shaped(oscillator->curve, value));
}

void jaudio1_oscillator_release(Jaudio1Oscillator *oscillator)
{
    if (oscillator->data != NULL) {
        oscillator->state = JAUDIO1_RELEASING;
    }
}

int jaudio1_oscillator_stopped(const Jaudio1Oscillator *oscillator)
{
    return oscillator->data != NULL && oscillator->state == JAUDIO1_STOPPED;
}
