#ifndef PYSAR_CORE_FILTER_MATH_H
#define PYSAR_CORE_FILTER_MATH_H

double normalized_sinc(double x);
double blackman_window(double x, double width);
double kaiser_window(double x, double width, double beta);

#endif
