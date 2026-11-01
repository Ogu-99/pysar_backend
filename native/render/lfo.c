#include "render/lfo.h"

#include <math.h>
#include <string.h>

#define PI 3.14159265358979323846

#define LFO_STEPS            128
#define LFO_QUARTER          32
#define LFO_AMPLITUDE        127
#define SMOOTH_SINE_STEPS    256
#define SMOOTH_SINE_BITS     16
#define SMOOTH_SINE_SHIFT    (SMOOTH_SINE_BITS - 8)
#define SMOOTH_SINE_FRACTION 256.0f

#define SMOOTH_SINE_FRACTION_MASK ((1 << SMOOTH_SINE_SHIFT) - 1)

enum { LFO_SINE, LFO_TRIANGLE, LFO_SAW, LFO_SQUARE, LFO_RANDOM };

#define LFO_SQUARE_HALF 0.5f

#define LFO_PHASE_FULL 127.0f

#define RANDOM_MULTIPLIER 1664525u
#define RANDOM_INCREMENT  1013904223u
#define RANDOM_SHIFT      16
#define RANDOM_MAX        65535.0f

#define MILLISECONDS_PER_SECOND 1000.0f

static int lfo_quarter[LFO_QUARTER + 1];
static float smooth_sine_table[SMOOTH_SINE_STEPS + 1];

void lfo_build_tables(void)
{
    for (int i = 0; i <= LFO_QUARTER; i++) {
        lfo_quarter[i] = (int)floor(LFO_AMPLITUDE * sin(i * PI / (LFO_STEPS / 2)) + 0.5);
    }

    for (int i = 0; i <= SMOOTH_SINE_STEPS; i++) {
        smooth_sine_table[i] = (float)sin(2 * PI * i / SMOOTH_SINE_STEPS);
    }
}

void lfo_reset(Lfo *lfo)
{
    memset(lfo, 0, sizeof(*lfo));
    lfo->random_value = 1.0f;
}

// Wii's sine
static float stepped_sine(float position)
{
    int step = (int)(position * LFO_STEPS);
    int sine;
    if (step < LFO_QUARTER) {
        sine = lfo_quarter[step];
    } else if (step < LFO_STEPS / 2) {
        sine = lfo_quarter[LFO_STEPS / 2 - step];
    } else if (step < LFO_STEPS * 3 / 4) {
        sine = -lfo_quarter[step - LFO_STEPS / 2];
    } else {
        sine = -lfo_quarter[LFO_STEPS - step];
    }

    return (float)sine / LFO_AMPLITUDE;
}

// 3DS's sine
static float smooth_sine(float position)
{
    uint16_t index = (uint16_t)(position * (1 << SMOOTH_SINE_BITS));
    int step = index >> SMOOTH_SINE_SHIFT;
    float fraction = (float)(index & SMOOTH_SINE_FRACTION_MASK) / SMOOTH_SINE_FRACTION;
    float start = smooth_sine_table[step];
    return start + fraction * (smooth_sine_table[step + 1] - start);
}

static float triangle(float position)
{
    static const float slopes[] = {4.0f, -4.0f, -4.0f, 4.0f, 4.0f};
    static const float offsets[] = {0.0f, 2.0f, 2.0f, -4.0f, 0.0f};
    int quarter = (int)(position * 4);
    return slopes[quarter] * position + offsets[quarter];
}

static uint32_t next_random(uint32_t *state)
{
    *state = *state * RANDOM_MULTIPLIER + RANDOM_INCREMENT;
    return *state >> RANDOM_SHIFT;
}

float lfo_value(Lfo *lfo, const LfoSettings *settings, int smooth, uint32_t *random)
{
    if (settings->depth == 0.0f || lfo->delay_counter < settings->delay) {
        return 0.0f;
    }

    float position = lfo->counter;
    float value;
    switch (settings->curve) {
        case LFO_SINE:
            value = smooth ? smooth_sine(position) : stepped_sine(position);
            break;

        case LFO_TRIANGLE:
            value = triangle(position);
            break;

        case LFO_SAW:
            value = position;
            break;

        case LFO_SQUARE:
            value = position < LFO_SQUARE_HALF ? 0.0f : 1.0f;
            break;

        case LFO_RANDOM:
            if (lfo->new_cycle) {
                lfo->random_value = (float)next_random(random) / RANDOM_MAX;
            }

            value = lfo->random_value;
            break;

        default:
            value = 1.0f;
            break;
    }

    return value * settings->depth * (float)settings->range;
}

void lfo_update(Lfo *lfo, const LfoSettings *settings, int milliseconds)
{
    if (lfo->delay_counter < settings->delay) {
        if (lfo->delay_counter + (uint32_t)milliseconds <= settings->delay) {
            lfo->delay_counter += (uint32_t)milliseconds;
            return;
        }

        milliseconds -= (int)(settings->delay - lfo->delay_counter);
        lfo->delay_counter = settings->delay;
    }

    if (!(settings->speed > 0.0f)) {
        return;
    }

    if (!lfo->started) {
        lfo->counter = (float)settings->phase / LFO_PHASE_FULL;
        lfo->started = 1;
    }

    lfo->counter += settings->speed * (float)milliseconds / MILLISECONDS_PER_SECOND;
    lfo->new_cycle = lfo->counter >= 1.0f;
    lfo->counter -= (float)(int)lfo->counter;
}
