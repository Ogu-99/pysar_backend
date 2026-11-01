#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define TRACK_POOL          256
#define CLOSING_RELEASE     10
#define TICK                1.0
#define OWN_VALUES          1
#define OWN_REGISTERS       2
#define BORROWS             4
#define CHILD_FROM_REGISTER 0x20
#define MIXED_PAN           2
#define NO_ROUTE            15

static const double TIMED_STARTS[JAI_TIMED] = {1.0, 0.0, 0.0, 0.5, 0.0, 0.0, 1.0, 1.0, 1.0,
                                               1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.5, 0.0};
static const int64_t INHERITED[] = {6, 7, 8, 9, 10, 11, 12, 13};

static JaiTrack *track_of(JaiCore *core, int32_t slot)
{
    return JAI_TRACK(core, slot);
}

static int mark_dirty(JaiCore *core, int32_t path)
{
    // self._dirty.add(number)
    JaiPath *entry = JAI_PATH(core, path);
    if (entry->dirty) {
        return JAI_OK;
    }

    entry->dirty = 1;
    int32_t *item = jai_array_push(&core->dirty);
    if (item == NULL) {
        return jai_out_of_memory(core);
    }

    *item = path;
    return JAI_OK;
}

static void forget_path(JaiCore *core, int32_t path)
{
    JaiPath *entry = JAI_PATH(core, path);
    entry->has_reported = 0;
    entry->has_round = 0;
    entry->has_combined = 0;
    entry->moving = 0;
    entry->watching = 0;
}

//
// Tracks
//

static void init_track(JaiCore *core, JaiTrack *track)
{
    jai2_init_track(track);
    int64_t *regs = track->registers;
    regs[6] = 0x00F0;
    regs[7] = 0x0C;
    regs[8] = 0;
    regs[9] = 1;
    regs[10] = 1;
    regs[11] = 0x7FFF;
    regs[12] = 0x4000;
    regs[13] = 0x40;
    jai1_mirror(track);
    for (int index = 0; index < JAI_TIMED; index++) {
        track->timed[index].value = track->timed[index].target = TIMED_STARTS[index];
    }

    track->flags = OWN_VALUES | OWN_REGISTERS;
    track->tempo = 120;
    track->tempo_factor = 1.0;
    track->time_relation = 1;
    track->pause_status = 10;
    track->routes[0] = track->routes[1] = NO_ROUTE;
    for (int index = 0; index < 3; index++) {
        track->pan_types[index] = track->parent_pan_types[index] = MIXED_PAN;
    }

    jai1_start_oscillators(core, track);
}

static int32_t new_track(JaiCore *core, int32_t parent, uint8_t index, int64_t position)
{
    int32_t slot = jai_track_new(core, parent, index, position);
    if (slot < 0) {
        jai_out_of_memory(core);
        return -1;
    }

    JaiTrack *track = track_of(core, slot);
    init_track(core, track);
    JaiPath *path = JAI_PATH(core, track->path);
    track->muted = (uint8_t)(path->muted && !path->opened);
    path->opened = 1;
    if (jai_set_open(core, slot) < 0) {
        return -1;
    }

    int32_t id = track_of(core, slot)->path;
    forget_path(core, id);
    if (mark_dirty(core, id) < 0) {
        return -1;
    }

    core->changed = 1;
    JaiEvent *event = jai_event(core, JAI_EVENT_TRACK_START, id);
    if (event == NULL) {
        return -1;
    }

    event->u.position = position;
    return slot;
}

static void inherit(JaiTrack *track, const JaiTrack *parent, int64_t flags)
{
    track->flags = flags;
    track->tempo = parent->tempo;
    track->tempo_factor = parent->tempo_factor;
    track->timebase = parent->timebase;
    track->time_relation = parent->time_relation;
    track->pause_status = parent->pause_status;
    track->ticks_per_subframe = parent->ticks_per_subframe;
    if (flags & OWN_REGISTERS) {
        return;
    }

    for (size_t index = 0; index < sizeof(INHERITED) / sizeof(INHERITED[0]); index++) {
        track->registers[INHERITED[index]] = parent->registers[INHERITED[index]];
    }

    for (int index = 0; index < 3; index++) {
        track->pan_types[index] = parent->pan_types[index];
        track->parent_pan_types[index] = parent->parent_pan_types[index];
    }

    jai1_mirror(track);
}

static int close_track(JaiCore *core, int32_t slot)
{
    jai_track_ref(core, slot);
    int32_t children[JAI_CHILDREN];
    int count = 0;
    for (int index = 0; index < JAI_CHILDREN; index++) {
        int32_t child = track_of(core, slot)->children[index];
        if (child != JAI_NONE) {
            children[count++] = child;
            jai_track_ref(core, child);
        }
    }

    int status = JAI_OK;
    for (int index = 0; index < count && status == JAI_OK; index++) {
        status = close_track(core, children[index]);
    }

    for (int index = 0; index < count; index++) {
        jai_track_unref(core, children[index]);
    }

    for (int index = 0; index < JAI_CHILDREN && status == JAI_OK; index++) {
        jai_set_child(core, slot, index, JAI_NONE);
    }

    for (int index = 0; index < JAI_SLOTS && status == JAI_OK; index++) {
        status = jai1_release_note(core, slot, index, CLOSING_RELEASE);
    }

    if (status == JAI_OK) {
        JaiTrack *track = track_of(core, slot);
        track->is_open = 0;
        int32_t path = track->path;
        if (jai_open_track(core, path) == slot) {
            forget_path(core, path);
        }

        jai_unset_open(core, slot);
        status = jai_event(core, JAI_EVENT_TRACK_END, path) ? JAI_OK : JAI_FAILED;
    }

    jai_track_unref(core, slot);
    return status;
}

int jai1_open_child(JaiCore *core, int32_t slot, int64_t flags, int64_t position)
{
    int64_t index = flags & 0x0F;
    int64_t own = (flags & 0xC0) >> 6;
    if (flags & CHILD_FROM_REGISTER) {
        own = BORROWS;
        index = jai1_read_direct(core, slot, index, 0);
    }

    if (index >= JAI_CHILDREN || index < 0) {
        return JAI_OK;
    }

    int32_t old = track_of(core, slot)->children[index];
    if (old != JAI_NONE) {
        if (close_track(core, old) < 0) {
            return JAI_FAILED;
        }
    } else if (core->open_count >= TRACK_POOL) {
        return jai_warn(core, slot, "The 256 tracks of jaudio are taken");
    }

    int32_t child = new_track(core, slot, (uint8_t)index, position);
    if (child < 0) {
        return JAI_FAILED;
    }

    inherit(track_of(core, child), track_of(core, slot), own);
    jai_set_child(core, slot, (int)index, child);
    return JAI_OK;
}

int jai1_close_child(JaiCore *core, int32_t slot, int64_t index)
{
    int32_t child = track_of(core, slot)->children[index];
    if (child == JAI_NONE) {
        return JAI_OK;
    }

    if (close_track(core, child) < 0) {
        return JAI_FAILED;
    }

    jai_set_child(core, slot, (int)index, JAI_NONE);
    return JAI_OK;
}

int jai1_begin(JaiCore *core)
{
    for (int parameter = JAI_TEMPO; parameter <= JAI_TIMEBASE; parameter++) {
        JaiEvent *event = jai_event(core, JAI_EVENT_PLAYER_CHANGE, JAI_NONE);
        if (event == NULL) {
            return JAI_FAILED;
        }

        event->tick = 0;
        event->time = 0.0;
        event->u.player.parameter = parameter;
        event->u.player.value = parameter == JAI_TEMPO ? core->tempo : core->timebase;
    }

    int32_t root = new_track(core, JAI_NONE, 0, core->start_position);
    if (root < 0) {
        return JAI_FAILED;
    }

    core->root = root;
    jai_track_ref(core, root);
    for (int64_t index = 0; index < core->port_count; index++) {
        jai1_write_port(track_of(core, root), core->port_numbers[index], core->port_values[index]);
    }

    return JAI_OK;
}

//
// The request
//

static const uint8_t *request_path(JaiCore *core)
{
    return core->request_path.data;
}

static int path_starts(JaiCore *core, int32_t path, const uint8_t *prefix, size_t size)
{
    JaiPath *entry = JAI_PATH(core, path);
    return (size_t)entry->depth >= size && (size == 0 || memcmp(jai_path_of(core, path), prefix, size) == 0);
}

static int runs(JaiCore *core, JaiTrack *track)
{
    if (core->requested == JAI_NONE) {
        if (!core->has_request) {
            return 1;
        }

        JaiPath *entry = JAI_PATH(core, track->path);
        size_t depth = (size_t)entry->depth, size = core->request_path.size;
        size_t shorter = depth < size ? depth : size;
        return shorter == 0 || memcmp(jai_path_of(core, track->path), request_path(core), shorter) == 0;
    }

    JaiTrack *requested = track_of(core, core->requested);
    JaiPath *wanted = JAI_PATH(core, requested->path);
    return path_starts(core, track->path, jai_path_of(core, requested->path), (size_t)wanted->depth);
}

static int send_request(JaiCore *core)
{
    if (!core->has_request || core->requested != JAI_NONE || core->request_path_id < 0) {
        return JAI_OK;
    }

    int32_t slot = jai_open_track(core, core->request_path_id);
    if (slot == JAI_NONE) {
        return JAI_OK;
    }

    for (int64_t index = 0; index < core->request_port_count; index++) {
        jai1_write_port(track_of(core, slot), core->request_port_numbers[index],
                        core->request_port_values[index]);
    }

    core->requested = slot;
    jai_track_ref(core, slot);
    core->changed = 1;
    if (mark_dirty(core, track_of(core, slot)->path) < 0) {
        return JAI_FAILED;
    }

    for (int32_t above = track_of(core, slot)->parent; above != JAI_NONE;
         above = track_of(core, above)->parent) {
        if (track_of(core, above)->parent != JAI_NONE && track_of(core, above)->tempo_set) {
            core->direct = 0;
        }
    }

    return JAI_OK;
}

void jai1_exported(JaiCore *core, int32_t slot, int64_t port, int64_t value)
{
    if (!core->has_request || slot != core->requested || !core->has_request_done) {
        return;
    }

    if (core->request_done_port == port && core->request_done_value == (value & U16)) {
        core->done = 1;
    }
}

int jai1_jumps_into_command(JaiCore *core, int64_t target)
{
    int64_t low = 0, high = core->start_count;
    while (low < high) {
        int64_t middle = (low + high) / 2;
        if (core->starts[middle] <= target) {
            low = middle + 1;
        } else {
            high = middle;
        }
    }

    int64_t index = low - 1;
    if (index < 0) {
        return 0;
    }

    return core->starts[index] != target && core->starts_commands[index];
}

//
// Ticks
//

static int move_parameters(JaiCore *core, int32_t slot)
{
    JaiTrack *track = track_of(core, slot);
    int32_t path = track->path;
    int moving = 0;
    for (int index = 0; index < JAI_TIMED; index++) {
        JaiTimed *param = &track->timed[index];
        if (param->duration > 0.0) {
            param->value = jai_f32(param->value + param->step);
            param->duration = jai_f32(param->duration - 1.0);
            jai1_moved(track, index, param->value);
            core->changed = 1;
            if (mark_dirty(core, path) < 0) {
                return JAI_FAILED;
            }

            track = track_of(core, slot);
            moving = moving || track->timed[index].duration > 0.0;
        }
    }

    JAI_PATH(core, path)->moving = (uint8_t)moving;
    return JAI_OK;
}

static int tick(JaiCore *core, int32_t slot, int *finished)
{
    *finished = 0;
    JaiTrack *track = track_of(core, slot);
    if (track->tempo_set && track->parent != JAI_NONE) {
        int64_t above = track_of(core, track->parent)->tempo;
        double ratio = 1.0;
        if (above != 0) {
            ratio = jai_f32((double)track->tempo / (double)above);
            ratio = ratio < 1.0 ? ratio : 1.0;
        }

        track->accumulator = jai_f32(track->accumulator + ratio);
        if (track->accumulator < TICK) {
            return JAI_OK;
        }

        track->accumulator = jai_f32(track->accumulator - TICK);
    }

    if ((core->requested == JAI_NONE && !core->has_request) || runs(core, track)) {
        size_t events = core->events.count;
        int64_t random_flow = core->random_flow, reached = core->reached;
        int done;
        int status = jai1_run_tick(core, slot, &done);
        if (status != JAI_OK) {
            return status;
        }

        if (done) {
            *finished = 1;
            return JAI_OK;
        }

        int32_t path = track_of(core, slot)->path;
        if ((core->ran || JAI_PATH(core, path)->moving) && move_parameters(core, slot) < 0) {
            return JAI_FAILED;
        }

        if (core->ran) {
            int quiet =
                core->events.count == events && core->random_flow == random_flow && core->reached == reached;
            if (mark_dirty(core, path) < 0 || jai1_note_round(core, slot, quiet) < 0) {
                return JAI_FAILED;
            }
        }
    }

    if (!jai_has_children(track_of(core, slot))) {
        return JAI_OK;
    }

    for (int index = 0; index < JAI_CHILDREN; index++) {
        int32_t child = track_of(core, slot)->children[index];
        if (child == JAI_NONE) {
            continue;
        }

        jai_track_ref(core, child);
        int child_done;
        int status = tick(core, child, &child_done);
        if (status == JAI_OK && child_done) {
            status = close_track(core, child);
            if (status == JAI_OK) {
                jai_set_child(core, slot, index, JAI_NONE);
            }
        }

        jai_track_unref(core, child);
        if (status != JAI_OK) {
            return status;
        }
    }

    return JAI_OK;
}

static int follow(JaiCore *core)
{
    for (size_t index = 0; index < core->following.count; index++) {
        jai_track_unref(core, JAI_AT(core->following, int32_t, index));
    }

    core->following.count = 0;
    int32_t requested = core->requested;
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        int32_t slot = JAI_AT(core->open_tracks, int32_t, place);
        if (requested != JAI_NONE) {
            JaiTrack *wanted = track_of(core, requested);
            JaiPath *entry = JAI_PATH(core, wanted->path);
            if (!path_starts(core, track_of(core, slot)->path, jai_path_of(core, wanted->path),
                             (size_t)entry->depth)) {
                continue;
            }
        }

        int32_t *item = jai_array_push(&core->following);
        if (item == NULL) {
            return jai_out_of_memory(core);
        }

        *item = slot;
        jai_track_ref(core, slot);
    }

    return JAI_OK;
}

int jai1_run_tracks(JaiCore *core)
{
    core->jump_epoch++;
    core->jumped.count = 0;
    if (jai1_end_timeouts(core) < 0) {
        return JAI_FAILED;
    }

    int32_t root = core->root, focus = core->requested;
    int done, status = JAI_OK;
    if (focus != JAI_NONE && core->direct) {
        int32_t parent = track_of(core, focus)->parent;
        if (track_of(core, focus)->is_open) {
            status = tick(core, focus, &done);
            if (status == JAI_OK && done) {
                status = close_track(core, focus);
                if (status == JAI_OK && parent != JAI_NONE) {
                    jai_set_child(core, parent, track_of(core, focus)->index, JAI_NONE);
                }
            }
        }
    } else if (root != JAI_NONE && track_of(core, root)->is_open) {
        status = tick(core, root, &done);
        if (status == JAI_OK && done) {
            status = close_track(core, root);
        }
    }

    if (status != JAI_OK) {
        return status;
    }

    if (send_request(core) < 0 || jai1_report_values(core) < 0) {
        return JAI_FAILED;
    }

    return follow(core);
}

int jai1_finished(JaiCore *core)
{
    return core->done || (core->root != JAI_NONE && !track_of(core, core->root)->is_open);
}

int jai1_stuck(JaiCore *core, int32_t slot)
{
    JaiTrack *track = track_of(core, slot);
    if (track->tempo_set && track->parent != JAI_NONE && track->tempo == 0) {
        return 1;
    }

    if (!track->waits_for_note) {
        return 0;
    }

    JaiVoice *voice = track->slots[0] ? jai_voice(core, track->slots[0]) : NULL;
    return voice != NULL && !voice->has_end;
}

int jai1_polling(JaiCore *core, int64_t tick, JaiArray *polling)
{
    polling->count = 0;
    JaiArray *from = core->skipping ? &core->spinning : &core->round_paths;
    for (size_t index = 0; index < from->count; index++) {
        int32_t path = JAI_AT(*from, int32_t, index);
        JaiPath *entry = JAI_PATH(core, path);
        int polls = core->skipping ? entry->spinning
                                   : (entry->has_round && entry->round_spins && entry->round_tick == tick);
        if (polls) {
            int32_t *item = jai_array_push(polling);
            if (item == NULL) {
                return jai_out_of_memory(core);
            }

            *item = path;
        }
    }

    return JAI_OK;
}

int jai1_stall(JaiCore *core, int *reason)
{
    *reason = 0;
    size_t count = core->following.count;
    if (!count) {
        return JAI_OK;
    }

    const int32_t *tracks = (const int32_t *)core->following.data;
    int all_stuck = 1, any_stuck = 0;
    for (size_t index = 0; index < count; index++) {
        int stuck = jai1_stuck(core, tracks[index]);
        all_stuck = all_stuck && stuck;
        any_stuck = any_stuck || stuck;
    }

    if (!all_stuck) {
        JaiArray *polling = &core->going_paths;
        if (jai1_polling(core, core->tick, polling) < 0) {
            return JAI_FAILED;
        }

        int64_t epoch = ++core->poll_epoch;
        for (size_t index = 0; index < polling->count; index++) {
            JAI_PATH(core, JAI_AT(*polling, int32_t, index))->polled = epoch;
        }

        int ends = 0;
        JaiIntMap *sounding = &core->sounding;
        for (size_t slot = 0; slot < sounding->capacity && !ends; slot++) {
            ends = sounding->used[slot] && JAI_VOICE(core, sounding->values[slot])->has_end;
        }

        int waits = 1;
        for (size_t index = 0; index < count && waits; index++) {
            waits = jai1_stuck(core, tracks[index]) ||
                    JAI_PATH(core, track_of(core, tracks[index])->path)->polled == epoch;
        }

        if (ends || !waits || !any_stuck) {
            return JAI_OK;
        }
    }

    int waiting = 0;
    for (size_t index = 0; index < count; index++) {
        waiting = waiting || track_of(core, tracks[index])->waits_for_note;
    }

    *reason = waiting ? JAI_END_ENDLESS_NOTES : JAI_END_STALLED;
    return JAI_OK;
}

//
// Idle ticks
//

static int idle_ticks_of(JaiCore *core, int32_t slot, int moving, int64_t *idle)
{
    JaiTrack *track = track_of(core, slot);
    *idle = 0;
    if (track->waits_for_note || track->wait <= 0 || moving) {
        return 1;
    }

    for (int32_t above = slot; above != JAI_NONE; above = track_of(core, above)->parent) {
        if (track_of(core, above)->tempo_set && track_of(core, above)->parent != JAI_NONE) {
            return 1;
        }
    }

    if (jai1_wakes_by_interrupt(track)) {
        return 1;
    }

    *idle = track->wait - 1;
    if (track->timer > 0 && track->timer - 1 < *idle) {
        *idle = track->timer - 1;
    }

    return 1;
}

int64_t jai1_idle_ticks(JaiCore *core, int has_most, int64_t most, int *has_idle, int *failed)
{
    *failed = 0;
    *has_idle = 1;
    int has = has_most;
    int64_t idle = most;
    for (size_t index = 0; index < core->spinning.count; index++) {
        JAI_PATH(core, JAI_AT(core->spinning, int32_t, index))->spinning = 0;
    }

    core->spinning.count = 0;
    for (size_t index = 0; index < core->following.count; index++) {
        int32_t slot = JAI_AT(core->following, int32_t, index);
        int32_t path = track_of(core, slot)->path;
        int64_t ticks;
        idle_ticks_of(core, slot, JAI_PATH(core, path)->moving, &ticks);
        if (ticks == 0) {
            int spins;
            if (jai1_spins(core, slot, &spins) < 0) {
                *failed = 1;
                return 0;
            }

            if (spins) {
                JAI_PATH(core, path)->spinning = 1;
                int32_t *item = jai_array_push(&core->spinning);
                if (item == NULL) {
                    *failed = 1;
                    jai_out_of_memory(core);
                    return 0;
                }

                *item = path;
                continue;
            }

            return 0;
        }

        idle = has && idle < ticks ? idle : ticks;
        has = 1;
    }

    int64_t timeout;
    if (!jai1_next_timeout(core, &timeout)) {
        *has_idle = has;
        return idle;
    }

    return jai_ticks_until(core, timeout - 1, has, idle);
}

void jai1_count_down(JaiCore *core, int64_t ticks)
{
    for (size_t index = 0; index < core->following.count; index++) {
        JaiTrack *track = track_of(core, JAI_AT(core->following, int32_t, index));
        if (JAI_PATH(core, track->path)->spinning) {
            continue;
        }

        if (track->wait > 0) {
            track->wait -= ticks;
        }

        if (track->timer > 0) {
            track->timer -= ticks;
        }
    }
}

void jai1_sync_first_track(JaiCore *core)
{
    if (core->root == JAI_NONE) {
        return;
    }

    JaiTrack *root = track_of(core, core->root);
    root->tempo = core->tempo;
    root->timebase = core->timebase;
    double factor = core->clock_free ? TICK : jai_tempo_factor_1(core->tempo, core->timebase);
    root->tempo_factor = factor;
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        int32_t slot = JAI_AT(core->open_tracks, int32_t, place);
        if (slot != core->root) {
            track_of(core, slot)->timebase = core->timebase;
            track_of(core, slot)->tempo_factor = factor;
        }
    }
}
