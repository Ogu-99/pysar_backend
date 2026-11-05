#ifndef PYSAR_CORE_OSCILLATOR_DATA_H
#define PYSAR_CORE_OSCILLATOR_DATA_H

#include <stdint.h>

#define TABLE_TICKS_PER_SECOND 600.0

#define TABLE_TARGET_VOLUME  0
#define TABLE_TARGET_PITCH   1
#define TABLE_TARGET_PAN     2
#define TABLE_TARGET_FX_MIX  3
#define TABLE_TARGET_DOLBY   4
#define TABLE_TARGET_VIBRATO 5
#define TABLE_TARGET_TREMOLO 6
#define TABLE_TARGETS        7

#define TABLE_FIRST_END_MODE 0x0B
#define TABLE_MODE_LOOP      0x0D
#define TABLE_MODE_HOLD      0x0E
#define TABLE_MODE_STOP      0x0F

typedef struct {
    int16_t mode;
    int16_t time;
    int16_t value;
} TablePoint;

typedef struct {
    int target;
    float rate;
    const TablePoint *attack;
    uint32_t attack_count;
    const TablePoint *release;
    uint32_t release_count;
    float scale;
    float vertex;
} TableOscillatorData;

#endif
