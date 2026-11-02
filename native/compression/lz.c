#include "compression/lz.h"

#include <stdlib.h>

#define BYTE_BITS   8
#define BYTE_MASK   0xFF
#define NIBBLE_BITS 4
#define NIBBLE_MASK 0x0F
#define FLAG_BITS   8

#define SMALL_HEADER_SIZE 4
#define LARGE_HEADER_SIZE 8
#define SMALL_SIZE_BYTES  (SMALL_HEADER_SIZE - 1)
#define LARGE_SIZE_BYTES  (LARGE_HEADER_SIZE - SMALL_HEADER_SIZE)
#define LARGE_SIZE        (1u << (SMALL_SIZE_BYTES * BYTE_BITS))
#define MAX_SIZE          0xFFFFFFFFu

#define WINDOW    4096
#define MIN_MATCH 3

#define DISTANCE_HIGH_MASK 0x0F00

#define LZ10_REPEAT_SIZE 2
#define LZ10_MAX_LENGTH  (NIBBLE_MASK + MIN_MATCH)

#define SHORT_REPEAT_SIZE  2
#define MEDIUM_REPEAT_SIZE 3
#define LONG_REPEAT_SIZE   4
#define MEDIUM_LENGTH_BITS 8
#define LONG_LENGTH_BITS   16
#define SHORT_MAX          (NIBBLE_MASK + 1)
#define MEDIUM_MIN         (SHORT_MAX + 1)
#define MEDIUM_MAX         (MEDIUM_MIN + (1u << MEDIUM_LENGTH_BITS) - 1)
#define LONG_MIN           (MEDIUM_MAX + 1)
#define LONG_MAX           (LONG_MIN + (1u << LONG_LENGTH_BITS) - 1)
#define MEDIUM_INDICATOR   0
#define LONG_INDICATOR     1

#define LZ10_MAX_EXPANSION (LZ10_MAX_LENGTH / LZ10_REPEAT_SIZE)
#define LZ11_MAX_EXPANSION (LONG_MAX / LONG_REPEAT_SIZE)

#define HASH_BITS       15
#define HASH_SIZE       (1u << HASH_BITS)
#define HASH_MULTIPLIER 2654435761u
#define HASH_SHIFT      (sizeof(uint32_t) * BYTE_BITS - HASH_BITS)
#define CHAIN_LIMIT     256
#define NO_POSITION     SIZE_MAX

//
// Decompressing
//

static size_t read_le(const uint8_t *data, int count)
{
    size_t value = 0;
    for (int i = count - 1; i >= 0; i--) {
        value = value << BYTE_BITS | data[i];
    }

    return value;
}

int lz_header(const uint8_t *data, size_t size, int *kind, size_t *decompressed_size, size_t *header_size)
{
    if (size < SMALL_HEADER_SIZE || (data[0] != LZ10 && data[0] != LZ11)) {
        return LZ_NOT_LZ;
    }

    size_t length = read_le(data + 1, SMALL_SIZE_BYTES);
    size_t header = SMALL_HEADER_SIZE;
    if (length == 0) {
        if (size < LARGE_HEADER_SIZE) {
            return LZ_TRUNCATED;
        }

        length = read_le(data + SMALL_HEADER_SIZE, LARGE_SIZE_BYTES);
        header = LARGE_HEADER_SIZE;
    }

    // Broken data could otherwise have the caller allocate up to 4 GB
    size_t expansion = data[0] == LZ10 ? LZ10_MAX_EXPANSION : LZ11_MAX_EXPANSION;
    if (length / expansion > size - header) {
        return LZ_TRUNCATED;
    }

    *kind = data[0];
    *decompressed_size = length;
    *header_size = header;
    return LZ_OK;
}

static int read_repeat(int kind, const uint8_t *data, size_t available, size_t *length, size_t *distance)
{
    if (available < SHORT_REPEAT_SIZE) {
        return -1;
    }

    int first = data[0] >> NIBBLE_BITS;
    if (kind == LZ10) {
        *length = (size_t)first + MIN_MATCH;
        *distance = ((size_t)(data[0] & NIBBLE_MASK) << BYTE_BITS | data[1]) + 1;
        return LZ10_REPEAT_SIZE;
    }

    if (first == MEDIUM_INDICATOR) {
        if (available < MEDIUM_REPEAT_SIZE) {
            return -1;
        }

        *length =
            ((size_t)(data[0] & NIBBLE_MASK) << NIBBLE_BITS | (size_t)(data[1] >> NIBBLE_BITS)) + MEDIUM_MIN;
        *distance = ((size_t)(data[1] & NIBBLE_MASK) << BYTE_BITS | data[2]) + 1;
        return MEDIUM_REPEAT_SIZE;
    }

    if (first == LONG_INDICATOR) {
        if (available < LONG_REPEAT_SIZE) {
            return -1;
        }

        size_t high = (size_t)(data[0] & NIBBLE_MASK) << (BYTE_BITS + NIBBLE_BITS);
        *length = (high | (size_t)data[1] << NIBBLE_BITS | (size_t)(data[2] >> NIBBLE_BITS)) + LONG_MIN;
        *distance = ((size_t)(data[2] & NIBBLE_MASK) << BYTE_BITS | data[3]) + 1;
        return LONG_REPEAT_SIZE;
    }

    *length = (size_t)first + 1;
    *distance = ((size_t)(data[0] & NIBBLE_MASK) << BYTE_BITS | data[1]) + 1;
    return SHORT_REPEAT_SIZE;
}

int lz_decompress(const uint8_t *data, size_t size, uint8_t *out, size_t out_size)
{
    int kind;
    size_t length;
    size_t position;
    int status = lz_header(data, size, &kind, &length, &position);
    if (status != LZ_OK) {
        return status;
    }

    if (length > out_size) {
        return LZ_OUTPUT_TOO_SMALL;
    }

    size_t written = 0;
    while (written < length) {
        if (position >= size) {
            return LZ_TRUNCATED;
        }

        uint8_t flags = data[position++];
        for (int bit = FLAG_BITS - 1; bit >= 0 && written < length; bit--) {
            if (!((flags >> bit) & 1)) {
                if (position >= size) {
                    return LZ_TRUNCATED;
                }

                out[written++] = data[position++];
                continue;
            }

            size_t count;
            size_t distance;
            int used = read_repeat(kind, data + position, size - position, &count, &distance);
            if (used < 0) {
                return LZ_TRUNCATED;
            }

            position += (size_t)used;
            if (distance > written) {
                return LZ_BAD_DISTANCE;
            }

            for (size_t i = 0; i < count && written < length; i++) {
                out[written] = out[written - distance];
                written++;
            }
        }
    }

    return LZ_OK;
}

//
// Compressing
//

typedef struct {
    const uint8_t *data;
    size_t size;
    size_t *head;
    size_t *previous;
} Matcher;

static uint32_t hash_at(const Matcher *matcher, size_t position)
{
    const uint8_t *bytes = matcher->data + position;
    uint32_t key = (uint32_t)bytes[0] << (2 * BYTE_BITS) | (uint32_t)bytes[1] << BYTE_BITS | bytes[2];
    return (key * HASH_MULTIPLIER) >> HASH_SHIFT;
}

static void insert(Matcher *matcher, size_t position)
{
    if (position + MIN_MATCH > matcher->size) {
        return;
    }

    uint32_t hash = hash_at(matcher, position);
    matcher->previous[position % WINDOW] = matcher->head[hash];
    matcher->head[hash] = position;
}

static size_t longest_match(const Matcher *matcher, size_t position, size_t *distance)
{
    if (position + MIN_MATCH > matcher->size) {
        return 0;
    }

    size_t most = matcher->size - position;
    if (most > LONG_MAX) {
        most = LONG_MAX;
    }

    const uint8_t *here = matcher->data + position;
    size_t best = 0;
    size_t candidate = matcher->head[hash_at(matcher, position)];
    for (int steps = 0; candidate != NO_POSITION && position - candidate <= WINDOW && steps < CHAIN_LIMIT;
         steps++) {
        const uint8_t *there = matcher->data + candidate;
        size_t length = 0;
        while (length < most && there[length] == here[length]) {
            length++;
        }

        if (length > best) {
            best = length;
            *distance = position - candidate;
            if (best == most) {
                break;
            }
        }

        candidate = matcher->previous[candidate % WINDOW];
    }

    return best;
}

static size_t write_repeat(uint8_t *out, size_t length, size_t distance)
{
    size_t back = distance - 1;
    uint8_t far = (uint8_t)((back & DISTANCE_HIGH_MASK) >> BYTE_BITS);
    uint8_t near = (uint8_t)(back & BYTE_MASK);
    if (length <= SHORT_MAX) {
        out[0] = (uint8_t)((length - 1) << NIBBLE_BITS | far);
        out[1] = near;
        return SHORT_REPEAT_SIZE;
    }

    if (length <= MEDIUM_MAX) {
        size_t value = length - MEDIUM_MIN;
        out[0] = (uint8_t)(value >> NIBBLE_BITS);
        out[1] = (uint8_t)((value & NIBBLE_MASK) << NIBBLE_BITS | far);
        out[2] = near;
        return MEDIUM_REPEAT_SIZE;
    }

    size_t value = length - LONG_MIN;
    out[0] = (uint8_t)(LONG_INDICATOR << NIBBLE_BITS | value >> (BYTE_BITS + NIBBLE_BITS));
    out[1] = (uint8_t)((value >> NIBBLE_BITS) & BYTE_MASK);
    out[2] = (uint8_t)((value & NIBBLE_MASK) << NIBBLE_BITS | far);
    out[3] = near;
    return LONG_REPEAT_SIZE;
}

static void write_le(uint8_t *out, size_t value, int count)
{
    for (int i = 0; i < count; i++) {
        out[i] = (uint8_t)((value >> (i * BYTE_BITS)) & BYTE_MASK);
    }
}

static size_t write_header(uint8_t *out, size_t size)
{
    out[0] = LZ11;
    if (size > 0 && size < LARGE_SIZE) {
        write_le(out + 1, size, SMALL_SIZE_BYTES);
        return SMALL_HEADER_SIZE;
    }

    write_le(out + 1, 0, SMALL_SIZE_BYTES);
    write_le(out + SMALL_HEADER_SIZE, size, LARGE_SIZE_BYTES);
    return LARGE_HEADER_SIZE;
}

static size_t compress_into(Matcher *matcher, uint8_t *buffer)
{
    const uint8_t *data = matcher->data;
    size_t size = matcher->size;
    size_t written = write_header(buffer, size);
    size_t position = 0;
    while (position < size) {
        size_t flag_at = written++;
        uint8_t flags = 0;
        for (int bit = FLAG_BITS - 1; bit >= 0 && position < size; bit--) {
            size_t distance = 0;
            size_t length = longest_match(matcher, position, &distance);
            if (length < MIN_MATCH) {
                insert(matcher, position);
                buffer[written++] = data[position++];
                continue;
            }

            flags = (uint8_t)(flags | 1u << bit);
            written += write_repeat(buffer + written, length, distance);
            for (size_t i = 0; i < length; i++) {
                insert(matcher, position + i);
            }

            position += length;
        }

        buffer[flag_at] = flags;
    }

    return written;
}

int lz11_compress(const uint8_t *data, size_t size, uint8_t **out, size_t *out_size)
{
    if (size > MAX_SIZE || size > SIZE_MAX - size / FLAG_BITS - LARGE_HEADER_SIZE - 1) {
        return LZ_TOO_LARGE;
    }

    size_t capacity = LARGE_HEADER_SIZE + size + size / FLAG_BITS + 1;
    uint8_t *buffer = malloc(capacity);
    Matcher matcher = {data, size, malloc(HASH_SIZE * sizeof(size_t)), malloc(WINDOW * sizeof(size_t))};
    if (buffer == NULL || matcher.head == NULL || matcher.previous == NULL) {
        free(buffer);
        free(matcher.head);
        free(matcher.previous);
        return LZ_NO_MEMORY;
    }

    for (size_t i = 0; i < HASH_SIZE; i++) {
        matcher.head[i] = NO_POSITION;
    }

    size_t written = compress_into(&matcher, buffer);
    free(matcher.head);
    free(matcher.previous);
    *out = buffer;
    *out_size = written;
    return LZ_OK;
}
