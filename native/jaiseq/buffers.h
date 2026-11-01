#ifndef PYSAR_CORE_JAISEQ_BUFFERS_H
#define PYSAR_CORE_JAISEQ_BUFFERS_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint8_t *data;
    size_t size;
    size_t capacity;
} JaiBytes;

int jai_bytes_reserve(JaiBytes *bytes, size_t more);
int jai_bytes_append(JaiBytes *bytes, const void *data, size_t size);
void jai_bytes_free(JaiBytes *bytes);
int jai_bytes_copy(JaiBytes *to, const JaiBytes *from);

typedef struct {
    uint8_t *data;
    size_t count;
    size_t capacity;
    size_t item_size;
} JaiArray;

void jai_array_init(JaiArray *array, size_t item_size);
void *jai_array_push(JaiArray *array);
void jai_array_free(JaiArray *array);
int jai_array_copy(JaiArray *to, const JaiArray *from);

#define JAI_AT(array, type, index) (((type *)(array).data)[(index)])

typedef struct {
    uint64_t hash;
    uint64_t offset;
    uint64_t size;
    int64_t value;
} JaiKeySlot;

typedef struct {
    JaiKeySlot *slots;
    size_t capacity;
    size_t count;
    JaiBytes keys;
} JaiKeyMap;

void jai_key_map_init(JaiKeyMap *map);
int64_t jai_key_map_get(const JaiKeyMap *map, const uint8_t *key, size_t size);
int64_t jai_key_map_put(JaiKeyMap *map, const uint8_t *key, size_t size, int64_t value, int *added);
int64_t jai_key_map_put2(JaiKeyMap *map, const uint8_t *first, size_t first_size, const uint8_t *second,
                         size_t second_size, int64_t value, int *added);
void jai_key_map_clear(JaiKeyMap *map);
void jai_key_map_free(JaiKeyMap *map);
int jai_key_map_copy(JaiKeyMap *to, const JaiKeyMap *from);
const uint8_t *jai_key_map_key(const JaiKeyMap *map, int64_t slot, size_t *size);

static inline int64_t jai_key_map_value(const JaiKeyMap *map, int64_t slot)
{
    return map->slots[slot].value;
}

typedef struct {
    int64_t *keys;
    int64_t *values;
    uint8_t *used;
    size_t capacity;
    size_t count;
} JaiIntMap;

void jai_int_map_init(JaiIntMap *map);
int jai_int_map_get(const JaiIntMap *map, int64_t key, int64_t *value);
int jai_int_map_set(JaiIntMap *map, int64_t key, int64_t value);
void jai_int_map_remove(JaiIntMap *map, int64_t key);
void jai_int_map_clear(JaiIntMap *map);
void jai_int_map_free(JaiIntMap *map);
int jai_int_map_copy(JaiIntMap *to, const JaiIntMap *from);

uint64_t jai_hash(const uint8_t *data, size_t size);

typedef struct {
    int64_t a;
    double f;
    int64_t b;
} JaiHeapItem;

typedef struct {
    JaiHeapItem *items;
    size_t count;
    size_t capacity;
} JaiHeap;

int jai_heap_push(JaiHeap *heap, JaiHeapItem item);
JaiHeapItem jai_heap_pop(JaiHeap *heap);
void jai_heap_free(JaiHeap *heap);
int jai_heap_copy(JaiHeap *to, const JaiHeap *from);

#endif
