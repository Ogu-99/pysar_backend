#include "render/biquad.h"
#include "render/biquad_tables.h"

typedef struct {
    const int16_t (*rows)[BIQUAD_COEFFICIENTS];
    int count;
    int weighted;
} BiquadTable;

#define TABLE_ROWS(table) ((int)(sizeof(table) / sizeof((table)[0])))

static const BiquadTable biquad_tables[BIQUAD_TYPES] = {
    [BIQUAD_LPF] = {BIQUAD_LOW_PASS, TABLE_ROWS(BIQUAD_LOW_PASS), 0},
    [BIQUAD_HPF] = {BIQUAD_HIGH_PASS, TABLE_ROWS(BIQUAD_HIGH_PASS), 0},
    [BIQUAD_BPF512] = {BIQUAD_BAND_PASS_512, TABLE_ROWS(BIQUAD_BAND_PASS_512), 1},
    [BIQUAD_BPF1024] = {BIQUAD_BAND_PASS_1024, TABLE_ROWS(BIQUAD_BAND_PASS_1024), 1},
    [BIQUAD_BPF2048] = {BIQUAD_BAND_PASS_2048, TABLE_ROWS(BIQUAD_BAND_PASS_2048), 1},
};

// The biquad tables' coefficients are in units of 1/16384.
#define BIQUAD_ONE 16384.0f

int biquad_set(Biquad *filter, int type, float value)
{
    if (filter->on && filter->type == type && filter->value == value) {
        return 0;
    }

    filter->type = type;
    filter->value = value;
    if (type <= BIQUAD_NONE || type >= BIQUAD_TYPES) {
        filter->on = 0;
        return 0;
    }

    if (value < 0.0f) {
        value = 0.0f;
    } else if (value > 1.0f) {
        value = 1.0f;
    }

    const BiquadTable *table = &biquad_tables[type];
    float weight = table->weighted ? value * (2.0f - value) : value;
    const int16_t *row = table->rows[(int)((float)(table->count - 1) * weight)];
    filter->b0 = (float)row[0] / BIQUAD_ONE;
    filter->b1 = (float)row[1] / BIQUAD_ONE;
    filter->b2 = (float)row[2] / BIQUAD_ONE;
    // The DSP adds the feedback terms
    filter->a1 = (float)row[3] / BIQUAD_ONE;
    filter->a2 = (float)row[4] / BIQUAD_ONE;

    int was_off = !filter->on;
    filter->on = 1;
    return was_off;
}
