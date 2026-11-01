#include "jaiseq/buffers.h"
#include <stdlib.h>
#include <string.h>

#define FIRST_CAPACITY 16

static size_t grown(size_t capacity, size_t needed)
{
    size_t size = capacity ? capacity : FIRST_CAPACITY;
    while (size < needed) {
        size *= 2;
    }

    return size;
}

//
// Bytes
//

int jai_bytes_reserve(JaiBytes *bytes, size_t more)
{
    size_t needed = bytes->size + more;
    if (needed <= bytes->capacity) {
        return 0;
    }

    size_t capacity = grown(bytes->capacity, needed);
    uint8_t *data = realloc(bytes->data, capacity);
    if (data == NULL) {
        return -1;
    }

    bytes->data = data;
    bytes->capacity = capacity;
    return 0;
}

int jai_bytes_append(JaiBytes *bytes, const void *data, size_t size)
{
    if (jai_bytes_reserve(bytes, size) < 0) {
        return -1;
    }

    if (size) {
        memcpy(bytes->data + bytes->size, data, size);
    }

    bytes->size += size;
    return 0;
}

void jai_bytes_free(JaiBytes *bytes)
{
    free(bytes->data);
    bytes->data = NULL;
    bytes->size = bytes->capacity = 0;
}

int jai_bytes_copy(JaiBytes *to, const JaiBytes *from)
{
    to->data = NULL;
    to->size = to->capacity = 0;
    return jai_bytes_append(to, from->data, from->size);
}

//
// Arrays
//

void jai_array_init(JaiArray *array, size_t item_size)
{
    array->data = NULL;
    array->count = array->capacity = 0;
    array->item_size = item_size;
}

void *jai_array_push(JaiArray *array)
{
    if (array->count == array->capacity) {
        size_t capacity = grown(array->capacity, array->count + 1);
        uint8_t *data = realloc(array->data, capacity * array->item_size);
        if (data == NULL) {
            return NULL;
        }

        array->data = data;
        array->capacity = capacity;
    }

    void *item = array->data + array->count * array->item_size;
    memset(item, 0, array->item_size);
    array->count++;
    return item;
}

void jai_array_free(JaiArray *array)
{
    free(array->data);
    array->data = NULL;
    array->count = array->capacity = 0;
}

int jai_array_copy(JaiArray *to, const JaiArray *from)
{
    jai_array_init(to, from->item_size);
    if (!from->count) {
        return 0;
    }

    to->data = malloc(from->count * from->item_size);
    if (to->data == NULL) {
        return -1;
    }

    memcpy(to->data, from->data, from->count * from->item_size);
    to->count = to->capacity = from->count;
    return 0;
}

//
// Hashing
//

uint64_t jai_hash(const uint8_t *data, size_t size)
{
    uint64_t hash = 0x9E3779B97F4A7C15ULL ^ (uint64_t)size;
    size_t index = 0;
    for (; index + 8 <= size; index += 8) {
        uint64_t word;
        memcpy(&word, data + index, sizeof(word));
        hash = (hash ^ word) * 0xFF51AFD7ED558CCDULL;
        hash ^= hash >> 29;
    }

    uint64_t rest = 0;
    for (size_t shift = 0; index < size; index++, shift += 8) {
        rest |= (uint64_t)data[index] << shift;
    }

    hash = (hash ^ rest) * 0xC4CEB9FE1A85EC53ULL;
    hash ^= hash >> 32;
    return hash ? hash : 1;
}

static uint64_t hash_number(int64_t key)
{
    uint64_t hash = (uint64_t)key;
    hash ^= hash >> 33;
    hash *= 0xFF51AFD7ED558CCDULL;
    hash ^= hash >> 33;
    hash *= 0xC4CEB9FE1A85EC53ULL;
    hash ^= hash >> 33;
    return hash;
}

//
// Maps of byte strings
//

void jai_key_map_init(JaiKeyMap *map)
{
    memset(map, 0, sizeof(*map));
}

static uint64_t hash_parts(const uint8_t *first, size_t first_size, const uint8_t *second, size_t second_size)
{
    uint64_t hash = jai_hash(second, second_size);
    if (first_size) {
        hash = (hash ^ jai_hash(first, first_size)) * 0x9E3779B97F4A7C15ULL;
        hash ^= hash >> 31;
    }

    return hash ? hash : 1;
}

static int64_t find_key(const JaiKeyMap *map, const uint8_t *first, size_t first_size, const uint8_t *second,
                        size_t second_size, uint64_t hash)
{
    if (!map->capacity) {
        return -1;
    }

    size_t size = first_size + second_size;
    size_t mask = map->capacity - 1;
    size_t slot = (size_t)hash & mask;
    while (map->slots[slot].hash) {
        const JaiKeySlot *item = &map->slots[slot];
        if (item->hash == hash && item->size == size) {
            const uint8_t *key = map->keys.data + item->offset;
            if ((first_size == 0 || memcmp(key, first, first_size) == 0) &&
                (second_size == 0 || memcmp(key + first_size, second, second_size) == 0)) {
                return (int64_t)slot;
            }
        }

        slot = (slot + 1) & mask;
    }

    return -1;
}

int64_t jai_key_map_get(const JaiKeyMap *map, const uint8_t *key, size_t size)
{
    int64_t slot = find_key(map, NULL, 0, key, size, hash_parts(NULL, 0, key, size));
    return slot < 0 ? -1 : map->slots[slot].value;
}

static int grow_key_map(JaiKeyMap *map)
{
    size_t capacity = map->capacity ? map->capacity * 2 : FIRST_CAPACITY;
    JaiKeySlot *slots = calloc(capacity, sizeof(JaiKeySlot));
    if (slots == NULL) {
        return -1;
    }

    size_t mask = capacity - 1;
    for (size_t old = 0; old < map->capacity; old++) {
        if (!map->slots[old].hash) {
            continue;
        }

        size_t slot = (size_t)map->slots[old].hash & mask;
        while (slots[slot].hash) {
            slot = (slot + 1) & mask;
        }

        slots[slot] = map->slots[old];
    }

    free(map->slots);
    map->slots = slots;
    map->capacity = capacity;
    return 0;
}

int64_t jai_key_map_put2(JaiKeyMap *map, const uint8_t *first, size_t first_size, const uint8_t *second,
                         size_t second_size, int64_t value, int *added)
{
    uint64_t hash = hash_parts(first, first_size, second, second_size);
    int64_t found = find_key(map, first, first_size, second, second_size, hash);
    if (found >= 0) {
        *added = 0;
        return found;
    }

    if ((map->count + 1) * 4 > map->capacity * 3 && grow_key_map(map) < 0) {
        return -1;
    }

    size_t offset = map->keys.size;
    if (jai_bytes_append(&map->keys, first, first_size) < 0 ||
        jai_bytes_append(&map->keys, second, second_size) < 0) {
        return -1;
    }

    size_t mask = map->capacity - 1;
    size_t slot = (size_t)hash & mask;
    while (map->slots[slot].hash) {
        slot = (slot + 1) & mask;
    }

    JaiKeySlot *item = &map->slots[slot];
    item->hash = hash;
    item->offset = offset;
    item->size = first_size + second_size;
    item->value = value;
    map->count++;
    *added = 1;
    return (int64_t)slot;
}

int64_t jai_key_map_put(JaiKeyMap *map, const uint8_t *key, size_t size, int64_t value, int *added)
{
    return jai_key_map_put2(map, NULL, 0, key, size, value, added);
}

void jai_key_map_clear(JaiKeyMap *map)
{
    if (map->capacity) {
        memset(map->slots, 0, map->capacity * sizeof(JaiKeySlot));
    }

    map->count = 0;
    map->keys.size = 0;
}

void jai_key_map_free(JaiKeyMap *map)
{
    free(map->slots);
    jai_bytes_free(&map->keys);
    memset(map, 0, sizeof(*map));
}

int jai_key_map_copy(JaiKeyMap *to, const JaiKeyMap *from)
{
    memset(to, 0, sizeof(*to));
    if (jai_bytes_copy(&to->keys, &from->keys) < 0) {
        return -1;
    }

    if (!from->capacity) {
        return 0;
    }

    to->slots = malloc(from->capacity * sizeof(JaiKeySlot));
    if (to->slots == NULL) {
        jai_key_map_free(to);
        return -1;
    }

    memcpy(to->slots, from->slots, from->capacity * sizeof(JaiKeySlot));
    to->capacity = from->capacity;
    to->count = from->count;
    return 0;
}

const uint8_t *jai_key_map_key(const JaiKeyMap *map, int64_t slot, size_t *size)
{
    *size = (size_t)map->slots[slot].size;
    return map->keys.data + map->slots[slot].offset;
}

//
// Maps of numbers with linear probing and deletion by shifting back
//

void jai_int_map_init(JaiIntMap *map)
{
    memset(map, 0, sizeof(*map));
}

static int64_t find_number(const JaiIntMap *map, int64_t key)
{
    if (!map->capacity) {
        return -1;
    }

    size_t mask = map->capacity - 1;
    size_t slot = (size_t)hash_number(key) & mask;
    while (map->used[slot]) {
        if (map->keys[slot] == key) {
            return (int64_t)slot;
        }

        slot = (slot + 1) & mask;
    }

    return -1;
}

int jai_int_map_get(const JaiIntMap *map, int64_t key, int64_t *value)
{
    int64_t slot = find_number(map, key);
    if (slot < 0) {
        return 0;
    }

    *value = map->values[slot];
    return 1;
}

static int grow_int_map(JaiIntMap *map)
{
    size_t capacity = map->capacity ? map->capacity * 2 : FIRST_CAPACITY;
    int64_t *keys = malloc(capacity * sizeof(int64_t));
    int64_t *values = malloc(capacity * sizeof(int64_t));
    uint8_t *used = calloc(capacity, 1);
    if (keys == NULL || values == NULL || used == NULL) {
        free(keys);
        free(values);
        free(used);
        return -1;
    }

    size_t mask = capacity - 1;
    for (size_t old = 0; old < map->capacity; old++) {
        if (!map->used[old]) {
            continue;
        }

        size_t slot = (size_t)hash_number(map->keys[old]) & mask;
        while (used[slot]) {
            slot = (slot + 1) & mask;
        }

        used[slot] = 1;
        keys[slot] = map->keys[old];
        values[slot] = map->values[old];
    }

    free(map->keys);
    free(map->values);
    free(map->used);
    map->keys = keys;
    map->values = values;
    map->used = used;
    map->capacity = capacity;
    return 0;
}

int jai_int_map_set(JaiIntMap *map, int64_t key, int64_t value)
{
    int64_t found = find_number(map, key);
    if (found >= 0) {
        map->values[found] = value;
        return 0;
    }

    if ((map->count + 1) * 4 > map->capacity * 3 && grow_int_map(map) < 0) {
        return -1;
    }

    size_t mask = map->capacity - 1;
    size_t slot = (size_t)hash_number(key) & mask;
    while (map->used[slot]) {
        slot = (slot + 1) & mask;
    }

    map->used[slot] = 1;
    map->keys[slot] = key;
    map->values[slot] = value;
    map->count++;
    return 0;
}

void jai_int_map_remove(JaiIntMap *map, int64_t key)
{
    int64_t found = find_number(map, key);
    if (found < 0) {
        return;
    }

    size_t mask = map->capacity - 1;
    size_t hole = (size_t)found;
    size_t slot = (hole + 1) & mask;
    while (map->used[slot]) {
        size_t home = (size_t)hash_number(map->keys[slot]) & mask;
        int stays = hole <= slot ? (hole < home && home <= slot) : (hole < home || home <= slot);
        if (!stays) {
            map->keys[hole] = map->keys[slot];
            map->values[hole] = map->values[slot];
            hole = slot;
        }

        slot = (slot + 1) & mask;
    }

    map->used[hole] = 0;
    map->count--;
}

void jai_int_map_clear(JaiIntMap *map)
{
    if (map->capacity) {
        memset(map->used, 0, map->capacity);
    }

    map->count = 0;
}

void jai_int_map_free(JaiIntMap *map)
{
    free(map->keys);
    free(map->values);
    free(map->used);
    memset(map, 0, sizeof(*map));
}

int jai_int_map_copy(JaiIntMap *to, const JaiIntMap *from)
{
    memset(to, 0, sizeof(*to));
    size_t capacity = from->capacity;
    if (!capacity) {
        return 0;
    }

    to->keys = malloc(capacity * sizeof(int64_t));
    to->values = malloc(capacity * sizeof(int64_t));
    to->used = malloc(capacity);
    if (to->keys == NULL || to->values == NULL || to->used == NULL) {
        jai_int_map_free(to);
        return -1;
    }

    memcpy(to->keys, from->keys, capacity * sizeof(int64_t));
    memcpy(to->values, from->values, capacity * sizeof(int64_t));
    memcpy(to->used, from->used, capacity);
    to->capacity = capacity;
    to->count = from->count;
    return 0;
}

//
// Heaps
//

static int less(const JaiHeapItem *one, const JaiHeapItem *other)
{
    if (one->a != other->a) {
        return one->a < other->a;
    }

    if (one->f != other->f) {
        return one->f < other->f;
    }

    return one->b < other->b;
}

int jai_heap_push(JaiHeap *heap, JaiHeapItem item)
{
    if (heap->count == heap->capacity) {
        size_t capacity = grown(heap->capacity, heap->count + 1);
        JaiHeapItem *items = realloc(heap->items, capacity * sizeof(JaiHeapItem));
        if (items == NULL) {
            return -1;
        }

        heap->items = items;
        heap->capacity = capacity;
    }

    size_t index = heap->count++;
    while (index > 0) {
        size_t parent = (index - 1) / 2;
        if (!less(&item, &heap->items[parent])) {
            break;
        }

        heap->items[index] = heap->items[parent];
        index = parent;
    }

    heap->items[index] = item;
    return 0;
}

JaiHeapItem jai_heap_pop(JaiHeap *heap)
{
    JaiHeapItem top = heap->items[0];
    JaiHeapItem last = heap->items[--heap->count];
    size_t index = 0;
    size_t count = heap->count;
    while (count) {
        size_t child = 2 * index + 1;
        if (child >= count) {
            break;
        }

        if (child + 1 < count && less(&heap->items[child + 1], &heap->items[child])) {
            child++;
        }

        if (!less(&heap->items[child], &last)) {
            break;
        }

        heap->items[index] = heap->items[child];
        index = child;
    }

    if (count) {
        heap->items[index] = last;
    }

    return top;
}

void jai_heap_free(JaiHeap *heap)
{
    free(heap->items);
    heap->items = NULL;
    heap->count = heap->capacity = 0;
}

int jai_heap_copy(JaiHeap *to, const JaiHeap *from)
{
    to->items = NULL;
    to->count = to->capacity = 0;
    if (!from->count) {
        return 0;
    }

    to->items = malloc(from->count * sizeof(JaiHeapItem));
    if (to->items == NULL) {
        return -1;
    }

    memcpy(to->items, from->items, from->count * sizeof(JaiHeapItem));
    to->count = to->capacity = from->count;
    return 0;
}
