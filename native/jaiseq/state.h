#ifndef PYSAR_CORE_JAISEQ_STATE_H
#define PYSAR_CORE_JAISEQ_STATE_H

#include <stdint.h>
#include <string.h>

#include "jaiseq/buffers.h"

#define JAI_STATE_SIZE 16384
#define JAI_PART_SIZE  16

typedef struct {
    uint8_t *at;
    uint8_t *end;
    int overflowed;
} JaiWriter;

static inline int jai_writer_start(JaiWriter *writer, JaiBytes *bytes)
{
    bytes->size = 0;
    if (jai_bytes_reserve(bytes, JAI_STATE_SIZE) < 0) {
        return -1;
    }

    writer->at = bytes->data;
    writer->end = bytes->data + JAI_STATE_SIZE - JAI_PART_SIZE;
    writer->overflowed = 0;
    return 0;
}

static inline int jai_writer_finish(JaiWriter *writer, JaiBytes *bytes)
{
    bytes->size = (size_t)(writer->at - bytes->data);
    return writer->overflowed ? -1 : 0;
}

static inline void jai_write_varint(JaiWriter *writer, uint64_t value)
{
    if (writer->at >= writer->end) {
        writer->overflowed = 1;
        return;
    }

    while (value >= 0x80) {
        *writer->at++ = (uint8_t)(value | 0x80);
        value >>= 7;
    }

    *writer->at++ = (uint8_t)value;
}

static inline void jai_write_raw(JaiWriter *writer, uint64_t code, const void *data)
{
    jai_write_varint(writer, code);
    if (!writer->overflowed) {
        memcpy(writer->at, data, 8);
        writer->at += 8;
    }
}

static inline void jai_write_int(JaiWriter *writer, int64_t value)
{
    uint64_t zigzag = value < 0 ? ~((uint64_t)value << 1) : (uint64_t)value << 1;
    if (zigzag < ((uint64_t)1 << 62)) {
        jai_write_varint(writer, zigzag << 2);
    } else {
        jai_write_raw(writer, 5, &value);
    }
}

static inline void jai_write_float(JaiWriter *writer, double value)
{
    if (value == 0.0) {
        value = 0.0;
    }

    jai_write_raw(writer, 1, &value);
}

static inline void jai_write_none(JaiWriter *writer)
{
    jai_write_varint(writer, 2);
}

static inline void jai_write_tuple(JaiWriter *writer, int64_t count)
{
    jai_write_varint(writer, (uint64_t)count << 2 | 3);
}

static inline void jai_write_ints(JaiWriter *writer, const int64_t *values, int64_t count)
{
    jai_write_tuple(writer, count);
    for (int64_t index = 0; index < count; index++) {
        jai_write_int(writer, values[index]);
    }
}

static inline void jai_write_maybe(JaiWriter *writer, int has, int64_t value)
{
    if (has) {
        jai_write_int(writer, value);
    } else {
        jai_write_none(writer);
    }
}

typedef struct {
    int64_t *at;
    int64_t *end;
} JaiImage;

#define JAI_IMAGE_SIZE 512

static inline int jai_image_start(JaiImage *image, JaiBytes *bytes)
{
    bytes->size = 0;
    if (jai_bytes_reserve(bytes, JAI_IMAGE_SIZE * sizeof(int64_t)) < 0) {
        return -1;
    }

    image->at = (int64_t *)(void *)bytes->data;
    image->end = image->at + JAI_IMAGE_SIZE;
    return 0;
}

static inline void jai_image_int(JaiImage *image, int64_t value)
{
    if (image->at < image->end) {
        *image->at++ = value;
    }
}

static inline void jai_image_float(JaiImage *image, double value)
{
    int64_t bits;
    memcpy(&bits, &value, sizeof(bits));
    jai_image_int(image, bits);
}

static inline void jai_image_ints(JaiImage *image, const int64_t *values, int count)
{
    for (int index = 0; index < count; index++) {
        jai_image_int(image, values[index]);
    }
}

static inline int jai_image_finish(JaiImage *image, JaiBytes *bytes)
{
    bytes->size = (size_t)((uint8_t *)(void *)image->at - bytes->data);
    return image->at < image->end ? 0 : -1;
}

static inline int jai_image_known(const JaiBytes *image, uint8_t has, const JaiBytes *known)
{
    return has && image->size == known->size && memcmp(image->data, known->data, image->size) == 0;
}

#endif
