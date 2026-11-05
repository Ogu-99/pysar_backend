#include "jaudio/jaudio2_tables.h"
#include "common/filter_math.h"
#include <math.h>

#define PI 3.14159265358979323846

enum { CURVE_LINEAR, CURVE_SQUARE, CURVE_SQ_ROOT, CURVE_SAMPLE_CELL };

#define SIX_DIGITS 100000.0

static const float SAMPLE_CELL_CURVE[JAUDIO2_CURVE_STEPS + 1] = {
    1.0f,       0.970489f,  0.781274f,  0.546281f,  0.399792f,  0.289315f,  0.212104f,   0.157476f, 0.112613f,
    0.0817896f, 0.0579852f, 0.0436415f, 0.0308237f, 0.0237129f, 0.0152593f, 0.00915555f, 0.0f,
};

#define FILTER_TAPS   (JAUDIO2_RESAMPLING_PHASES * JAUDIO2_RESAMPLING_TAPS)
#define FILTER_CUTOFF (1.0 / 85.0)
#define FILTER_BETA   7.0
#define FILTER_GAIN   32767.0

#define SINE_SCALE 32767.5

static Jaudio2Tables tables;

static float six_digits(double value)
{
    if (value <= 0) {
        return 0.0f;
    }

    double scale = 1;
    while (value * scale < SIX_DIGITS) {
        scale *= 10;
    }

    double scaled = value * scale;
    double rounded = floor(scaled + 0.5);
    if (rounded - scaled == 0.5 && floor(rounded / 2) * 2 != rounded) {
        rounded -= 1;
    }

    return (float)(rounded / scale);
}

static void build_curves(void)
{
    for (int step = 0; step <= JAUDIO2_CURVE_STEPS; step++) {
        double rest = (double)(JAUDIO2_CURVE_STEPS - step) / JAUDIO2_CURVE_STEPS;
        tables.curves[CURVE_LINEAR][step] = six_digits(rest);
        tables.curves[CURVE_SQUARE][step] = six_digits(sqrt(rest));
        tables.curves[CURVE_SQ_ROOT][step] = six_digits(rest * rest);
        tables.curves[CURVE_SAMPLE_CELL][step] = SAMPLE_CELL_CURVE[step];
    }
}

static void build_resampling_filter(void)
{
    double taps[FILTER_TAPS];
    double sum = 0;
    for (int n = 0; n < FILTER_TAPS; n++) {
        double x = n - (FILTER_TAPS - 1) / 2.0;
        taps[n] = normalized_sinc(FILTER_CUTOFF * x) * kaiser_window(x, FILTER_TAPS - 1, FILTER_BETA);
        sum += taps[n];
    }

    double scale = FILTER_GAIN * JAUDIO2_RESAMPLING_PHASES / sum;
    for (int phase = 0; phase < JAUDIO2_RESAMPLING_PHASES; phase++) {
        for (int tap = 0; tap < JAUDIO2_RESAMPLING_TAPS; tap++) {
            int n = tap * JAUDIO2_RESAMPLING_PHASES + JAUDIO2_RESAMPLING_PHASES - 1 - phase;
            tables.resampling[phase][tap] = (int16_t)floor(taps[n] * scale + 0.5);
        }
    }
}

static void build_sine(void)
{
    for (int step = 0; step < JAUDIO2_SINE_STEPS; step++) {
        double angle = step * PI / (2 * JAUDIO2_SINE_STEPS);
        tables.sine[step] = (int16_t)floor(SINE_SCALE * sin(angle));
    }
}

void jaudio2_tables_build(void)
{
    build_curves();
    build_resampling_filter();
    build_sine();
}

const Jaudio2Tables *jaudio2_tables(void)
{
    return &tables;
}
