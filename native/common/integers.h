#ifndef PYSAR_CORE_INTEGERS_H
#define PYSAR_CORE_INTEGERS_H

#include <stddef.h>
#include <stdint.h>

static inline int64_t clamp16(int64_t value)
{
    if (value > INT16_MAX) {
        return INT16_MAX;
    }

    if (value < INT16_MIN) {
        return INT16_MIN;
    }

    return value;
}

/**
 * Shift the value right and round it down similar to the DSP.
 *
 * @param value The value to shift.
 * @param bits  The number of bits to shift value by.
 * @return shifted value.
 */
static inline int64_t shift_right(int64_t value, int bits)
{
    return value >= 0 ? value >> bits : ~(~value >> bits);
}

/**
 * Same as shift_right in theory, but requires value >= -2^62 and 1 <= bits <= 62.
 *
 * @param value The value to shift.
 * @param bits  The number of bits to shift value by.
 * @return shifted value.
 */
static inline int64_t shift_right_bounded(int64_t value, int bits)
{
    const uint64_t bias = UINT64_C(1) << 62;
    return (int64_t)(((uint64_t)value + bias) >> bits) - (int64_t)(bias >> bits);
}

static inline int64_t floor_divide(int64_t a, int64_t b)
{
    int64_t quotient = a / b;
    return a % b != 0 && a < 0 ? quotient - 1 : quotient;
}

static inline size_t min_size(size_t a, size_t b)
{
    return a < b ? a : b;
}

#endif
