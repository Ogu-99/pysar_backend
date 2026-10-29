#ifndef PYSAR_CORE_LZ_H
#define PYSAR_CORE_LZ_H

#include <stddef.h>
#include <stdint.h>

#define LZ10 0x10
#define LZ11 0x11

typedef enum {
    LZ_OK = 0,
    LZ_NO_MEMORY = -1,
    LZ_TRUNCATED = -2,
    // A repeat starts before the start of the data.
    LZ_BAD_DISTANCE = -3,
    LZ_NOT_LZ = -4,
    LZ_TOO_LARGE = -5,
    LZ_OUTPUT_TOO_SMALL = -6,
} LzStatus;

int lz_header(const uint8_t *data, size_t size, int *kind, size_t *decompressed_size, size_t *header_size);

int lz_decompress(const uint8_t *data, size_t size, uint8_t *out, size_t out_size);

int lz11_compress(const uint8_t *data, size_t size, uint8_t **out, size_t *out_size);

#endif
