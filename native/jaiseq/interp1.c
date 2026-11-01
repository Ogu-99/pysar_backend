#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define FLAG                3
#define TICK_INTERRUPT      7
#define TIMER_INTERRUPT     6
#define INTERRUPTS          8
#define FAMILY_MASK         0xF0
#define PARAM               0x90
#define REG                 0xA0
#define OFFSET_SIZE         3
#define NO_SYNC             0xFFFF
#define FULL_GATE           100
#define PERCENT             100.0
#define TIMEBASE_TIME       120.0
#define TEMPO_TIME          1
#define SHORT_RELEASE       100
#define FROM_REGISTER       0x80
#define KEY_FROM_REGISTER   0x80
#define VOICE_FROM_REGISTER 0x18
#define TIE                 0x20
#define SWEEP               0x40
#define INDEXED             0x80
#define TABLE_FLAG          0x40
#define BASE_REGISTER       0x20
#define CALL_F              0xC4
#define CONNECT_NAME        0xD0

static void raise_interrupt(JaiTrack *track, int kind)
{
    if (track->enabled >> kind & 1) {
        track->raised |= (int64_t)1 << kind;
    }
}

void jai1_write_port(JaiTrack *track, int64_t port, int64_t value)
{
    if (port >= JAI_PORTS) {
        return;
    }

    track->imports |= (int64_t)1 << port;
    track->ports[port] = value & U16;
    if (port == 0 || port == 1) {
        raise_interrupt(track, (int)port + 3);
    }
}

int jai1_wakes_by_interrupt(JaiTrack *track)
{
    if (track->active) {
        return 0;
    }

    if (track->raised & track->enabled) {
        return 1;
    }

    if (track->enabled >> TICK_INTERRUPT & 1) {
        return 1;
    }

    return track->timer && (track->enabled >> TIMER_INTERRUPT & 1);
}

static int holds(int64_t condition, int64_t flag)
{
    switch (condition) {
        case 0:
            return 1;
        case 1:
            return flag == 0;
        case 2:
            return flag != 0;
        case 3:
            return flag == 1;
        case 4:
            return flag >= 0x8000;
        case 5:
            return flag < 0x8000;
        default:
            return 0;
    }
}

int64_t jai1_dsp_time(JaiCore *core, JaiTrack *track, int64_t ticks, int64_t gate, int *failed)
{
    *failed = 0;
    double time = jai_f32(jai_f32(jai_f32((double)ticks) * jai_f32((double)gate)) / PERCENT);
    if (track->time_relation == TEMPO_TIME) {
        double factor = track->tempo_factor;
        time = factor != 0.0 ? jai_f32(time / factor) : 0.0;
    } else {
        if (track->timebase == 0) {
            *failed = 1;
            jai_python_zero_division(core);
            return 0;
        }

        time = jai_f32(jai_f32(time * TIMEBASE_TIME) / (double)track->timebase);
    }

    return jai_trunc(time);
}

static int jump(JaiCore *core, int32_t slot, int64_t target)
{
    if (jai1_jumps_into_command(core, target) &&
        jai_warn(core, slot, "The track jumps to 0x%06llX, into the middle of a command", (long long)target) <
            0) {
        return JAI_FAILED;
    }

    JAI_TRACK(core, slot)->position = target;
    return jai_jumped(core, slot);
}

static int call_to(JaiCore *core, int32_t slot, int64_t target)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    if (track->stack_depth >= JAI_STACK_DEPTH) {
        return jai_warn(core, slot, "The call stack of 8 levels is full");
    }

    track->returns[track->stack_depth++] = track->position;
    return jump(core, slot, target);
}

static int ret(JaiCore *core, int32_t slot)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    if (track->stack_depth == 0) {
        return jai_warn(core, slot, "ret without a call");
    }

    track->position = track->returns[--track->stack_depth];
    return jai_jumped(core, slot);
}

static int branch(JaiCore *core, int32_t slot, const JaiCommand *command, int *result)
{
    *result = JAI1_GO_ON;
    int64_t flags = command->operands[0];
    int64_t target;
    if (flags & INDEXED) {
        int64_t index = command->operands[1], stopped;
        if (jai1_stopped_for(core, slot, index, &stopped) < 0) {
            return JAI_FAILED;
        }

        target = jai1_read_direct(core, slot, index, stopped);
        if (flags & TABLE_FLAG) {
            int64_t table = command->operands[2];
            if (flags & BASE_REGISTER) {
                table = jai1_read_direct(core, slot, table, 0);
            }

            int64_t entry;
            if (!jai_read_bytes(core, table + OFFSET_SIZE * target, OFFSET_SIZE, &entry)) {
                *result = JAI1_FINISH;
                return jai_warn(core, slot, "The track jumps through a table outside");
            }

            target = entry;
        }
    } else {
        target = command->operands[1];
    }

    if (!holds(flags & 0x0F, JAI_TRACK(core, slot)->registers[FLAG])) {
        return JAI_OK;
    }

    return command->opcode == CALL_F ? call_to(core, slot, target) : jump(core, slot, target);
}

static int wait_for(JaiTrack *track, int64_t ticks)
{
    ticks = jai_s32(ticks);
    if (ticks == -1) {
        track->waits_for_note = 1;
        return JAI1_END_TICK;
    }

    track->wait = ticks > 0 ? ticks : 0;
    return ticks ? JAI1_END_TICK : JAI1_GO_ON;
}

//
// The commands of the table
//

static int handle(JaiCore *core, int32_t slot, int opcode, const int64_t *v, int count, int *result)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    *result = JAI1_GO_ON;
    switch (opcode) {
        case 0xC1:
            return jai1_open_child(core, slot, v[0], v[1]);
        case 0xC2:
            return track->parent != JAI_NONE ? jai1_open_child(core, track->parent, v[0], v[1]) : JAI_OK;
        case 0xC3:
            return call_to(core, slot, v[0]);
        case 0xC5:
            return ret(core, slot);
        case 0xC6:
            return holds(v[0] & 0x0F, track->registers[FLAG]) ? ret(core, slot) : JAI_OK;
        case 0xC7:
            // The game's Cmd_Jmp takes the second operand of the last command
            return jump(core, slot, core->arguments[1]);
        case 0xC9:
            if (track->stack_depth >= JAI_STACK_DEPTH) {
                return jai_warn(core, slot, "The call stack of 8 levels is full");
            }

            track->returns[track->stack_depth] = track->position;
            track->counts[track->stack_depth] = v[0] & U16;
            track->stack_depth++;
            return JAI_OK;
        case 0xCA: {
            if (track->stack_depth == 0) {
                return JAI_OK;
            }

            int top = track->stack_depth - 1;
            int64_t left = track->counts[top] - 1 > 0 ? track->counts[top] - 1 : 0;
            if (left == 0) {
                track->stack_depth = top;
                return JAI_OK;
            }

            track->counts[top] = left;
            track->position = track->returns[top];
            return jai_jumped(core, slot);
        }
        case 0xCB:
            if (v[0] < JAI_PORTS) {
                track->imports &= ~((int64_t)1 << v[0]);
                jai1_write_direct(track, v[1], track->ports[v[0]]);
            }

            return JAI_OK;
        case 0xCC:
            if (v[0] < JAI_PORTS) {
                track->exports |= (int64_t)1 << v[0];
                track->ports[v[0]] = v[1] & U16;
                jai1_exported(core, slot, v[0], v[1]);
            }

            return JAI_OK;
        case 0xCD:
        case 0xCE:
            if (v[0] < JAI_PORTS) {
                int64_t flags = opcode == 0xCD ? track->imports : track->exports;
                jai1_write_direct(track, FLAG, flags >> v[0] & 1);
            }

            return JAI_OK;
        case 0xCF:
        case 0xEA:
            *result = wait_for(track, v[0]);
            return JAI_OK;
        case CONNECT_NAME:
            // values[0] << 16 | values[1], of a table that may give it fewer
            if (count < 2) {
                return jai_python_index_error(core);
            }

            track->connection = v[0] << 16 | v[1];
            return JAI_OK;
        case 0xD1:
            if (track->parent != JAI_NONE) {
                jai1_write_port(JAI_TRACK(core, track->parent), v[0] & 0x0F, v[1]);
                core->reached++;
            }

            return JAI_OK;
        case 0xD2: {
            int32_t child = track->children[v[0] >> 4 & 0x0F];
            if (child != JAI_NONE) {
                jai1_write_port(JAI_TRACK(core, child), v[0] & 0x0F, v[1]);
                core->reached++;
            }

            return JAI_OK;
        }
        case 0xD4:
            track->last_note = (v[0] + track->final_transpose) & U8;
            return JAI_OK;
        case 0xD5:
            track->time_relation = v[0];
            return JAI_OK;
        case 0xD9: {
            track->transpose = jai_s8(v[0] & U8);
            // The game adds the parent's own transposition until the next tick
            int64_t above = track->parent != JAI_NONE ? JAI_TRACK(core, track->parent)->transpose : 0;
            track->final_transpose = (track->transpose + above) & U8;
            return JAI_OK;
        }
        case 0xDA:
            return v[0] < JAI_CHILDREN ? jai1_close_child(core, slot, v[0]) : JAI_OK;
        case 0xDF:
            if (v[0] < INTERRUPTS) {
                track->enabled |= (int64_t)1 << v[0];
                track->handlers[v[0]] = v[1];
            }

            return JAI_OK;
        case 0xE0:
            if (v[0] >= 0 && v[0] < 8) {
                track->enabled &= ~((int64_t)1 << v[0]);
            }

            return JAI_OK;
        case 0xE1:
            track->active = 0;
            return JAI_OK;
        case 0xE2:
            track->active = 1;
            return JAI_OK;
        case 0xE3: {
            int64_t wait = track->saved_wait;
            track->waits_for_note = wait == -1;
            track->wait = wait == -1 ? 0 : wait;
            track->active = 0;
            track->position = track->saved_position;
            *result = JAI1_AGAIN;
            return jai_jumped(core, slot);
        }
        case 0xE4:
            track->timer_count = v[0] & U8;
            track->timer = track->timer_interval = v[1];
            return JAI_OK;
        case 0xE7:
            jai1_write_direct(track, FLAG, NO_SYNC);
            return JAI_OK;
        case 0xFD:
        case 0xFE: {
            int64_t value = v[0] & U16;
            if (track->parent == JAI_NONE) {
                return jai_change(core, opcode == 0xFD ? JAI_TEMPO : JAI_TIMEBASE, value);
            }

            if (opcode == 0xFD) {
                track->tempo = value;
            } else {
                track->timebase = value;
            }

            track->tempo_set = 1;
            return JAI_OK;
        }
        case 0xFF:
            *result = JAI1_FINISH;
            return JAI_OK;
        default: {
            int handled;
            return jai1_settings(core, slot, opcode, v, count, &handled);
        }
    }
}

static int instruction(JaiCore *core, int32_t slot, const JaiCommand *command, int *result)
{
    *result = JAI1_GO_ON;
    int opcode = command->opcode;
    int family = opcode & FAMILY_MASK;
    JaiTrack *track = JAI_TRACK(core, slot);
    if (family == PARAM) {
        jai1_time_param(track, command);
        core->changed = 1;
        return JAI_OK;
    }

    if (family == REG) {
        int64_t settings[6];
        for (int index = 0; index < 6; index++) {
            settings[index] = track->registers[7 + index];
        }

        if (jai1_reg_param(core, slot, command) < 0) {
            return JAI_FAILED;
        }

        track = JAI_TRACK(core, slot);
        for (int index = 0; index < 6; index++) {
            if (track->registers[7 + index] != settings[index]) {
                core->changed = 1;
            }
        }

        return JAI_OK;
    }

    if (command->custom) {
        return branch(core, slot, command, result);
    }

    int64_t values[JAI_MAX_OPERANDS];
    for (int index = 0; index < command->count; index++) {
        int64_t operand = command->operands[index];
        if (command->registers >> index & 1) {
            int64_t stopped;
            if (jai1_stopped_for(core, slot, operand, &stopped) < 0) {
                return JAI_FAILED;
            }

            values[index] = jai1_exchange(core, slot, operand, stopped);
        } else {
            values[index] = operand;
        }
    }

    for (int index = 0; index < command->count && index < 8; index++) {
        core->arguments[index] = values[index];
    }

    return handle(core, slot, opcode, values, command->count, result);
}

//
// Notes
//

static int note(JaiCore *core, int32_t slot, const JaiCommand *command, int *result)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    int64_t final = track->final_transpose;
    int64_t flags = command->operands[1];
    int64_t key = (command->operands[0] + final) & U8;
    if (flags & KEY_FROM_REGISTER) {
        key = (jai1_exchange(core, slot, key, 0) + final) & U8;
    }

    int64_t target = key;
    if (flags & SWEEP) {
        key = track->last_note;
    }

    int64_t velocity = command->operands[2];
    if (velocity >= FROM_REGISTER) {
        velocity = jai1_exchange(core, slot, velocity - FROM_REGISTER, 0) & U8;
    }

    int64_t index, ticks, gate;
    if ((flags & 0x07) == JAI_GATE_SLOT) {
        index = JAI_GATE_SLOT;
        gate = command->operands[3];
        if (gate >= FROM_REGISTER) {
            gate = jai1_exchange(core, slot, gate - FROM_REGISTER, 0) & U8;
        }

        ticks = command->operands[4];
        if ((flags >> 3 & 0x03) == 1 && ticks >= FROM_REGISTER) {
            ticks = jai1_exchange(core, slot, ticks - FROM_REGISTER, 0);
        }
    } else {
        index = flags & 0x07;
        if (flags & VOICE_FROM_REGISTER) {
            index = jai1_exchange(core, slot, index - 1, 0) & U8;
            if (index >= JAI_SLOTS) {
                *result = JAI1_END_TICK;
                return JAI_OK;
            }
        }

        ticks = -1;
        gate = FULL_GATE;
    }

    track->note_flags = flags >> 5 & 3;
    int tied = (flags & TIE) != 0;
    int64_t subframes = -1;
    int failed;
    if (ticks != -1 && !tied) {
        subframes = jai1_dsp_time(core, track, ticks, gate, &failed);
        if (failed) {
            return JAI_FAILED;
        }
    }

    int played;
    if (jai1_play(core, slot, index, key, velocity, subframes, ticks != -1, ticks, track->gate_mode,
                  &played) < 0) {
        return JAI_FAILED;
    }

    track = JAI_TRACK(core, slot);
    track->note_played = (uint8_t)played;
    track->note_ticks = ticks;
    track->gate_mode = (uint8_t)tied;
    if (flags & SWEEP) {
        int64_t steps = subframes;
        if (steps == -1) {
            steps = jai1_dsp_time(core, track, ticks, gate, &failed);
            if (failed) {
                return JAI_FAILED;
            }
        }

        if (jai1_sweep(core, slot, (target + final) & U8, steps & U32) < 0) {
            return JAI_FAILED;
        }

        key = target;
    }

    track = JAI_TRACK(core, slot);
    track->last_note = key;
    if (ticks == -1) {
        *result = JAI1_GO_ON;
        return JAI_OK;
    }

    track->wait = ticks;
    if (ticks == 0) {
        track->wait = 0;
        track->waits_for_note = 1;
    }

    *result = JAI1_END_TICK;
    return JAI_OK;
}

static int note_off(JaiCore *core, int32_t slot, const JaiCommand *command)
{
    int64_t release = command->operands[1] == JAI_NONE ? 0 : command->operands[1];
    if (release > SHORT_RELEASE) {
        release = (release - 98) * 20;
    }

    return jai1_release_note(core, slot, command->operands[0], release);
}

//
// Ticks
//

static void count_timer(JaiTrack *track)
{
    if (!track->timer) {
        return;
    }

    track->timer--;
    if (track->timer) {
        return;
    }

    raise_interrupt(track, TIMER_INTERRUPT);
    if (track->timer_count) {
        track->timer_count--;
        if (track->timer_count) {
            track->timer = track->timer_interval;
        }
    } else {
        track->timer = track->timer_interval;
    }
}

static int try_interrupt(JaiCore *core, int32_t slot)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    if (track->active) {
        return JAI_OK;
    }

    int64_t raised = track->enabled & track->raised;
    if (!raised) {
        return JAI_OK;
    }

    int kind = 0;
    while (!(raised >> kind & 1)) {
        kind++;
    }

    int64_t mask = (int64_t)1 << kind;
    track->saved_position = track->position;
    track->position = track->handlers[kind];
    track->active = mask;
    track->saved_wait = track->waits_for_note ? -1 : track->wait;
    track->wait = 0;
    track->waits_for_note = 0;
    track->raised ^= mask;
    return jai_jumped(core, slot);
}

static int run_command(JaiCore *core, int32_t slot, int *result)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    int64_t position = track->position;
    const JaiCommand *prepared = jai_command_at(core, position);
    if (prepared == NULL) {
        return JAI_FAILED;
    }

    JaiCommand command = *prepared;
    if (command.kind == JAI_NOT_CODE) {
        *result = JAI1_FINISH;
        return jai_warn(core, slot, "The track runs into bytes at 0x%06llX that aren't code",
                        (long long)position);
    }

    JAI_TRACK(core, slot)->position = command.end;
    *result = JAI1_GO_ON;
    switch (command.kind) {
        case JAI_NOTE_1:
            return note(core, slot, &command, result);
        case JAI_NOTE_OFF_1:
            return note_off(core, slot, &command);
        case JAI_WAIT_1:
            JAI_TRACK(core, slot)->wait = command.operands[0];
            *result = JAI1_END_TICK;
            return JAI_OK;
        case JAI_INSTRUCTION_1:
            return instruction(core, slot, &command, result);
        case JAI_PRINTF_1:
            return JAI_OK;
        default:
            *result = JAI1_FINISH;
            return JAI_OK;
    }
}

static int run_commands(JaiCore *core, int32_t slot, int *result)
{
    int64_t commands = 0;
    for (;;) {
        if (++commands > JAI_MAX_COMMANDS_PER_TICK) {
            return JAI_HANG;
        }

        size_t index = 0;
        if (core->tracing && jai_trace_begin(core, slot, &index) < 0) {
            return JAI_FAILED;
        }

        int status = run_command(core, slot, result);
        if (core->tracing) {
            jai_trace_end(core, slot, index);
        }

        if (status != JAI_OK) {
            return status;
        }

        if (*result != JAI1_GO_ON) {
            return JAI_OK;
        }
    }
}

int jai1_run_tick(JaiCore *core, int32_t slot, int *finished)
{
    *finished = 0;
    JaiTrack *track = JAI_TRACK(core, slot);
    int64_t above = track->parent != JAI_NONE ? JAI_TRACK(core, track->parent)->final_transpose : 0;
    track->final_transpose = (track->transpose + above) & U8;
    if (track->enabled) {
        raise_interrupt(track, TICK_INTERRUPT);
    }

    if (track->timer) {
        count_timer(track);
    }

    core->ran = 0;
    int64_t agains = 0;
    for (;;) {
        track = JAI_TRACK(core, slot);
        if (track->enabled && !track->active && try_interrupt(core, slot) < 0) {
            return JAI_FAILED;
        }

        track = JAI_TRACK(core, slot);
        if (track->waits_for_note) {
            int64_t stopped;
            if (jai1_stopped(core, slot, &stopped) < 0) {
                return JAI_FAILED;
            }

            if (!(stopped & 1)) {
                return JAI_OK;
            }

            JAI_TRACK(core, slot)->waits_for_note = 0;
        } else if (track->wait > 0) {
            track->wait--;
            if (track->wait) {
                return JAI_OK;
            }

            int gate = track->note_ticks != -1 && !track->note_flags;
            if (gate && track->note_played) {
                track->slots[JAI_GATE_SLOT] = 0;
            }
        }

        core->ran = 1;
        int result;
        int status = run_commands(core, slot, &result);
        if (status != JAI_OK) {
            return status;
        }

        if (result != JAI1_AGAIN) {
            *finished = result == JAI1_FINISH;
            return JAI_OK;
        }

        if (++agains > JAI_MAX_COMMANDS_PER_TICK) {
            return JAI_HANG;
        }
    }
}
