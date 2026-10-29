#ifndef PYSAR_CORE_YAZ0_H
#define PYSAR_CORE_YAZ0_H

#include <stddef.h>
#include <stdint.h>

#define YAZ0_HEADER_SIZE 16

#define YAZ0_MIN_LEVEL 1
#define YAZ0_MAX_LEVEL 9

typedef enum {
    YAZ0_OK = 0,
    YAZ0_NO_MEMORY = -1,
    YAZ0_TRUNCATED = -2,
    YAZ0_BAD_DISTANCE = -3,
    YAZ0_NOT_YAZ0 = -4,
    YAZ0_TOO_LARGE = -5,
    YAZ0_BAD_LEVEL = -6,
    YAZ0_OUTPUT_TOO_SMALL = -7,
} Yaz0Status;

int yaz0_header(const uint8_t *data, size_t size, size_t *decompressed_size);
int yaz0_decompress(const uint8_t *data, size_t size, uint8_t *out, size_t out_size);
int yaz0_compress(const uint8_t *data, size_t size, int level, uint8_t **out, size_t *out_size);

#endif
