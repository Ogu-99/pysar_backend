#include "render/low_pass.h"

#include <math.h>

#define PI 3.14159265358979323846

static const int lpf_frequencies[] = {80,   100,  128,  160,  200,  256,   320,   400,
                                      500,  640,  800,  1000, 1280, 1600,  2000,  2560,
                                      3200, 4000, 5120, 6400, 8000, 10240, 12800, 16000};
#define LPF_SCALE_LOWEST 0.135614381f
#define LPF_SCALE_STEP   (0.1f / 3.0f)
#define LPF_SCALE_OFF    0.9f

#define LPF_COEFFICIENT_SUM 0x7FFF
#define COEFFICIENT_ONE     32768.0f

#define FILTER_DESIGN_RATE 32000.0

int low_pass_frequency(float scale)
{
    if (scale < 0.0f) {
        scale = 0.0f;
    } else if (scale > 1.0f) {
        scale = 1.0f;
    }

    if (scale < LPF_SCALE_LOWEST) {
        return lpf_frequencies[0];
    }

    if (scale >= LPF_SCALE_OFF) {
        return LOW_PASS_OFF;
    }

    return lpf_frequencies[(int)((scale - LPF_SCALE_LOWEST) / LPF_SCALE_STEP)];
}

int low_pass_set(LowPass *filter, int frequency)
{
    if (frequency >= LOW_PASS_OFF) {
        filter->on = 0;
        return 0;
    }

    if (filter->on && filter->frequency == frequency) {
        return 0;
    }

    double c = 2 - cos(2 * PI * frequency / FILTER_DESIGN_RATE);
    int b0 = (int)((double)COEFFICIENT_ONE * (c - sqrt(c * c - 1)));
    int was_off = !filter->on;
    filter->on = 1;
    filter->frequency = frequency;
    filter->a0 = (float)(LPF_COEFFICIENT_SUM - b0) / COEFFICIENT_ONE;
    filter->b0 = (float)b0 / COEFFICIENT_ONE;
    return was_off;
}
