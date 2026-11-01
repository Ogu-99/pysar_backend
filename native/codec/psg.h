#ifndef PYSAR_CORE_PSG_H
#define PYSAR_CORE_PSG_H

#include <stddef.h>
#include <stdint.h>

#define PSG_NOISE_PERIOD 32767

#define PSG_HIGH 0x7FFF
#define PSG_LOW  (-0x7FFF)

void psg_noise(size_t count, int16_t *out);

#endif
