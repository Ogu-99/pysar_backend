#include <string.h>
#include "jaiseq/internal.h"
#include "jaiseq/jaudio2.h"

#define TRACK_POOL     200
#define SWEEP          0x80
#define TIE            0x40
#define FULL_GATE_RATE 100
#define PERCENT        100.0
#define JAI_ONE        65536.0

static const double TIMED_DEFAULTS[JAI_MOVERS] = {1.0, 0.0, 0.0, 0.5, 0.0, 0.0};
static const int64_t DEFAULT_MIX[JAI_MIX_LINES] = {0x0150, 0x0210, 0x0352, 0x0412, 0x0000, 0x0000};

void jai2_init_track(JaiTrack *track)
{
    for (int index = 0; index < JAI_MOVERS; index++) {
        track->movers[index].value = track->movers[index].target = TIMED_DEFAULTS[index];
    }

    track->latest_key = 60;
    track->bend_sense = 12;
    track->gate_rate = 100;
    track->program = 0xF0;
    track->note_on_priority = 0x40;
    track->pan_power = 1.0;
    track->vibrato_rate = 1.0;
    track->tremolo_rate = 1.0;
    track->envelope_scales[0] = track->envelope_scales[1] = 1.0;
    for (int line = 0; line < JAI_MIX_LINES; line++) {
        track->mix[line] = DEFAULT_MIX[line];
    }

    track->fir[0] = track->iir[0] = 0x7FFF;
    track->iir_cutoff = -1;
    track->timebase = 48;
    track->ticks_per_subframe = jai_ticks_per_subframe(120, 48);
}

static JaiTrack *track_of(JaiCore *core, int32_t slot)
{
    return JAI_TRACK(core, slot);
}

//
// Tracks
//

static int32_t new_track(JaiCore *core, int32_t parent, uint8_t index, int64_t position)
{
    int32_t slot = jai_track_new(core, parent, index, position);
    if (slot < 0) {
        jai_out_of_memory(core);
        return -1;
    }

    JaiTrack *track = track_of(core, slot);
    jai2_init_track(track);
    if (parent != JAI_NONE) {
        JaiTrack *above = track_of(core, parent);
        track->bank = above->bank;
        track->program = above->program;
        track->note_on_priority = above->note_on_priority;
        track->release_priority = above->release_priority;
        track->skip_samples = above->skip_samples;
        for (int tap = 0; tap < JAI_FILTER_TAPS; tap++) {
            track->fir[tap] = above->fir[tap];
            track->iir[tap] = above->iir[tap];
        }

        track->iir_cutoff = above->iir_cutoff;
        track->filter_mode = above->filter_mode;
        for (int line = 0; line < JAI_MIX_LINES; line++) {
            track->mix[line] = above->mix[line];
        }
    }

    JaiPath *path = JAI_PATH(core, track->path);
    track->muted = (uint8_t)(path->muted && !path->opened);
    path->opened = 1;
    if (jai_set_open(core, slot) < 0) {
        return -1;
    }

    core->changed = 1;
    core->tempo_synced = 0;
    JaiEvent *event = jai_event(core, JAI_EVENT_TRACK_START, track_of(core, slot)->path);
    if (event == NULL) {
        return -1;
    }

    event->u.position = position;
    return slot;
}

int jai2_close(JaiCore *core, int32_t slot)
{
    jai_track_ref(core, slot);
    int32_t children[JAI_CHILDREN];
    int count = 0;
    JaiTrack *track = track_of(core, slot);
    for (int index = 0; index < JAI_CHILDREN; index++) {
        if (track->children[index] != JAI_NONE) {
            children[count++] = track->children[index];
            jai_track_ref(core, track->children[index]);
        }
    }

    int status = JAI_OK;
    for (int index = 0; index < count && status == JAI_OK; index++) {
        status = jai2_close(core, children[index]);
    }

    for (int index = 0; index < count; index++) {
        jai_track_unref(core, children[index]);
    }

    if (status == JAI_OK) {
        for (int index = 0; index < JAI_CHILDREN; index++) {
            jai_set_child(core, slot, index, JAI_NONE);
        }

        for (int index = 0; index < JAI_SLOTS && status == JAI_OK; index++) {
            status = jai2_release_slot(core, slot, index);
        }
    }

    if (status == JAI_OK) {
        track_of(core, slot)->is_open = 0;
        jai_unset_open(core, slot);
        status = jai_event(core, JAI_EVENT_TRACK_END, track_of(core, slot)->path) ? JAI_OK : JAI_FAILED;
    }

    jai_track_unref(core, slot);
    return status;
}

int jai2_open_child(JaiCore *core, int32_t slot, int64_t index, int64_t position)
{
    int32_t old = track_of(core, slot)->children[index];
    if (old != JAI_NONE) {
        if (jai2_close(core, old) < 0) {
            return JAI_FAILED;
        }
    } else if (core->open_count >= TRACK_POOL) {
        if (jai_warn(core, slot, "Not enough JASTrack") < 0) {
            return JAI_FAILED;
        }

        return jai_warn(core, slot, "Cannot open child track");
    }

    int32_t child = new_track(core, slot, (uint8_t)index, position);
    if (child < 0) {
        return JAI_FAILED;
    }

    jai_set_child(core, slot, (int)index, child);
    return JAI_OK;
}

int jai2_close_child(JaiCore *core, int32_t slot, int64_t index)
{
    int32_t child = track_of(core, slot)->children[index];
    if (child == JAI_NONE) {
        return JAI_OK;
    }

    if (jai2_close(core, child) < 0) {
        return JAI_FAILED;
    }

    jai_set_child(core, slot, (int)index, JAI_NONE);
    return JAI_OK;
}

void jai2_sync_first_track(JaiCore *core)
{
    if (core->root == JAI_NONE) {
        return;
    }

    JaiTrack *root = track_of(core, core->root);
    root->timebase = core->timebase;
    root->ticks_per_subframe = jai_ticks_per_subframe(core->tempo, core->timebase);
    core->tempo_synced = 0;
}

static void sync_tempo(JaiCore *core)
{
    if (core->root == JAI_NONE || core->tempo_synced) {
        return;
    }

    core->tempo_synced = 1;
    JaiTrack *root = track_of(core, core->root);
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        JaiTrack *track = track_of(core, JAI_AT(core->open_tracks, int32_t, place));
        track->timebase = root->timebase;
        track->ticks_per_subframe = root->ticks_per_subframe;
    }
}

int jai2_begin(JaiCore *core)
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
    jai2_sync_first_track(core);
    JaiTrack *track = track_of(core, root);
    for (int64_t index = 0; index < core->port_count; index++) {
        int64_t port = core->port_numbers[index];
        track->imports |= (int64_t)1 << port;
        track->ports[port] = core->port_values[index] & U16;
        if ((port == 0 || port == 1) && (track->interrupt_mask >> (port + 2) & 1)) {
            track->interrupts |= (int64_t)1 << (port + 2);
        }
    }

    return JAI_OK;
}

//
// The values the tracks report
//

static int fixed(JaiCore *core, double value, double *rounded)
{
    return jai_round(core, value * JAI_ONE, rounded);
}

static int report_track(JaiCore *core, int32_t slot, const JaiCombined *parent, double pan_scale)
{
    JaiTrack *track = track_of(core, slot);
    const JaiMover *movers = track->movers;
    double volume = movers[0].value;
    double pitch = movers[1].value * (double)track->bend_sense / 3;
    double pan = (movers[3].value - 0.5) * track->pan_power * pan_scale;
    double fx_mix = movers[2].value;
    double dolby = movers[4].value;
    JaiCombined combined;
    if (parent == NULL) {
        combined = (JaiCombined){volume * volume, pitch, 0.5 + pan, fx_mix, dolby};
    } else {
        combined = (JaiCombined){parent->volume * volume * volume, parent->pitch + pitch, parent->pan + pan,
                                 parent->fx_mix + fx_mix, parent->dolby + dolby};
    }

    double values[19];
    const double fractions[12] = {combined.volume,      combined.pitch,      combined.pan,
                                  combined.fx_mix,      combined.dolby,      movers[5].value,
                                  track->vibrato_depth, track->vibrato_rate, 0,
                                  track->tremolo_depth, track->tremolo_rate, 0};
    for (int index = 0; index < 12; index++) {
        if (index == 8 || index == 11) {
            values[index] = (double)(index == 8 ? track->vibrato_delay : track->tremolo_delay);
        } else if (fixed(core, fractions[index], &values[index]) < 0) {
            return JAI_FAILED;
        }
    }

    values[12] = (double)track->iir_cutoff;
    for (int line = 0; line < JAI_MIX_LINES; line++) {
        values[13 + line] = (double)track->mix[line];
    }

    int differs = !track->has_reported;
    for (int index = 0; index < 19 && !differs; index++) {
        differs = values[index] != track->reported[index];
    }

    if (differs) {
        int had = track->has_reported;
        for (int index = 0; index < 19; index++) {
            if (had && values[index] == track->reported[index]) {
                continue;
            }

            JaiEvent *event = jai_event(core, JAI_EVENT_TRACK_CHANGE, track->path);
            if (event == NULL) {
                return JAI_FAILED;
            }

            track = track_of(core, slot);
            event->u.change.parameter = index < 13 ? index : JAI_P_MIX;
            event->u.change.value = values[index];
            event->u.change.lfo = index < 13 ? 0 : index - 13;
        }

        track->has_reported = 1;
        for (int index = 0; index < 19; index++) {
            track->reported[index] = values[index];
        }
    }

    double scale = pan_scale * track->pan_power;
    for (int index = 0; index < JAI_CHILDREN; index++) {
        int32_t child = track_of(core, slot)->children[index];
        if (child != JAI_NONE && report_track(core, child, &combined, scale) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}

static int report_values(JaiCore *core)
{
    if (!core->changed || core->root == JAI_NONE || !track_of(core, core->root)->is_open) {
        return JAI_OK;
    }

    core->changed = 0;
    return report_track(core, core->root, NULL, 1.0);
}

//
// Ticks
//

static int tick(JaiCore *core, int32_t slot, int *finished)
{
    *finished = 0;
    JaiTrack *track = track_of(core, slot);
    int64_t wait = track->wait;
    int done = 0;
    if ((wait > 1 || wait < 0) && !track->interrupt_mask && !track->timer && !track->waits_for_note &&
        !track->has_interrupted_at) {
        if (wait > 0) {
            track->wait = wait - 1;
        }
    } else {
        int status = jai2_run_tick(core, slot, &done);
        if (status != JAI_OK) {
            return status;
        }
    }

    track = track_of(core, slot);
    if (track->movers_moving) {
        int moving = 0;
        for (int index = 0; index < JAI_MOVERS; index++) {
            JaiMover *mover = &track->movers[index];
            if (mover->ticks > 0) {
                // Mover.step()
                double change = jai_f32(jai_f32(mover->target - mover->value) / (double)mover->ticks);
                mover->value = jai_f32(mover->value + change);
                mover->ticks--;
                core->changed = 1;
                moving = moving || mover->ticks > 0;
            }
        }

        track->movers_moving = (uint8_t)moving;
    }

    if (done) {
        *finished = 1;
        return JAI_OK;
    }

    if (!jai_has_children(track)) {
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
            status = jai2_close(core, child);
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

int jai2_run_tracks(JaiCore *core)
{
    core->jump_epoch++;
    core->jumped.count = 0;
    if (jai2_end_gates(core) < 0) {
        return JAI_FAILED;
    }

    int32_t root = core->root;
    if (root != JAI_NONE && track_of(core, root)->is_open) {
        int done;
        int status = tick(core, root, &done);
        if (status != JAI_OK) {
            return status;
        }

        if (done && jai2_close(core, root) < 0) {
            return JAI_FAILED;
        }
    }

    sync_tempo(core);
    return report_values(core);
}

int jai2_stuck(JaiCore *core, int32_t slot)
{
    JaiTrack *track = track_of(core, slot);
    if (!track->waits_for_note) {
        return track->wait < 0 && !jai2_wakes_by_interrupt(track);
    }

    JaiVoice *voice = track->slots[0] ? jai_voice(core, track->slots[0]) : NULL;
    return voice != NULL && !voice->has_end && !track->has_gate_release;
}

int jai2_stall(JaiCore *core, int *reason)
{
    *reason = 0;
    if (core->going != JAI_NONE) {
        int32_t slot = jai_open_track(core, core->going);
        if (slot != JAI_NONE && !jai2_stuck(core, slot)) {
            return JAI_OK;
        }
    }

    int waiting = 0;
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        int32_t slot = JAI_AT(core->open_tracks, int32_t, place);
        if (!jai2_stuck(core, slot)) {
            core->going = track_of(core, slot)->path;
            return JAI_OK;
        }

        waiting = waiting || track_of(core, slot)->waits_for_note;
    }

    *reason = waiting ? JAI_END_ENDLESS_NOTES : JAI_END_STALLED;
    return JAI_OK;
}

static int idle_ticks_of(JaiTrack *track, int64_t *idle)
{
    if (track->waits_for_note || track->wait == 0 || track->has_interrupted_at) {
        *idle = 0;
        return 1;
    }

    if (jai2_wakes_by_interrupt(track) || track->movers_moving) {
        *idle = 0;
        return 1;
    }

    int has = track->wait > 0;
    *idle = has ? track->wait - 1 : 0;
    if (track->timer > 0) {
        int64_t timer = track->timer - 1;
        *idle = has && *idle < timer ? *idle : timer;
        has = 1;
    }

    return has;
}

int64_t jai2_idle_ticks(JaiCore *core, int has_most, int64_t most, int *has_idle, int *failed)
{
    *failed = 0;
    *has_idle = 1;
    int64_t ticks;
    if (core->busy != JAI_NONE) {
        int32_t slot = jai_open_track(core, core->busy);
        if (slot != JAI_NONE && idle_ticks_of(track_of(core, slot), &ticks) && ticks == 0) {
            return 0;
        }
    }

    int has = has_most;
    int64_t idle = most;
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        int32_t slot = JAI_AT(core->open_tracks, int32_t, place);
        if (!idle_ticks_of(track_of(core, slot), &ticks)) {
            continue;
        }

        if (ticks == 0) {
            core->busy = track_of(core, slot)->path;
            return 0;
        }

        idle = has && idle < ticks ? idle : ticks;
        has = 1;
    }

    int64_t gate;
    if (!jai2_next_gate(core, &gate)) {
        *has_idle = has;
        return idle;
    }

    return jai_ticks_until(core, gate, has, idle);
}

void jai2_count_down(JaiCore *core, int64_t ticks)
{
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        JaiTrack *track = track_of(core, JAI_AT(core->open_tracks, int32_t, place));
        if (track->wait > 0) {
            track->wait -= ticks;
        }

        if (track->timer > 0) {
            track->timer -= ticks;
        }
    }
}
