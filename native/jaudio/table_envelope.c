#include "jaudio/table_envelope.h"
#include "jaudio/jaudio_tables.h"
#include <string.h>

#define LEVEL_ONE 32768.0f

#define DIRECT_RELEASE_CURVE_SHIFT 14
#define DIRECT_RELEASE_CURVE_MASK  3
#define DIRECT_RELEASE_TICKS_MASK  0x3FFF

#define MAX_POINTS_AN_UPDATE 4096

void table_envelope_start(TableEnvelope *envelope, const TableOscillatorData *data)
{
    memset(envelope, 0, sizeof(*envelope));
    if (data == NULL) {
        return;
    }

    envelope->data = *data;
    envelope->valid = 1;
    if (data->attack == NULL || data->attack_count == 0) {
        envelope->state = TABLE_HOLD;
        envelope->level = 1.0f;
        return;
    }

    envelope->to = (float)data->attack[0].value / LEVEL_ONE;
    envelope->curve = data->attack[0].mode;
    envelope->state = TABLE_ATTACK;
}

static const float *curve_of(int mode)
{
    return jaudio_tables()->curves[mode >= 0 && mode < JAUDIO_CURVES ? mode : 0];
}

static void current_level(TableEnvelope *envelope, float duration)
{
    const float *curve = curve_of(envelope->curve);
    float position = (float)JAUDIO_CURVE_STEPS * (envelope->counter / duration);
    if (!(position >= 0.0f)) {
        position = 0.0f;
    } else if (position >= (float)JAUDIO_CURVE_STEPS) {
        position = (float)JAUDIO_CURVE_STEPS;
    }

    uint32_t step = (uint32_t)position;
    if (step >= JAUDIO_CURVE_STEPS) {
        step = JAUDIO_CURVE_STEPS - 1;
    }

    float fraction = position - (float)step;
    float weight = (1.0f - fraction) * curve[step] + fraction * curve[step + 1];
    envelope->level = envelope->from * weight + envelope->to * (1.0f - weight);
}

static void go_through(TableEnvelope *envelope, const TablePoint *points, uint32_t count)
{
    for (int passed = 0; envelope->index < count; passed++) {
        const TablePoint *point = &points[envelope->index];
        if (envelope->counter < (float)point->time) {
            current_level(envelope, (float)point->time);
            return;
        }

        if (passed == MAX_POINTS_AN_UPDATE) {
            break;
        }

        envelope->counter -= (float)point->time;
        envelope->level = envelope->to;
        envelope->from = envelope->level;
        envelope->index++;
        if (envelope->index >= count) {
            break;
        }

        const TablePoint *next = &points[envelope->index];
        switch (next->mode) {
            case TABLE_MODE_STOP:
                envelope->state = TABLE_STOPPED;
                return;

            case TABLE_MODE_HOLD:
                envelope->state = TABLE_HOLD;
                return;

            case TABLE_MODE_LOOP:
                if (next->value < 0 || (uint32_t)next->value >= count) {
                    envelope->state = TABLE_HOLD;
                    return;
                }

                envelope->index = (uint32_t)next->value;
                break;

            default:
                if (next->mode >= TABLE_FIRST_END_MODE) {
                    envelope->state = TABLE_HOLD;
                    return;
                }

                envelope->curve = next->mode;
                envelope->to = (float)next->value / LEVEL_ONE;
                break;
        }
    }

    envelope->state = TABLE_HOLD;
}

void table_envelope_update(TableEnvelope *envelope)
{
    switch (envelope->state) {
        case TABLE_DIRECT_RELEASE: {
            float duration = (float)(envelope->direct_release & DIRECT_RELEASE_TICKS_MASK);
            if (envelope->counter < duration) {
                current_level(envelope, duration);
            } else {
                envelope->level = envelope->to;
                envelope->state = TABLE_STOPPED;
            }

            break;
        }

        case TABLE_ATTACK:
            go_through(envelope, envelope->data.attack, envelope->data.attack_count);
            break;

        case TABLE_RELEASE:
            if (envelope->data.release == NULL) {
                envelope->state = TABLE_HOLD;
            } else {
                go_through(envelope, envelope->data.release, envelope->data.release_count);
            }

            break;

        case TABLE_STOPPED:
        case TABLE_HOLD:
            break;
    }
}

void table_envelope_advance(TableEnvelope *envelope, float ticks)
{
    if (!envelope->valid || envelope->state == TABLE_STOPPED || envelope->state == TABLE_HOLD) {
        return;
    }

    envelope->counter += ticks * envelope->data.rate;
    table_envelope_update(envelope);
}

void table_envelope_release(TableEnvelope *envelope)
{
    if (!envelope->valid) {
        return;
    }

    const TableOscillatorData *data = &envelope->data;
    if (data->release == NULL && envelope->direct_release == 0) {
        if (envelope->stop_release == 0) {
            envelope->state = TABLE_STOPPED;
            return;
        }

        envelope->direct_release = envelope->stop_release;
    }

    if (envelope->direct_release != 0) {
        envelope->counter = 0.0f;
        envelope->from = envelope->level;
        envelope->to = 0.0f;
        envelope->index = 0;
        envelope->curve =
            (envelope->direct_release >> DIRECT_RELEASE_CURVE_SHIFT) & DIRECT_RELEASE_CURVE_MASK;
        envelope->state = TABLE_DIRECT_RELEASE;
        table_envelope_update(envelope);
        return;
    }

    if (data->release != data->attack && data->release_count > 0) {
        envelope->counter = 0.0f;
        envelope->from = envelope->level;
        envelope->to = (float)data->release[0].value / LEVEL_ONE;
        envelope->index = 0;
        envelope->curve = data->release[0].mode;
    }

    envelope->state = TABLE_RELEASE;
    table_envelope_update(envelope);
}

float table_envelope_value(const TableEnvelope *envelope)
{
    return envelope->level * envelope->data.scale + envelope->data.vertex;
}

int table_envelope_stopped(const TableEnvelope *envelope)
{
    return envelope->valid && envelope->state == TABLE_STOPPED;
}
