#include "jaiseq/internal.h"
#include "jaiseq/jaudio2.h"

#define BYTE_REGISTERS      3
#define FLAG                3
#define PRODUCT             33
#define FIRST_SPECIAL       0x40
#define PORT_REGISTERS_END  0x50
#define CHILDREN_REGISTER   0x60
#define LOOP_COUNT_REGISTER 0x61
#define TIMEBASE_REGISTER   0x62
#define TICK_INTERRUPT      6
#define TIMER_INTERRUPT     5
#define OFFSET_SIZE         3
#define PARAMETERS          6
#define MAX_CHILDREN        16
#define KEY_LIMIT           0x100
#define IIR_CUTOFFS         128
#define IIR_MODE            0x20
#define FIR_MODE            0x08
#define NO_SYNC             0xFFFF

enum {
    OP_LOAD,
    OP_ADD,
    OP_SUBTRACT,
    OP_COMPARE,
    OP_MULTIPLY,
    OP_AND,
    OP_OR,
    OP_XOR,
    OP_RANDOM,
    OP_SHIFT_LEFT,
    OP_SHIFT_RIGHT,
    OP_NEGATE,
    OP_LOAD_U8,
    OP_LOAD_U16,
    OP_LOAD_U24,
    OP_LOAD_U32,
    OP_LOAD_U32_AT,
};

static JaiTrack *track_of(JaiCore *core, int32_t slot)
{
    return JAI_TRACK(core, slot);
}

//
// Registers
//

static int64_t registers_read(JaiTrack *track, int64_t number)
{
    int64_t *values = track->registers;
    if (number < JAI_REGISTERS_2) {
        return values[number];
    }

    switch (number) {
        case 32:
            return (values[0] & U8) << 8 | (values[1] & U8);
        case 33:
            return values[4] << 16 | values[5];
        case 34:
            return values[4] >> 8;
        case 36:
            return values[5] >> 8;
        case 35:
            return values[4] & U8;
        case 37:
            return values[5] & U8;
        case 38:
            return values[6] << 16 | values[7];
        case 39:
            return values[8] << 16 | values[9];
        case 40:
        case 41:
            // The game reads 41 as registers 10 and 11 too
            return values[10] << 16 | values[11];
        default:
            return 0;
    }
}

void jai2_registers_write(JaiTrack *track, int64_t number, int64_t value)
{
    int64_t *values = track->registers;
    if (number < JAI_REGISTERS_2) {
        values[number] = value & (number < BYTE_REGISTERS ? U8 : U16);
        return;
    }

    switch (number) {
        case 32:
            values[0] = value >> 8 & U8;
            values[1] = value & U8;
            break;
        case 33:
            values[4] = value >> 16 & U16;
            values[5] = value & U16;
            break;
        case 34:
        case 36: {
            int index = number == 34 ? 4 : 5;
            values[index] = (values[index] & U8) | (value & U8) << 8;
            break;
        }
        case 35:
        case 37: {
            int index = number == 35 ? 4 : 5;
            values[index] = (values[index] & ~U8 & U16) | (value & U8);
            break;
        }
        case 38:
        case 39:
        case 40:
        case 41: {
            int64_t first = 6 + 2 * (number - 38);
            values[first] = value >> 16 & U16;
            values[first + 1] = value & U16;
            break;
        }
        default:
            break;
    }
}

static int64_t scaled(double value, double scale)
{
    return jai_trunc(jai_f32(value * scale));
}

static int read_setting(JaiTrack *track, int64_t number, int64_t *value)
{
    int64_t setting;
    switch (number) {
        case 0x63:
            setting = track->transpose;
            break;
        case 0x64:
            setting = track->bend_sense;
            break;
        case 0x65:
            setting = track->gate_rate;
            break;
        case 0x66:
            setting = track->skip_samples;
            break;
        case 0x67:
            setting = track->bank;
            break;
        case 0x68:
            setting = track->program;
            break;
        case 0x69:
            setting = scaled(track->pan_power, 32767.0);
            break;
        case 0x6A:
            // The game doesn't shift the release priority into the high byte
            setting = track->release_priority | track->note_on_priority;
            break;
        case 0x6B:
            setting = track->note_on_priority;
            break;
        case 0x6C:
            setting = track->release_priority;
            break;
        case 0x6D:
            setting = track->direct_release;
            break;
        case 0x6E:
            setting = scaled(track->vibrato_depth, 1524.0);
            break;
        case 0x6F:
            setting = scaled(track->vibrato_depth, 12192.0);
            break;
        case 0x70:
            setting = scaled(track->tremolo_depth, 256.0);
            break;
        case 0x71:
            setting = scaled(track->vibrato_rate, 64.0);
            break;
        case 0x72:
            setting = scaled(track->tremolo_rate, 64.0);
            break;
        case 0x73:
            setting = track->vibrato_delay;
            break;
        case 0x74:
            setting = track->tremolo_delay;
            break;
        default:
            return 0;
    }

    *value = setting & U32;
    return 1;
}

static double single(int64_t value, double scale)
{
    return jai_f32(jai_f32((double)value) / scale);
}

static int write_setting(JaiTrack *track, int64_t number, int64_t value)
{
    value &= U32;
    switch (number) {
        case 0x63:
            track->transpose = jai_s8(value);
            break;
        case 0x64:
            track->bend_sense = value & U8;
            break;
        case 0x65:
            track->gate_rate = value & U8;
            break;
        case 0x66:
            track->skip_samples = value;
            break;
        case 0x67:
            track->bank = value & U8;
            break;
        case 0x68:
            track->program = value & U8;
            break;
        case 0x69:
            track->pan_power = single(value, 32767.0);
            break;
        case 0x6A:
            track->release_priority = value >> 8 & U8;
            track->note_on_priority = value & U8;
            break;
        case 0x6B:
            track->note_on_priority = value & U8;
            break;
        case 0x6C:
            track->release_priority = value & U8;
            break;
        case 0x6D:
            track->direct_release = value & U16;
            break;
        case 0x6E:
            track->vibrato_depth = single(value, 1524.0);
            break;
        case 0x6F:
            track->vibrato_depth = single(value, 12192.0);
            break;
        case 0x70:
            track->tremolo_depth = single(value, 256.0);
            break;
        case 0x71:
            track->vibrato_rate = single(value, 64.0);
            break;
        case 0x72:
            track->tremolo_rate = single(value, 64.0);
            break;
        case 0x73:
            track->vibrato_delay = value & U16;
            break;
        case 0x74:
            track->tremolo_delay = value & U16;
            break;
        default:
            return 0;
    }

    return 1;
}

static int64_t loop_count(JaiTrack *track)
{
    return track->stack_depth ? track->counts[track->stack_depth - 1] : 0;
}

int64_t jai2_read_register(JaiCore *core, int32_t slot, int64_t number)
{
    JaiTrack *track = track_of(core, slot);
    if (number < FIRST_SPECIAL) {
        return registers_read(track, number);
    }

    if (number < PORT_REGISTERS_END) {
        return track->ports[number - FIRST_SPECIAL];
    }

    int64_t setting;
    if (read_setting(track, number, &setting)) {
        return setting;
    }

    if (number == CHILDREN_REGISTER) {
        return jai_has_children(track) ? jai_running_mask(core, slot) : 0;
    }

    if (number == LOOP_COUNT_REGISTER) {
        return loop_count(track);
    }

    return number == TIMEBASE_REGISTER ? track->timebase : 0;
}

int jai2_first_track_sets(JaiCore *core, int32_t slot, int parameter, int64_t value)
{
    if (track_of(core, slot)->parent != JAI_NONE) {
        return jai_warn(core, slot, "Only the first track sets the %s",
                        parameter == JAI_TEMPO ? "tempo" : "timebase");
    }

    return jai_change(core, parameter, value);
}

int jai2_write_register(JaiCore *core, int32_t slot, int64_t number, int64_t value)
{
    JaiTrack *track = track_of(core, slot);
    jai2_registers_write(track, FLAG, value);
    if (number < FIRST_SPECIAL) {
        jai2_registers_write(track, number, value);
    } else if (number < PORT_REGISTERS_END) {
        track->ports[number - FIRST_SPECIAL] = value & U16;
    } else if (number == CHILDREN_REGISTER || number == LOOP_COUNT_REGISTER) {
        return jai_warn(core, slot, "writeReg for Read-Only Register");
    } else if (number == TIMEBASE_REGISTER) {
        return jai2_first_track_sets(core, slot, JAI_TIMEBASE, value & U16);
    } else if (write_setting(track, number, value)) {
        core->changed = 1;
    }

    return JAI_OK;
}

//
// Ports and interrupts
//

void jai2_raise_interrupt(JaiTrack *track, int kind)
{
    if (track->interrupt_mask >> kind & 1) {
        track->interrupts |= (int64_t)1 << kind;
    }
}

void jai2_write_port(JaiTrack *track, int64_t port, int64_t value)
{
    track->imports |= (int64_t)1 << port;
    track->ports[port] = value & U16;
    if (port == 0 || port == 1) {
        jai2_raise_interrupt(track, (int)port + 2);
    }
}

int64_t jai2_read_import(JaiTrack *track, int64_t port)
{
    track->imports &= ~((int64_t)1 << port);
    return track->ports[port];
}

int64_t jai2_read_export(JaiTrack *track, int64_t port)
{
    track->exports &= ~((int64_t)1 << port);
    return track->ports[port];
}

void jai2_count_timer(JaiTrack *track)
{
    if (track->timer == 0) {
        return;
    }

    track->timer--;
    if (track->timer) {
        return;
    }

    jai2_raise_interrupt(track, TIMER_INTERRUPT);
    if (track->timer_count) {
        track->timer_count--;
        if (track->timer_count) {
            track->timer = track->timer_interval;
        }
    } else {
        track->timer = track->timer_interval;
    }
}

int jai2_read_data(JaiCore *core, int32_t slot, int64_t offset, int size, int64_t *value, int *found)
{
    *found = jai_read_bytes(core, offset, size, value);
    if (*found) {
        return JAI_OK;
    }

    return jai_warn(core, slot, "The track reads 0x%llX, outside the sequence data",
                    (long long)(offset & U32));
}

int jai2_check_interrupt(JaiCore *core, int32_t slot)
{
    JaiTrack *track = track_of(core, slot);
    if (track->has_interrupted_at) {
        return JAI_OK;
    }

    int64_t raised = track->interrupt_mask & track->interrupts;
    if (!raised) {
        return JAI_OK;
    }

    int kind = 0;
    while (!(raised >> kind & 1)) {
        kind++;
    }

    track->interrupts &= ~((int64_t)1 << kind);
    int64_t target;
    int found;
    if (jai2_read_data(core, slot, track->interrupt_table + OFFSET_SIZE * kind, OFFSET_SIZE, &target,
                       &found) < 0) {
        return JAI_FAILED;
    }

    if (!found) {
        return JAI_OK;
    }

    track = track_of(core, slot);
    track->has_interrupted_at = 1;
    track->interrupted_at = track->position;
    track->position = target;
    return jai_jumped(core, slot);
}

//
// Calculating
//

int jai2_reg(JaiCore *core, int32_t slot, int64_t operation, int64_t number, int64_t operand)
{
    int reads =
        operation != OP_LOAD && operation != OP_RANDOM && operation >= 0 && operation <= OP_LOAD_U32_AT;
    int64_t current = reads ? jai2_read_register(core, slot, number) : 0;
    int64_t target = number;
    int64_t value;
    switch (operation) {
        case OP_LOAD:
            value = operand;
            break;
        case OP_RANDOM: {
            core->random_state = core->random_state * 0x0019660Du + 0x3C6EF35Fu;
            int64_t drawn = (int64_t)(core->random_state >> 9);
            value = operand ? drawn % operand : drawn;
            core->random_flow++;
            break;
        }
        case OP_COMPARE:
            target = FLAG;
            value = (current - operand) & U32;
            break;
        case OP_MULTIPLY:
            target = PRODUCT;
            value = (int64_t)((uint64_t)current * (uint64_t)operand & U32);
            break;
        case OP_ADD:
            value = (current + operand) & U32;
            break;
        case OP_SUBTRACT:
            value = (current - operand) & U32;
            break;
        case OP_AND:
            value = current & operand;
            break;
        case OP_OR:
            value = current | operand;
            break;
        case OP_XOR:
            value = current ^ operand;
            break;
        case OP_SHIFT_LEFT:
        case OP_SHIFT_RIGHT: {
            int64_t count = operand & 0x3F;
            if (count >= 32) {
                value = 0;
            } else if (operation == OP_SHIFT_LEFT) {
                value = (int64_t)(((uint64_t)current << count) & U32);
            } else {
                value = current >> count;
            }

            break;
        }
        default:
            return jai_warn(core, slot, "cmdReg Not Supported RegCmdType");
    }

    return jai2_write_register(core, slot, target, value);
}

int jai2_reg_table_load(JaiCore *core, int32_t slot, const int64_t *values, int *finish)
{
    int64_t operation = values[0], number = values[1], table = values[2], index = values[3];
    int size, step;
    switch (operation) {
        case OP_LOAD_U8:
            size = step = 1;
            break;
        case OP_LOAD_U16:
            size = step = 2;
            break;
        case OP_LOAD_U24:
            size = step = 3;
            break;
        case OP_LOAD_U32:
            size = step = 4;
            break;
        case OP_LOAD_U32_AT:
            size = 4;
            step = 1;
            break;
        default:
            return jai_warn(core, slot, "cmdRegTblLoad Not Supported RegCmdType");
    }

    int64_t value;
    int found;
    if (jai2_read_data(core, slot, table + step * index, size, &value, &found) < 0) {
        return JAI_FAILED;
    }

    if (!found) {
        *finish = 1;
        return JAI_OK;
    }

    return jai2_write_register(core, slot, number, value);
}

//
// Parameters and settings
//

double jai2_from_half(int64_t value)
{
    return jai_f32((double)jai_s16(value) / 32767.0);
}

double jai2_from_byte(int64_t value)
{
    int64_t bits = value << 8;
    if (!(value & 0x80)) {
        bits |= value << 1;
    }

    return jai_f32((double)jai_s16(bits) / 32767.0);
}

int jai2_move(JaiCore *core, int32_t slot, int64_t target, double value, int64_t ticks)
{
    if (target >= PARAMETERS) {
        return jai_warn(core, slot, "Tracks have no parameter %lld", (long long)target);
    }

    JaiTrack *track = track_of(core, slot);
    JaiMover *mover = &track->movers[target];
    mover->target = value;
    if (ticks == 0) {
        mover->value = value;
    }

    mover->ticks = ticks;
    track->movers_moving = 1;
    core->changed = 1;
    return JAI_OK;
}

int jai2_has_oscillator(JaiCore *core, int32_t slot, int64_t oscillator)
{
    if (oscillator < 2) {
        return 1;
    }

    jai_warn(core, slot, "Tracks have no oscillator %lld", (long long)oscillator);
    return 0;
}

int jai2_fir_set(JaiCore *core, int32_t slot, int64_t table, int *finish)
{
    int64_t taps[JAI_FILTER_TAPS];
    for (int tap = 0; tap < JAI_FILTER_TAPS; tap++) {
        int64_t value;
        int found;
        if (jai2_read_data(core, slot, table + 2 * tap, 2, &value, &found) < 0) {
            return JAI_FAILED;
        }

        if (!found) {
            *finish = 1;
            return JAI_OK;
        }

        taps[tap] = jai_s16(value);
    }

    JaiTrack *track = track_of(core, slot);
    for (int tap = 0; tap < JAI_FILTER_TAPS; tap++) {
        track->fir[tap] = taps[tap];
    }

    track->filter_mode = (track->filter_mode & IIR_MODE) | FIR_MODE;
    return JAI_OK;
}

int jai2_sync_cpu(JaiCore *core, int64_t value)
{
    if (!core->has_sync) {
        return NO_SYNC;
    }

    int64_t answer = 0;
    jai_int_map_get(&core->sync_answers, value, &answer);
    return (int)(answer & U16);
}
