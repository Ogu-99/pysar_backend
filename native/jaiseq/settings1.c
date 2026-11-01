#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define TARGET_VOLUME 0
#define TARGET_PITCH  1
#define MODE_LOOP     0x0D
#define MODE_HOLD     0x0E
#define MODE_STOP     0x0F
#define FULL_LEVEL    0x7FFF
#define POINT_SIZE    6
#define MOST_POINTS   64
#define PAN_ARGUMENTS 8
#define IIR_MODE      0x20
#define FULL_ANEW     0x80
#define FULL_ATTACK   0x40
#define FULL_RELEASE  0x20

static const int64_t VIBRATO_POINTS[] = {0, 0,  0,       0, 20, 0x7FFF, 0,         20, 0,
                                         0, 20, -0x4000, 0, 20, 0,      MODE_LOOP, 0,  1};
static const int64_t TREMOLO_POINTS[] = {0, 0,  0x7FFF, 0, 20, 0,      0,         20, -0x7FFF,
                                         0, 20, 0,      0, 20, 0x7FFF, MODE_LOOP, 0,  1};
static const int64_t RELEASE_POINTS[] = {0, 10, 0, MODE_STOP, 1, 0};

enum { VIBRATO_TABLE = 1, TREMOLO_TABLE, RELEASE_TABLE, FIRST_IDENTITY };

static int intern(JaiCore *core, const int64_t *points, int64_t count, int64_t *content)
{
    size_t size = (size_t)count * 3 * sizeof(int64_t);
    int added;
    int64_t slot = jai_key_map_put(&core->table_contents, (const uint8_t *)points, size,
                                   (int64_t)core->table_points.count, &added);
    if (slot < 0) {
        return jai_out_of_memory(core);
    }

    if (added) {
        uint64_t *place = jai_array_push(&core->table_points);
        uint64_t offset = core->table_bytes.size;
        if (place == NULL || jai_bytes_append(&core->table_bytes, points, size) < 0) {
            return jai_out_of_memory(core);
        }

        place[0] = offset;
        place[1] = (uint64_t)count;
    }

    *content = jai_key_map_value(&core->table_contents, slot);
    return JAI_OK;
}

static int made(JaiCore *core, const int64_t *points, int64_t count, JaiTable *table)
{
    if (intern(core, points, count, &table->content) < 0) {
        return JAI_FAILED;
    }

    table->identity = core->table_identities++;
    return JAI_OK;
}

static JaiTable none(void)
{
    JaiTable table = {-1, -1};
    return table;
}

int jai1_init_tables(JaiCore *core)
{
    JaiTable *tables[] = {&core->vibrato_table, &core->tremolo_table, &core->release_table};
    const int64_t *points[] = {VIBRATO_POINTS, TREMOLO_POINTS, RELEASE_POINTS};
    const int64_t counts[] = {6, 6, 2};
    for (int index = 0; index < 3; index++) {
        if (intern(core, points[index], counts[index], &tables[index]->content) < 0) {
            return JAI_FAILED;
        }

        tables[index]->identity = VIBRATO_TABLE + index;
    }

    core->table_identities = FIRST_IDENTITY;
    return JAI_OK;
}

static JaiOscillator envelope(JaiCore *core)
{
    JaiOscillator oscillator = {TARGET_VOLUME, 1.0, none(), core->release_table, 1.0, 0.0, 0};
    return oscillator;
}

static JaiOscillator simple(JaiCore *core, int which)
{
    JaiTable table = which ? core->tremolo_table : core->vibrato_table;
    JaiOscillator oscillator = {
        which ? TARGET_VOLUME : TARGET_PITCH, which ? 1.0 : 0.8, table, table, 0.0, 1.0, 1};
    return oscillator;
}

void jai1_start_oscillators(JaiCore *core, JaiTrack *track)
{
    track->oscillators[0] = envelope(core);
    JaiOscillator empty = {TARGET_VOLUME, 0.0, none(), none(), 0.0, 0.0, 0};
    track->oscillators[1] = empty;
}

int jai1_same_oscillator(const JaiOscillator *one, const JaiOscillator *other)
{
    return one->target == other->target && one->rate == other->rate &&
           one->attack.content == other->attack.content && one->release.content == other->release.content &&
           one->width == other->width && one->vertex == other->vertex &&
           one->release_continues == other->release_continues;
}

void jai1_moved(JaiTrack *track, int param, double value)
{
    switch (param) {
        case 6:
            track->oscillators[0].width = value;
            break;
        case 7:
            track->oscillators[0].rate = value;
            break;
        case 8:
            track->oscillators[0].vertex = value;
            break;
        case 9:
            track->oscillators[1].width = value;
            break;
        case 10:
            track->oscillators[1].rate = value;
            break;
        default:
            break;
    }
}

static int read_table(JaiCore *core, int64_t offset, JaiTable *table)
{
    int64_t points[MOST_POINTS * 3];
    int64_t count = 0;
    for (int64_t index = 0; index < MOST_POINTS; index++) {
        int64_t start = offset + index * POINT_SIZE;
        if (start < 0 || start + POINT_SIZE > core->size) {
            break;
        }

        for (int part = 0; part < 3; part++) {
            const uint8_t *bytes = core->data + start + 2 * part;
            points[3 * count + part] = jai_s16((int64_t)bytes[0] << 8 | bytes[1]);
        }

        count++;
        int64_t mode = points[3 * (count - 1)];
        if (mode == MODE_LOOP || mode == MODE_HOLD || mode == MODE_STOP) {
            break;
        }
    }

    if (!count) {
        *table = none();
        return JAI_OK;
    }

    return made(core, points, count, table);
}

static int simple_adsr(JaiCore *core, JaiTrack *track, const int64_t *values)
{
    int64_t attack = jai_s16(values[0]), hold = jai_s16(values[1]), decay = jai_s16(values[2]);
    int64_t sustain = jai_s16(values[3]), release = jai_s16(values[4]);
    track->has_adsr = 1;
    track->adsr[0] = attack;
    track->adsr[1] = hold;
    track->adsr[2] = decay;
    track->adsr[3] = sustain;
    track->direct_release = release & U16;
    const int64_t points[] = {0, attack, FULL_LEVEL, 0, hold, FULL_LEVEL, 0, decay, sustain, MODE_HOLD, 0, 0};
    const int64_t released[] = {0, release, 0, MODE_STOP, 1, 0};
    JaiOscillator oscillator = {TARGET_VOLUME, 1.0, none(), none(), 1.0, 0.0, 0};
    if (made(core, points, 4, &oscillator.attack) < 0 || made(core, released, 2, &oscillator.release) < 0) {
        return JAI_FAILED;
    }

    track->oscillators[0] = oscillator;
    core->changed = 1;
    return JAI_OK;
}

static int osc_full(JaiCore *core, int32_t slot, const int64_t *values)
{
    int64_t flags = values[0], attack_offset = values[1], release_offset = values[2];
    JaiTrack *track = JAI_TRACK(core, slot);
    if (!(flags >> 4 & 1) && (flags & 0xE0)) {
        track->has_adsr = 0;
        track->direct_release = 0;
    }

    JaiTable attack, release;
    if (read_table(core, attack_offset, &attack) < 0) {
        return JAI_FAILED;
    }

    if (release_offset == attack_offset) {
        release = attack;
    } else if (read_table(core, release_offset, &release) < 0) {
        return JAI_FAILED;
    }

    track = JAI_TRACK(core, slot);
    int which = (int)(flags >> 4 & 1);
    JaiOscillator oscillator = track->oscillators[which];
    if (flags & FULL_ANEW) {
        oscillator = envelope(core);
        oscillator.target = flags & 0x0F;
        oscillator.vertex = oscillator.target == TARGET_PITCH ? 1.0 : 0.0;
    }

    if (flags & FULL_ATTACK) {
        oscillator.attack = attack;
    }

    if (flags & FULL_RELEASE) {
        oscillator.release = release;
    }

    oscillator.release_continues = (uint8_t)(oscillator.attack.identity >= 0 &&
                                             oscillator.attack.identity == oscillator.release.identity);
    track->oscillators[which] = oscillator;
    core->changed = 1;
    return JAI_OK;
}

int jai1_settings(JaiCore *core, int32_t slot, int opcode, const int64_t *values, int count, int *handled)
{
    (void)count;
    *handled = 1;
    JaiTrack *track = JAI_TRACK(core, slot);
    switch (opcode) {
        case 0xD6:
            if (values[0] < 2) {
                track->oscillators[1] = simple(core, (int)values[0]);
                core->changed = 1;
            }

            return JAI_OK;
        case 0xD7: {
            JaiTable table;
            if (read_table(core, values[1], &table) < 0) {
                return JAI_FAILED;
            }

            track = JAI_TRACK(core, slot);
            if (values[0] == 0) {
                track->has_adsr = 0;
                track->direct_release = 0;
                track->oscillators[0] = envelope(core);
                track->oscillators[0].attack = table;
            } else if (values[0] == 1) {
                track->oscillators[0].release = table;
            }

            core->changed = 1;
            return JAI_OK;
        }
        case 0xD8:
            return simple_adsr(core, track, values);
        case 0xDD:
            if (values[0] < JAI_MIX_LINES) {
                track->mix[values[0]] = values[1] & U16;
                core->changed = 1;
            }

            return JAI_OK;
        case 0xDE:
            track->pause_status = values[0];
            return JAI_OK;
        case 0xE8:
            return jai1_stop_notes(core, slot);
        case 0xEB:
            for (int index = 0; index < count; index++) {
                int64_t value =
                    index < 3 ? values[index] : jai_trunc(jai_f32((double)values[index] * jai_f32(327.67)));
                if (PAN_ARGUMENTS + index < JAI_REGISTERS_1) {
                    track->registers[PAN_ARGUMENTS + index] = value & U16;
                }
            }

            core->changed = 1;
            return JAI_OK;
        case 0xEC:
            for (int index = 0; index < count && 12 + index < JAI_TIMED; index++) {
                JaiTimed *param = &track->timed[12 + index];
                param->target = param->value = jai_f32((double)jai_s16(values[index]) / 32768.0);
                param->step = 0.0;
                param->duration = 1.0;
            }

            return JAI_OK;
        case 0xEF: {
            static const int64_t own[] = {0, 0, 0, 1, 1, 2, 2};
            static const int64_t parents[] = {0, 1, 2, 0, 2, 0, 2};
            for (int index = 0; index < count && index < 3; index++) {
                int64_t kind = values[index] >> 5;
                track->pan_types[index] = kind < 7 ? own[kind] : 0;
                track->parent_pan_types[index] = kind < 7 ? parents[kind] : 0;
            }

            core->changed = 1;
            return JAI_OK;
        }
        case 0xF0: {
            int64_t which = values[0] >> 4 & 0x0F;
            if (which < 2) {
                track->routes[which] = values[0] & 0x0F;
                core->changed = 1;
            }

            return JAI_OK;
        }
        case 0xF1:
            track->iir_cutoff = values[0];
            track->filter_mode |= IIR_MODE;
            core->changed = 1;
            return JAI_OK;
        case 0xF2:
            return osc_full(core, slot, values);
        default:
            *handled = 0;
            return JAI_OK;
    }
}
