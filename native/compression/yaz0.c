#include "compression/yaz0.h"

#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#define BYTE_BITS   8
#define BYTE_MASK   0xFF
#define NIBBLE_BITS 4
#define NIBBLE_MASK 0x0F
#define FLAG_BITS   8

#define MAGIC       "Yaz0"
#define MAGIC_SIZE  4
#define SIZE_OFFSET 4
#define SIZE_BYTES  4
#define MAX_SIZE    0xFFFFFFFFu

#define WINDOW             4096
#define MIN_MATCH          3
#define SHORT_BIAS         2
#define SHORT_MAX          (NIBBLE_MASK + SHORT_BIAS)
#define LONG_MIN           (SHORT_MAX + 1)
#define MAX_MATCH          (LONG_MIN + BYTE_MASK)
#define SHORT_REPEAT_SIZE  2
#define LONG_REPEAT_SIZE   3
#define DISTANCE_HIGH_MASK 0x0F00

#define MAX_EXPANSION 88

#define LITERAL_BITS      (1 + BYTE_BITS)
#define SHORT_REPEAT_BITS (1 + SHORT_REPEAT_SIZE * BYTE_BITS)
#define LONG_REPEAT_BITS  (1 + LONG_REPEAT_SIZE * BYTE_BITS)

#define HASH_BITS       15
#define HASH_SIZE       (1u << HASH_BITS)
#define HASH_MULTIPLIER 2654435761u
#define HASH_SHIFT      (sizeof(uint32_t) * BYTE_BITS - HASH_BITS)
#define NO_POSITION     SIZE_MAX

typedef enum {
    PARSE_GREEDY,
    PARSE_LAZY,
    PARSE_OPTIMAL,
} Parse;

typedef struct {
    int chain_limit;
    size_t nice_length;
    Parse parse;
} Level;

// Levels 1 to 9, in order.
static const Level LEVELS[YAZ0_MAX_LEVEL] = {
    {4, 16, PARSE_GREEDY},           {16, 32, PARSE_GREEDY},           {16, 32, PARSE_LAZY},
    {64, 128, PARSE_LAZY},           {256, MAX_MATCH, PARSE_LAZY},     {64, MAX_MATCH, PARSE_OPTIMAL},
    {256, MAX_MATCH, PARSE_OPTIMAL}, {1024, MAX_MATCH, PARSE_OPTIMAL}, {4096, MAX_MATCH, PARSE_OPTIMAL},
};

//
// Decompressing
//

static size_t read_be(const uint8_t *data, int count)
{
    size_t value = 0;
    for (int i = 0; i < count; i++) {
        value = value << BYTE_BITS | data[i];
    }

    return value;
}

int yaz0_header(const uint8_t *data, size_t size, size_t *decompressed_size)
{
    if (size < YAZ0_HEADER_SIZE || memcmp(data, MAGIC, MAGIC_SIZE) != 0) {
        return YAZ0_NOT_YAZ0;
    }

    size_t length = read_be(data + SIZE_OFFSET, SIZE_BYTES);
    if (length / MAX_EXPANSION > size - YAZ0_HEADER_SIZE) {
        return YAZ0_TRUNCATED;
    }

    *decompressed_size = length;
    return YAZ0_OK;
}

int yaz0_decompress(const uint8_t *data, size_t size, uint8_t *out, size_t out_size)
{
    size_t length;
    int status = yaz0_header(data, size, &length);
    if (status != YAZ0_OK) {
        return status;
    }

    if (length > out_size) {
        return YAZ0_OUTPUT_TOO_SMALL;
    }

    size_t position = YAZ0_HEADER_SIZE;
    size_t written = 0;
    while (written < length) {
        if (position >= size) {
            return YAZ0_TRUNCATED;
        }

        uint8_t flags = data[position++];
        for (int bit = FLAG_BITS - 1; bit >= 0 && written < length; bit--) {
            if ((flags >> bit) & 1) {
                if (position >= size) {
                    return YAZ0_TRUNCATED;
                }

                out[written++] = data[position++];
                continue;
            }

            if (size - position < SHORT_REPEAT_SIZE) {
                return YAZ0_TRUNCATED;
            }

            size_t first = data[position];
            size_t distance = ((first & NIBBLE_MASK) << BYTE_BITS | data[position + 1]) + 1;
            size_t count = (first >> NIBBLE_BITS) + SHORT_BIAS;
            position += SHORT_REPEAT_SIZE;
            if (first >> NIBBLE_BITS == 0) {
                if (position >= size) {
                    return YAZ0_TRUNCATED;
                }

                count = (size_t)data[position++] + LONG_MIN;
            }

            if (distance > written) {
                return YAZ0_BAD_DISTANCE;
            }

            for (size_t i = 0; i < count && written < length; i++) {
                out[written] = out[written - distance];
                written++;
            }
        }
    }

    return YAZ0_OK;
}

//
// Finding repeats
//

typedef struct {
    const uint8_t *data;
    size_t size;
    int chain_limit;
    size_t nice_length;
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
    if (most > MAX_MATCH) {
        most = MAX_MATCH;
    }

    size_t enough = matcher->nice_length < most ? matcher->nice_length : most;
    const uint8_t *here = matcher->data + position;
    size_t best = 0;
    size_t candidate = matcher->head[hash_at(matcher, position)];
    for (int steps = 0;
         candidate != NO_POSITION && position - candidate <= WINDOW && steps < matcher->chain_limit;
         steps++) {
        const uint8_t *there = matcher->data + candidate;

        if (there[best] == here[best]) {
            size_t length = 0;
            while (length < most && there[length] == here[length]) {
                length++;
            }

            if (length > best) {
                best = length;
                *distance = position - candidate;
                if (best >= enough) {
                    break;
                }
            }
        }

        candidate = matcher->previous[candidate % WINDOW];
    }

    return best;
}

//
// Writing steps
//

typedef struct {
    uint8_t *buffer;
    size_t written;
    size_t flag_at;
    int steps_left;
} Emitter;

static void begin_step(Emitter *emitter)
{
    if (emitter->steps_left == 0) {
        emitter->flag_at = emitter->written++;
        emitter->buffer[emitter->flag_at] = 0;
        emitter->steps_left = FLAG_BITS;
    }

    emitter->steps_left--;
}

static void emit_literal(Emitter *emitter, uint8_t byte)
{
    begin_step(emitter);
    emitter->buffer[emitter->flag_at] =
        (uint8_t)(emitter->buffer[emitter->flag_at] | 1u << emitter->steps_left);
    emitter->buffer[emitter->written++] = byte;
}

static void emit_repeat(Emitter *emitter, size_t length, size_t distance)
{
    begin_step(emitter);
    size_t back = distance - 1;
    uint8_t far = (uint8_t)((back & DISTANCE_HIGH_MASK) >> BYTE_BITS);
    uint8_t near = (uint8_t)(back & BYTE_MASK);
    uint8_t *out = emitter->buffer + emitter->written;
    if (length <= SHORT_MAX) {
        out[0] = (uint8_t)((length - SHORT_BIAS) << NIBBLE_BITS | far);
        out[1] = near;
        emitter->written += SHORT_REPEAT_SIZE;
        return;
    }

    out[0] = far;
    out[1] = near;
    out[2] = (uint8_t)(length - LONG_MIN);
    emitter->written += LONG_REPEAT_SIZE;
}

//
// Parsing
//

static void compress_greedily(Matcher *matcher, Emitter *emitter, bool lazily)
{
    const uint8_t *data = matcher->data;
    size_t size = matcher->size;
    size_t position = 0;
    size_t length = 0;
    size_t distance = 0;
    bool found = false;
    while (position < size) {
        if (!found) {
            length = longest_match(matcher, position, &distance);
        }

        found = false;
        insert(matcher, position);
        if (length < MIN_MATCH) {
            emit_literal(emitter, data[position++]);
            continue;
        }

        if (lazily && length < matcher->nice_length && position + 1 < size) {
            size_t next_distance = 0;
            size_t next_length = longest_match(matcher, position + 1, &next_distance);
            if (next_length > length) {
                emit_literal(emitter, data[position++]);
                length = next_length;
                distance = next_distance;
                found = true;
                continue;
            }
        }

        emit_repeat(emitter, length, distance);
        for (size_t i = 1; i < length; i++) {
            insert(matcher, position + i);
        }

        position += length;
    }
}

static unsigned repeat_bits(size_t length)
{
    return length <= SHORT_MAX ? SHORT_REPEAT_BITS : LONG_REPEAT_BITS;
}

static int compress_optimally(Matcher *matcher, Emitter *emitter)
{
    size_t size = matcher->size;
    if (size >= SIZE_MAX / sizeof(uint64_t)) {
        return YAZ0_TOO_LARGE;
    }

    uint16_t *lengths = malloc((size > 0 ? size : 1) * sizeof(uint16_t));
    uint16_t *distances = malloc((size > 0 ? size : 1) * sizeof(uint16_t));
    uint64_t *costs = malloc((size + 1) * sizeof(uint64_t));
    if (lengths == NULL || distances == NULL || costs == NULL) {
        free(lengths);
        free(distances);
        free(costs);
        return YAZ0_NO_MEMORY;
    }

    for (size_t position = 0; position < size; position++) {
        size_t distance = 0;
        size_t length = longest_match(matcher, position, &distance);
        lengths[position] = (uint16_t)(length < MIN_MATCH ? 0 : length);
        distances[position] = (uint16_t)distance;
        insert(matcher, position);
    }

    costs[size] = 0;
    for (size_t position = size; position-- > 0;) {
        uint64_t best = costs[position + 1] + LITERAL_BITS;
        size_t picked = 0;
        for (size_t length = lengths[position]; length >= MIN_MATCH; length--) {
            uint64_t cost = costs[position + length] + repeat_bits(length);
            if (cost < best) {
                best = cost;
                picked = length;
            }
        }

        costs[position] = best;
        lengths[position] = (uint16_t)picked;
    }

    for (size_t position = 0; position < size;) {
        size_t length = lengths[position];
        if (length == 0) {
            emit_literal(emitter, matcher->data[position++]);
        } else {
            emit_repeat(emitter, length, distances[position]);
            position += length;
        }
    }

    free(lengths);
    free(distances);
    free(costs);
    return YAZ0_OK;
}

//
// Compressing
//

static void write_header(uint8_t *out, size_t size)
{
    memcpy(out, MAGIC, MAGIC_SIZE);
    for (int i = 0; i < SIZE_BYTES; i++) {
        out[SIZE_OFFSET + i] = (uint8_t)((size >> ((SIZE_BYTES - 1 - i) * BYTE_BITS)) & BYTE_MASK);
    }

    memset(out + SIZE_OFFSET + SIZE_BYTES, 0, YAZ0_HEADER_SIZE - SIZE_OFFSET - SIZE_BYTES);
}

int yaz0_compress(const uint8_t *data, size_t size, int level, uint8_t **out, size_t *out_size)
{
    if (level < YAZ0_MIN_LEVEL || level > YAZ0_MAX_LEVEL) {
        return YAZ0_BAD_LEVEL;
    }

    if (size > MAX_SIZE || size > SIZE_MAX - size / FLAG_BITS - YAZ0_HEADER_SIZE - 1) {
        return YAZ0_TOO_LARGE;
    }

    size_t capacity = YAZ0_HEADER_SIZE + size + size / FLAG_BITS + 1;
    const Level *settings = &LEVELS[level - YAZ0_MIN_LEVEL];
    uint8_t *buffer = malloc(capacity);
    Matcher matcher = {data,
                       size,
                       settings->chain_limit,
                       settings->nice_length,
                       malloc(HASH_SIZE * sizeof(size_t)),
                       malloc(WINDOW * sizeof(size_t))};
    int status = YAZ0_OK;
    if (buffer == NULL || matcher.head == NULL || matcher.previous == NULL) {
        status = YAZ0_NO_MEMORY;
        goto done;
    }

    for (size_t i = 0; i < HASH_SIZE; i++) {
        matcher.head[i] = NO_POSITION;
    }

    write_header(buffer, size);
    Emitter emitter = {buffer, YAZ0_HEADER_SIZE, 0, 0};
    if (settings->parse == PARSE_OPTIMAL) {
        status = compress_optimally(&matcher, &emitter);
    } else {
        compress_greedily(&matcher, &emitter, settings->parse == PARSE_LAZY);
    }

    if (status == YAZ0_OK) {
        *out = buffer;
        *out_size = emitter.written;
        buffer = NULL;
    }

done:
    free(buffer);
    free(matcher.head);
    free(matcher.previous);
    return status;
}
