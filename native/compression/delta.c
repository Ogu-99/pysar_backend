#include "compression/delta.h"

#include <stdlib.h>
#include <string.h>

// Base blocks of this size are indexed. Data is matched against them at every offset, so moved
// content is found wherever an edit shifted it. Smaller blocks find shorter matches but cost a larger index.
#define BLOCK      512
#define MULTIPLIER 0x9E3779B97F4A7C15ULL
#define EMPTY      SIZE_MAX

typedef struct {
    uint64_t hash;
    size_t position;
} Entry;

typedef struct {
    Entry *entries;
    size_t mask;
} Index;

typedef struct {
    uint8_t *data;
    size_t size;
    size_t capacity;
} Output;

static uint64_t block_hash(const uint8_t *block)
{
    uint64_t hash = 0;
    for (size_t i = 0; i < BLOCK; i++) {
        hash = hash * MULTIPLIER + block[i];
    }
    return hash;
}

static size_t slot_of(const Index *index, uint64_t hash)
{
    // The low bits of a polynomial hash mix poorly. The high bits pick the slot.
    return (size_t)(hash >> 32) & index->mask;
}

static int index_base(Index *index, const uint8_t *base, size_t base_size)
{
    size_t blocks = base_size / BLOCK;
    size_t capacity = 16;
    while (capacity < blocks * 2) {
        capacity *= 2;
    }
    index->entries = malloc(capacity * sizeof(Entry));
    if (index->entries == NULL) {
        return DELTA_NO_MEMORY;
    }
    index->mask = capacity - 1;
    for (size_t i = 0; i < capacity; i++) {
        index->entries[i].position = EMPTY;
    }

    for (size_t block = 0; block < blocks; block++) {
        size_t position = block * BLOCK;
        uint64_t hash = block_hash(base + position);
        size_t slot = slot_of(index, hash);
        int known = 0;
        while (index->entries[slot].position != EMPTY) {
            const Entry *entry = &index->entries[slot];
            // Repeated content, like silence, is indexed once
            if (entry->hash == hash && memcmp(base + entry->position, base + position, BLOCK) == 0) {
                known = 1;
                break;
            }
            slot = (slot + 1) & index->mask;
        }
        if (!known) {
            index->entries[slot].hash = hash;
            index->entries[slot].position = position;
        }
    }
    return DELTA_OK;
}

static size_t find(const Index *index, uint64_t hash, const uint8_t *base, const uint8_t *window)
{
    size_t slot = slot_of(index, hash);
    while (index->entries[slot].position != EMPTY) {
        const Entry *entry = &index->entries[slot];
        if (entry->hash == hash && memcmp(base + entry->position, window, BLOCK) == 0) {
            return entry->position;
        }
        slot = (slot + 1) & index->mask;
    }
    return EMPTY;
}

static int reserve(Output *output, size_t extra)
{
    if (output->size + extra <= output->capacity) {
        return DELTA_OK;
    }
    size_t capacity = output->capacity > 0 ? output->capacity : 4096;
    while (capacity < output->size + extra) {
        capacity *= 2;
    }
    uint8_t *data = realloc(output->data, capacity);
    if (data == NULL) {
        return DELTA_NO_MEMORY;
    }
    output->data = data;
    output->capacity = capacity;
    return DELTA_OK;
}

static int put_varint(Output *output, uint64_t value)
{
    if (reserve(output, 10) != DELTA_OK) {
        return DELTA_NO_MEMORY;
    }
    while (value >= 0x80) {
        output->data[output->size++] = (uint8_t)(value | 0x80);
        value >>= 7;
    }
    output->data[output->size++] = (uint8_t)value;
    return DELTA_OK;
}

static int put_add(Output *output, const uint8_t *bytes, size_t length)
{
    if (put_varint(output, (uint64_t)length << 1) != DELTA_OK || reserve(output, length) != DELTA_OK) {
        return DELTA_NO_MEMORY;
    }
    memcpy(output->data + output->size, bytes, length);
    output->size += length;
    return DELTA_OK;
}

static int put_copy(Output *output, size_t from, size_t length, size_t *expected)
{
    // Offsets count from the end of the previous copy. Copies in a row then take a byte or two.
    uint64_t zigzag;
    if (from >= *expected) {
        zigzag = (uint64_t)(from - *expected) << 1;
    } else {
        zigzag = ((uint64_t)(*expected - from - 1) << 1) | 1;
    }
    *expected = from + length;
    if (put_varint(output, ((uint64_t)length << 1) | 1) != DELTA_OK || put_varint(output, zigzag) != DELTA_OK) {
        return DELTA_NO_MEMORY;
    }
    return DELTA_OK;
}

int delta_encode(const uint8_t *base, size_t base_size, const uint8_t *data, size_t size, uint8_t **out,
                 size_t *out_size)
{
    Index index = {NULL, 0};
    Output output = {NULL, 0, 0};
    int status = index_base(&index, base, base_size);
    if (status != DELTA_OK) {
        return status;
    }

    // Removes the outgoing byte from the rolling hash: MULTIPLIER to the power BLOCK - 1
    uint64_t top = 1;
    for (size_t i = 1; i < BLOCK; i++) {
        top *= MULTIPLIER;
    }

    size_t pending = 0;
    size_t expected = 0;
    size_t at = 0;
    uint64_t hash = 0;
    int hashed = 0;
    while (status == DELTA_OK && base_size >= BLOCK && at + BLOCK <= size) {
        if (!hashed) {
            hash = block_hash(data + at);
            hashed = 1;
        }
        size_t match = find(&index, hash, base, data + at);
        if (match == EMPTY) {
            if (at + BLOCK < size) {
                hash = (hash - data[at] * top) * MULTIPLIER + data[at + BLOCK];
            }
            at++;
            continue;
        }

        size_t start = at;
        size_t from = match;
        while (start > pending && from > 0 && data[start - 1] == base[from - 1]) {
            start--;
            from--;
        }
        size_t end = at + BLOCK;
        size_t to = match + BLOCK;
        while (end < size && to < base_size && data[end] == base[to]) {
            end++;
            to++;
        }
        if (start > pending) {
            status = put_add(&output, data + pending, start - pending);
        }
        if (status == DELTA_OK) {
            status = put_copy(&output, from, end - start, &expected);
        }
        pending = at = end;
        hashed = 0;
    }
    if (status == DELTA_OK && pending < size) {
        status = put_add(&output, data + pending, size - pending);
    }

    free(index.entries);
    if (status != DELTA_OK) {
        free(output.data);
        return status;
    }
    *out = output.data;
    *out_size = output.size;
    return DELTA_OK;
}
