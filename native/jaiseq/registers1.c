#include "common/integers.h"
#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define BYTE_REGISTERS  3
#define FLAG            3
#define BANK_PROGRAM    6
#define BEND_SENSE      7
#define PRIORITY        13
#define WIDE_FIRST      16
#define WIDE            0x28
#define WIDE_COUNT      4
#define PORT_BASE       0x40
#define R_BANK          0x20
#define R_PROGRAM       0x21
#define R_AB            0x22
#define R_XY            0x23
#define R_CHILDREN      0x2C
#define R_STOPPED       0x2D
#define R_PRIORITY_LOW  0x2E
#define R_PRIORITY_HIGH 0x2F
#define R_LOOP_COUNT    0x30

#define FROM_REGISTER   0x00
#define BYTE            0x04
#define HIGH_BYTE       0x08
#define WORD            0x0C
#define NONE            0x10
#define SOURCE_BITS     0x0C
#define NO_SOURCE       0x08
#define REG_OP          0xA9
#define REG_TABLE       0xAA
#define SUBTRACT        0xAB
#define OP_ADD          1
#define OP_MULTIPLY     2
#define OP_COMPARE      3
#define SHIFT           0x10
#define SHIFT_SIGNED    0x20
#define AND             0x30
#define OR              0x40
#define XOR             0x50
#define NEGATE          0x60
#define RANDOM          0x90
#define PARAMETER_SCALE 32768.0

int64_t jai1_extend8(int64_t value)
{
    value &= U8;
    return (value & 0x80) ? (value | 0xFF00) : value;
}

void jai1_mirror(JaiTrack *track)
{
    int64_t *regs = track->registers;
    track->bank = regs[BANK_PROGRAM] >> 8;
    track->program = regs[BANK_PROGRAM] & U8;
    track->bend_sense = regs[BEND_SENSE];
    track->note_on_priority = regs[PRIORITY] & U8;
    track->release_priority = regs[PRIORITY] >> 8;
}

void jai1_write_direct(JaiTrack *track, int64_t number, int64_t value)
{
    value &= U16;
    int64_t flag = value;
    if (number < BYTE_REGISTERS) {
        value &= U8;
        flag = jai1_extend8(value);
    } else if (number == R_BANK || number == R_PROGRAM) {
        return;
    } else if (number == R_AB) {
        jai1_write_direct(track, 0, value >> 8);
        flag = value;
        value &= U8;
        number = 1;
    }

    if (number < JAI_REGISTERS_1) {
        track->registers[number] = value;
        jai1_mirror(track);
    }

    track->registers[FLAG] = flag;
}

int64_t jai1_read_direct(JaiCore *core, int32_t slot, int64_t number, int64_t stopped)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    int64_t *regs = track->registers;
    if (number == R_BANK || number == R_PROGRAM) {
        return number == R_BANK ? regs[BANK_PROGRAM] >> 8 : regs[BANK_PROGRAM] & U8;
    }

    if (number == R_AB) {
        return (regs[0] & U8) << 8 | (regs[1] & U8);
    }

    if (number == R_CHILDREN) {
        return jai_running_mask(core, slot);
    }

    if (number == R_STOPPED) {
        return stopped;
    }

    if (number == R_LOOP_COUNT) {
        return track->stack_depth ? track->counts[track->stack_depth - 1] : 0;
    }

    if (number >= JAI_REGISTERS_1 || number < 0) {
        return 0;
    }

    return number < BYTE_REGISTERS ? regs[number] & U8 : regs[number];
}

static int64_t wide(JaiTrack *track, int64_t index)
{
    int64_t first = WIDE_FIRST + 2 * index;
    return track->registers[first] << 16 | track->registers[first + 1];
}

int64_t jai1_read32(JaiCore *core, int32_t slot, int64_t number, int64_t stopped)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    if (number >= WIDE && number < WIDE + WIDE_COUNT) {
        return wide(track, number - WIDE);
    }

    if (number == R_XY) {
        return track->registers[4] << 16 | track->registers[5];
    }

    return jai1_read_direct(core, slot, number, stopped);
}

int64_t jai1_exchange(JaiCore *core, int32_t slot, int64_t number, int64_t stopped)
{
    if (number < PORT_BASE) {
        return jai1_read32(core, slot, number, stopped);
    }

    int64_t port = number - PORT_BASE;
    return port < JAI_PORTS ? JAI_TRACK(core, slot)->ports[port] : 0;
}

int jai1_stopped_for(JaiCore *core, int32_t slot, int64_t number, int64_t *stopped)
{
    *stopped = 0;
    return number == R_STOPPED ? jai1_stopped(core, slot, stopped) : JAI_OK;
}

static int read_watched(JaiCore *core, int32_t slot, int64_t number, int64_t *value)
{
    // The interpreter's reader: read_direct() with the slots without a sounding note
    int64_t stopped;
    if (jai1_stopped_for(core, slot, number, &stopped) < 0) {
        return JAI_FAILED;
    }

    *value = jai1_read_direct(core, slot, number, stopped);
    return JAI_OK;
}

static int64_t s32_of(int64_t value)
{
    return jai_s32(value);
}

int64_t jai1_random_next(JaiCore *core)
{
    int64_t v0 = core->random_v0, v1 = core->random_v1;
    int64_t product = s32_of((int64_t)((uint64_t)v0 * 0x13579BDEu));
    int64_t value = s32_of((int64_t)((uint64_t)v1 * (uint64_t)(int64_t)(0x98765432LL - 0x100000000LL)) +
                           shift_right(product, 4));
    core->random_v0 = v1;
    core->random_v1 = s32_of(value + 1);
    return core->random_v1;
}

static int64_t stored(JaiTrack *track, const JaiCommand *command, int index)
{
    int64_t operand = command->operands[index];
    if (command->registers >> index & 1) {
        return operand < JAI_REGISTERS_1 ? track->registers[operand] : 0;
    }

    return operand;
}

void jai1_time_param(JaiTrack *track, const JaiCommand *command)
{
    int opcode = command->opcode;
    int64_t index = command->operands[0];
    int64_t target = stored(track, command, 1);
    if ((opcode & SOURCE_BITS) == HIGH_BYTE) {
        target <<= 8;
    }

    int has_ticks = command->count > 2;
    int64_t ticks = has_ticks ? stored(track, command, 2) : 0;
    if (index >= JAI_TIMED) {
        return;
    }

    if ((opcode & SOURCE_BITS) != BYTE) {
        target = jai_s16(target);
    }

    JaiTimed *param = &track->timed[index];
    param->target = jai_f32((double)target / PARAMETER_SCALE);
    if (has_ticks) {
        param->duration = (double)ticks;
    }

    if (param->duration <= 0.0) {
        param->value = param->target;
        param->step = 0.0;
        param->duration = 1.0;
    } else {
        param->step = jai_f32(jai_f32(param->target - param->value) / param->duration);
    }
}

static void set_wide(JaiTrack *track, int64_t index, int64_t value)
{
    int64_t first = WIDE_FIRST + 2 * index;
    track->registers[first] = value >> 16 & U16;
    track->registers[first + 1] = value & U16;
}

void jai1_write_result(JaiTrack *track, int64_t number, int64_t value, int64_t wide_value)
{
    int64_t *regs = track->registers;
    value &= U16;
    int64_t flag = value;
    if (number < BYTE_REGISTERS) {
        value &= U8;
        flag = jai1_extend8(value);
    } else if (number == R_PROGRAM) {
        number = BANK_PROGRAM;
        value = flag = (regs[BANK_PROGRAM] & 0xFF00) | (value & U8);
    } else if (number == R_BANK) {
        number = BANK_PROGRAM;
        value = flag = (regs[BANK_PROGRAM] & U8) | (value << 8 & 0xFF00);
    } else if (number == R_PRIORITY_LOW) {
        number = PRIORITY;
        value = flag = (regs[PRIORITY] & 0xFF00) | (value & U8);
    } else if (number == R_PRIORITY_HIGH) {
        number = PRIORITY;
        value = flag = (regs[PRIORITY] & U8) | (value << 8 & 0xFF00);
    } else if (number == R_AB) {
        jai1_write_direct(track, 0, value >> 8);
        value &= U8;
        flag = value;
        number = 1;
    } else if (number >= WIDE && number < WIDE + WIDE_COUNT) {
        set_wide(track, number - WIDE, wide_value);
        jai1_mirror(track);
        return;
    }

    if (number < JAI_REGISTERS_1) {
        regs[number] = value;
    }

    regs[FLAG] = flag;
    if (number == BANK_PROGRAM) {
        track->routes[0] = track->routes[1] = 15;
    }

    if (number == BANK_PROGRAM || number == BEND_SENSE || number == PRIORITY) {
        jai1_mirror(track);
    }
}

static int value_of(JaiCore *core, int32_t slot, int64_t source, const JaiCommand *command, int index,
                    int64_t *value)
{
    if (source == NONE) {
        *value = -1;
        return JAI_OK;
    }

    int64_t operand = command->operands[index];
    if (source == FROM_REGISTER) {
        int64_t read;
        if (read_watched(core, slot, operand, &read) < 0) {
            return JAI_FAILED;
        }

        *value = jai_s16(read);
    } else if (source == HIGH_BYTE) {
        *value = jai_s16(operand << 8);
    } else {
        *value = source == WORD ? jai_s16(operand) : operand;
    }

    return JAI_OK;
}

static int64_t shift_of(int64_t value, int64_t count)
{
    if (count < 0) {
        int64_t right = -count;
        return right >= 63 ? (value < 0 ? -1 : 0) : shift_right(value, (int)right);
    }

    return (int64_t)(((uint64_t)value << (count > 32 ? 32 : count)) & U32);
}

int jai1_reg_param(JaiCore *core, int32_t slot, const JaiCommand *command)
{
    int opcode = command->opcode;
    int next = 0;
    int64_t width = 0, base = 0, source, operation, number;
    if (opcode == REG_TABLE && command->count && !(command->registers & 1) &&
        (command->operands[0] & 0x0F) == (REG_OP & 0x0F)) {
        next = 1;
        opcode = REG_OP;
    }

    if (opcode == REG_TABLE) {
        int64_t selector = command->operands[next++];
        source = selector & SOURCE_BITS;
        operation = REG_TABLE;
        width = (selector >> 4) + 4;
        number = command->operands[next++];
        base = jai1_read32(core, slot, command->operands[next++], 0);
    } else if (opcode == REG_OP) {
        int64_t selector = command->operands[next++];
        source = selector & SOURCE_BITS;
        operation = selector & 0xF0;
        if (source == NO_SOURCE) {
            source = NONE;
        }

        number = command->operands[next++];
    } else {
        source = opcode & SOURCE_BITS;
        operation = opcode & 3;
        if (opcode == SUBTRACT) {
            source = FROM_REGISTER;
            operation = SUBTRACT;
        }

        number = command->operands[next++];
    }

    int64_t value, old;
    if (value_of(core, slot, source, command, next, &value) < 0 ||
        read_watched(core, slot, number, &old) < 0) {
        return JAI_FAILED;
    }

    old = jai_s16(old);
    JaiTrack *track = JAI_TRACK(core, slot);
    int64_t wide_value = 0;
    if (opcode == REG_OP) {
        if (source == BYTE && (operation == SHIFT || operation == SHIFT_SIGNED)) {
            value = jai_s16(jai1_extend8(value));
        }

        switch (operation) {
            case SHIFT:
            case SHIFT_SIGNED: {
                int64_t shifted = operation == SHIFT ? old & U16 : old;
                value = shift_of(shifted, value);
                break;
            }
            case AND:
                value = old & value;
                break;
            case OR:
                value = old | value;
                break;
            case XOR:
                value = old ^ value;
                break;
            case NEGATE:
                value = -old;
                break;
            case RANDOM: {
                int64_t drawn = jai1_random_next(core) & U32;
                int64_t divisor = value & U16;
                value = divisor ? drawn % divisor : drawn;
                wide_value = drawn;
                core->random_flow++;
                break;
            }
            default:
                break;
        }
    } else if (operation == OP_ADD) {
        if (source == BYTE) {
            value = jai_s16(jai1_extend8(value));
        }

        value = old + value;
    } else if (operation == OP_MULTIPLY) {
        int64_t product = (int64_t)((uint64_t)old * (uint64_t)value & U32);
        jai1_write_direct(track, 4, product >> 16);
        jai1_write_direct(track, 5, product);
        return JAI_OK;
    } else if (operation == OP_COMPARE) {
        track->registers[FLAG] = (old - value) & U16;
        return JAI_OK;
    } else if (operation == SUBTRACT) {
        value = old - value;
    } else if (operation == REG_TABLE) {
        int size = 0, step = 0;
        switch (width) {
            case 4:
            case 5:
            case 6:
            case 7:
                size = step = (int)width - 3;
                break;
            case 8:
                size = 4;
                step = 1;
                break;
            default:
                break;
        }

        int64_t entry = 0;
        if (size && !jai_read_bytes(core, base + step * (value & U16), size, &entry)) {
            entry = 0;
        }

        wide_value = value = entry;
    }

    jai1_write_result(track, number, value, wide_value);
    return JAI_OK;
}
