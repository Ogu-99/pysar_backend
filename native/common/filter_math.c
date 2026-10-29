#include "common/filter_math.h"

#include <math.h>

#define PI 3.14159265358979323846

#define BLACKMAN_A0 0.42
#define BLACKMAN_A1 0.5
#define BLACKMAN_A2 0.08

#define BESSEL_TERMS 30

double normalized_sinc(double x)
{
    return x == 0 ? 1 : sin(PI * x) / (PI * x);
}

double blackman_window(double x, double width)
{
    double t = (x + width / 2) / width;
    if (t <= 0 || t >= 1) {
        return 0;
    }

    return BLACKMAN_A0 - BLACKMAN_A1 * cos(2 * PI * t) + BLACKMAN_A2 * cos(4 * PI * t);
}

static double bessel_i0(double x)
{
    double term = 1;
    double sum = 1;
    for (int k = 1; k <= BESSEL_TERMS; k++) {
        double factor = x / (2 * k);
        term *= factor * factor;
        sum += term;
    }

    return sum;
}

double kaiser_window(double x, double width, double beta)
{
    double t = 2 * x / width;
    if (t < -1 || t > 1) {
        return 0;
    }

    return bessel_i0(beta * sqrt(1 - t * t)) / bessel_i0(beta);
}
