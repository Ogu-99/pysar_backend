#ifndef PYSAR_CORE_DELTA_H
#define PYSAR_CORE_DELTA_H

#include <stddef.h>
#include <stdint.h>

typedef enum {
    DELTA_OK = 0,
    DELTA_NO_MEMORY = -1,
} DeltaStatus;

// Write the instructions that rebuild data from base. formats/deltas.py documents their encoding.
// The caller frees *out.
int delta_encode(const uint8_t *base, size_t base_size, const uint8_t *data, size_t size, uint8_t **out,
                 size_t *out_size);

#endif
