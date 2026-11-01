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

static int holds(JaiCore *core, int32_t slot, int64_t condition, int *result)
{
    int64_t flag = track_of(core, slot)->registers[FLAG];
    switch (condition) {
        case 0:
            *result = 1;
            return JAI_OK;
        case 1:
            *result = flag == 0;
            return JAI_OK;
        case 2:
            *result = flag != 0;
            return JAI_OK;
        case 3:
            *result = flag == 1;
            return JAI_OK;
        case 4:
            *result = flag >= 0x8000;
            return JAI_OK;
        case 5:
            *result = flag < 0x8000;
            return JAI_OK;
        default:
            *result = 0;
            return jai_warn(core, slot, "Unexpected condition flag");
    }
}

static int jump(JaiCore *core, int32_t slot, int64_t target)
{
    track_of(core, slot)->position = target;
    return jai_jumped(core, slot);
}

static int call_to(JaiCore *core, int32_t slot, int64_t target)
{
    JaiTrack *track = track_of(core, slot);
    if (track->stack_depth >= JAI_STACK_DEPTH) {
        return jai_warn(core, slot, "Cannot exec call command");
    }

    track->returns[track->stack_depth++] = track->position;
    track->position = target;
    return jai_jumped(core, slot);
}

static int ret(JaiCore *core, int32_t slot)
{
    JaiTrack *track = track_of(core, slot);
    if (track->stack_depth == 0) {
        return jai_warn(core, slot, "cannot ret for call-stack is NULL");
    }

    track->position = track->returns[--track->stack_depth];
    return jai_jumped(core, slot);
}

static int through_table(JaiCore *core, int32_t slot, int64_t index, int64_t table, int calls, int *finish)
{
    int64_t target;
    int found;
    if (jai2_read_data(core, slot, table + OFFSET_SIZE * index, OFFSET_SIZE, &target, &found) < 0) {
        return JAI_FAILED;
    }

    if (!found) {
        *finish = 1;
        return JAI_OK;
    }

    return calls ? call_to(core, slot, target) : jump(core, slot, target);
}

static int child_of(JaiCore *core, int32_t slot, int64_t child_port, int32_t *child)
{
    *child = track_of(core, slot)->children[child_port >> 4 & 0x0F];
    return *child == JAI_NONE ? jai_warn(core, slot, "child == NULL") : JAI_OK;
}

static int has_port(JaiCore *core, int32_t slot, int64_t port, int *has)
{
    *has = port < JAI_PORTS;
    return *has ? JAI_OK : jai_warn(core, slot, "Tracks have no port %lld", (long long)port);
}

static int handle(JaiCore *core, int32_t slot, int opcode, const int64_t *v, int *finish)
{
    JaiTrack *track = track_of(core, slot);
    int result;
    switch (opcode) {
        case 0xB1:
            return jai2_note_on(core, slot, v[1], v[0], v[2]);
        case 0xB2:
            if (v[0] >= JAI_SLOTS) {
                return jai_warn(core, slot, "A track has no note %lld to release", (long long)v[0]);
            }

            return jai2_release_slot(core, slot, (int)v[0]);
        case 0xB3:
            if (jai2_gate_on(core, slot, v[1], v[2], v[3], v[0]) < 0) {
                return JAI_FAILED;
            }

            track = track_of(core, slot);
            if (v[3]) {
                track->wait = jai_s32(v[3]);
            } else {
                track->waits_for_note = 1;
            }

            return JAI_OK;
        case 0xB4:
            if (v[0] >= KEY_LIMIT) {
                return jai_warn(core, slot, "Too large latest key");
            }

            track->latest_key = (v[0] + jai_transpose_total(core, slot)) & U8;
            return JAI_OK;
        case 0xB8:
            return jai2_move(core, slot, v[0], jai2_from_byte(v[1]), 0);
        case 0xB9:
            return jai2_move(core, slot, v[0], jai2_from_half(v[1]), 0);
        case 0xBA:
            return jai2_move(core, slot, v[0], jai2_from_byte(v[1]), v[2]);
        case 0xBB:
            return jai2_move(core, slot, v[0], jai2_from_half(v[1]), v[2]);
        case 0xC1:
            if (v[0] >= MAX_CHILDREN) {
                return jai_warn(core, slot, "Cannot open child track");
            }

            return jai2_open_child(core, slot, v[0], v[1]);
        case 0xC2:
            return v[0] < MAX_CHILDREN ? jai2_close_child(core, slot, v[0]) : JAI_OK;
        case 0xC3:
            return call_to(core, slot, v[0]);
        case 0xC4:
            if (holds(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            return result ? call_to(core, slot, v[1]) : JAI_OK;
        case 0xC5:
            return ret(core, slot);
        case 0xC6:
            if (holds(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            return result ? ret(core, slot) : JAI_OK;
        case 0xC7:
            return jump(core, slot, v[0]);
        case 0xC8:
            if (holds(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            return result ? jump(core, slot, v[1]) : JAI_OK;
        case 0xC9:
        case 0xCA:
            return through_table(core, slot, v[0], v[1], opcode == 0xCA, finish);
        case 0xCB:
            if (track->stack_depth >= JAI_STACK_DEPTH) {
                return jai_warn(core, slot, "Cannot exec loopStart command");
            }

            track->returns[track->stack_depth] = track->position;
            track->counts[track->stack_depth] = v[0] & U16;
            track->stack_depth++;
            return JAI_OK;
        case 0xCC: {
            if (track->stack_depth == 0) {
                return jai_warn(core, slot, "cannot loopE for call-stack is NULL");
            }

            int top = track->stack_depth - 1;
            int64_t count = track->counts[top] - 1 > 0 ? track->counts[top] - 1 : 0;
            if (count == 0) {
                track->stack_depth = top;
                return JAI_OK;
            }

            track->counts[top] = count;
            track->position = track->returns[top];
            return jai_jumped(core, slot);
        }
        case 0xD0:
            if (has_port(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            return result
                       ? jai2_write_register(core, slot, v[1], jai2_read_import(track_of(core, slot), v[0]))
                       : JAI_OK;
        case 0xD1:
            if (has_port(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            if (result) {
                track = track_of(core, slot);
                track->exports |= (int64_t)1 << v[0];
                track->ports[v[0]] = v[1] & U16;
            }

            return JAI_OK;
        case 0xD2:
        case 0xD3:
            if (has_port(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            if (result) {
                track = track_of(core, slot);
                int64_t flags = opcode == 0xD2 ? track->imports : track->exports;
                jai2_registers_write(track, FLAG, flags >> v[0] & 1);
            }

            return JAI_OK;
        case 0xD4:
        case 0xD6:
            if (track->parent == JAI_NONE) {
                return jai_warn(core, slot, "parent == NULL");
            }

            if (has_port(core, slot, v[0], &result) < 0) {
                return JAI_FAILED;
            }

            if (!result) {
                return JAI_OK;
            }

            track = track_of(core, slot);
            if (opcode == 0xD4) {
                jai2_write_port(track_of(core, track->parent), v[0], v[1]);
                return JAI_OK;
            }

            return jai2_write_register(core, slot, v[1],
                                       jai2_read_export(track_of(core, track->parent), v[0]));
        case 0xD5:
        case 0xD7: {
            int32_t child;
            if (child_of(core, slot, v[0], &child) < 0) {
                return JAI_FAILED;
            }

            if (child == JAI_NONE) {
                return JAI_OK;
            }

            if (opcode == 0xD5) {
                jai2_write_port(track_of(core, child), v[0] & 0x0F, v[1]);
                return JAI_OK;
            }

            return jai2_write_register(core, slot, v[1],
                                       jai2_read_export(track_of(core, child), v[0] & 0x0F));
        }
        case 0xD8:
            return jai2_write_register(core, slot, v[0], v[1]);
        case 0xD9:
        case 0xDA:
            return jai2_reg(core, slot, v[0], v[1], v[2]);
        case 0xDB:
            if (v[0] != OP_NEGATE) {
                return jai_warn(core, slot, "cmdRegUni Not Supported RegCmdType");
            }

            return jai2_write_register(core, slot, v[1], -jai2_read_register(core, slot, v[1]) & U32);
        case 0xDC:
            return jai2_reg_table_load(core, slot, v, finish);
        case 0xE0:
            return jai2_first_track_sets(core, slot, JAI_TEMPO, v[0] & U16);
        case 0xE1:
            track->bank = v[0] >> 8 & U8;
            track->program = v[0] & U8;
            return JAI_OK;
        case 0xE2:
            track->bank = v[0] & U8;
            return JAI_OK;
        case 0xE3:
            track->program = v[0] & U8;
            return JAI_OK;
        case 0xE7:
            if (jai2_has_oscillator(core, slot, v[0])) {
                track_of(core, slot)->envelope_scales[v[0]] = jai_f32(jai_f32((double)v[1]) / 16383.0);
            }

            return core->failure ? JAI_FAILED : JAI_OK;
        case 0xE8:
            if (jai2_has_oscillator(core, slot, v[0])) {
                track = track_of(core, slot);
                track->has_envelope[v[0]] = 1;
                track->envelopes[v[0]] = v[1];
                if (v[0] == 0) {
                    track->has_adsr = 0;
                }
            }

            return core->failure ? JAI_FAILED : JAI_OK;
        case 0xE9:
            track->has_adsr = 1;
            for (int index = 0; index < 4; index++) {
                track->adsr[index] = jai_s16(v[index]);
            }

            track->has_envelope[0] = 0;
            track->envelope_scales[0] = 1.0;
            track->direct_release = v[4] & U16;
            return JAI_OK;
        case 0xEA:
            if (v[0] >= JAI_MIX_LINES) {
                return jai_warn(core, slot, "Tracks have no mix line %lld", (long long)v[0]);
            }

            track->mix[v[0]] = v[1] & U16;
            core->changed = 1;
            return JAI_OK;
        case 0xEB:
            if (v[0] >= IIR_CUTOFFS) {
                return jai_warn(core, slot, "Too large cutoff");
            }

            track->iir_cutoff = v[0];
            track->filter_mode |= IIR_MODE;
            core->changed = 1;
            return JAI_OK;
        case 0xEC:
            for (int index = 0; index < JAI_FILTER_TAPS; index++) {
                track->iir[index] = index < 4 ? jai_s16(v[index]) : 0;
            }

            track->iir_cutoff = -1;
            track->filter_mode |= IIR_MODE;
            core->changed = 1;
            return JAI_OK;
        case 0xED:
            return jai2_fir_set(core, slot, v[0], finish);
        case 0xF1:
            track->wait = jai_s32(v[0]);
            return JAI_OK;
        case 0xF3:
            track->interrupt_table = v[0];
            return JAI_OK;
        case 0xF4:
            track->interrupt_mask |= v[0] & U16;
            return JAI_OK;
        case 0xF5:
            track->interrupt_mask &= ~v[0] & U16;
            return JAI_OK;
        case 0xF6:
            if (track->has_interrupted_at) {
                track->position = track->interrupted_at;
                track->has_interrupted_at = 0;
                if (jai_jumped(core, slot) < 0) {
                    return JAI_FAILED;
                }
            }

            return jai2_check_interrupt(core, slot);
        case 0xF7:
            track->has_interrupted_at = 0;
            return jai2_check_interrupt(core, slot);
        case 0xF8:
            track->timer_count = v[0] & U8;
            track->timer = track->timer_interval = v[1];
            return JAI_OK;
        case 0xF9:
            jai2_registers_write(track, FLAG, jai2_sync_cpu(core, v[0]) & U16);
            return JAI_OK;
        case 0xFF:
            *finish = 1;
            return JAI_OK;
        default:
            return JAI_OK;
    }
}

static int run_command(JaiCore *core, int32_t slot, int *finish)
{
    *finish = 0;
    JaiTrack *track = track_of(core, slot);
    int64_t position = track->position;
    const JaiCommand *prepared = jai_command_at(core, position);
    if (prepared == NULL) {
        return JAI_FAILED;
    }

    JaiCommand command = *prepared;
    if (command.kind == JAI_NOT_CODE) {
        *finish = 1;
        return jai_warn(core, slot, "The track runs into bytes at 0x%06llX that aren't code",
                        (long long)position);
    }

    track->position = command.end;
    int64_t values[JAI_MAX_OPERANDS];
    switch (command.kind) {
        case JAI_HANDLE:
            return handle(core, slot, command.opcode, command.operands, finish);
        case JAI_HANDLE_REGISTERS:
            for (int index = 0; index < command.count; index++) {
                values[index] = (command.registers >> index & 1)
                                    ? jai2_read_register(core, slot, command.operands[index])
                                    : command.operands[index];
            }

            return handle(core, slot, command.opcode, values, finish);
        case JAI_WAIT:
            track->wait = command.operands[0];
            return JAI_OK;
        case JAI_NOTE_ON:
            return jai2_note_on(core, slot, command.operands[0], command.operands[1], command.operands[2]);
        case JAI_GATE:
            if (jai2_gate_on(core, slot, command.operands[0], command.operands[1], command.operands[2],
                             command.operands[3]) < 0) {
                return JAI_FAILED;
            }

            track = track_of(core, slot);
            if (command.operands[2]) {
                track->wait = jai_s32(command.operands[2]);
            } else {
                track->waits_for_note = 1;
            }

            return JAI_OK;
        case JAI_NOTE_OFF:
            return jai2_release_slot(core, slot, (int)command.operands[0]);
        case JAI_GATE_OFF:
            return jai_warn(core, slot, "noteoff for note_id == 0");
        default:
            return JAI_OK;
    }
}

static int run_next(JaiCore *core, int32_t slot, int *finish)
{
    if (!core->tracing) {
        return run_command(core, slot, finish);
    }

    size_t index;
    if (jai_trace_begin(core, slot, &index) < 0) {
        return JAI_FAILED;
    }

    int status = run_command(core, slot, finish);
    jai_trace_end(core, slot, index);
    return status;
}

int jai2_run_tick(JaiCore *core, int32_t slot, int *finished)
{
    *finished = 0;
    JaiTrack *track = track_of(core, slot);
    jai2_raise_interrupt(track, TICK_INTERRUPT);
    jai2_count_timer(track);
    if (track->waits_for_note) {
        if (track->slots[JAI_GATE_SLOT]) {
            return JAI_OK;
        }

        track->waits_for_note = 0;
    }

    if (track->wait > 0) {
        track->wait--;
    }

    if (jai2_check_interrupt(core, slot) < 0) {
        return JAI_FAILED;
    }

    int64_t commands = 0;
    for (;;) {
        track = track_of(core, slot);
        if (!(track->wait == 0 || track->has_interrupted_at) || track->waits_for_note) {
            return JAI_OK;
        }

        if (++commands > JAI_MAX_COMMANDS_PER_TICK) {
            return JAI_HANG;
        }

        int finish;
        if (run_next(core, slot, &finish) < 0) {
            return JAI_FAILED;
        }

        if (finish) {
            *finished = 1;
            return JAI_OK;
        }
    }
}

int jai2_wakes_by_interrupt(JaiTrack *track)
{
    if (track->has_interrupted_at || (track->interrupts & track->interrupt_mask)) {
        return 1;
    }

    if (track->interrupt_mask >> TICK_INTERRUPT & 1) {
        return 1;
    }

    return track->timer && (track->interrupt_mask >> TIMER_INTERRUPT & 1);
}
