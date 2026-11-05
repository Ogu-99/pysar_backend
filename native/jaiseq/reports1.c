#include <math.h>
#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define OWN_VALUES      1
#define PARENT_WEIGHT   12
#define PAN_SCALE       32767.0
#define JAI_ONE         65536.0
#define BENDS_PER_PITCH 4.0

static JaiTrack *track_of(JaiCore *core, int32_t slot)
{
    return JAI_TRACK(core, slot);
}

static double mix_pan(double value, double other, double weight, int64_t kind)
{
    if (kind == 0) {
        return value;
    }

    if (kind == 1) {
        return other;
    }

    return jai_f32(value * jai_f32(1.0 - weight) + jai_f32(other * weight));
}

static JaiCombined combined_of(JaiTrack *track, const JaiCombined *parent)
{
    const JaiTimed *timed = track->timed;
    double volume = timed[0].value;
    double pitch = timed[1].value * (double)track->bend_sense / 3;
    double own[3] = {timed[3].value, timed[2].value, timed[4].value};
    if (parent == NULL || (track->flags & OWN_VALUES)) {
        JaiCombined combined = {volume, pitch, own[0], own[1], own[2]};
        return combined;
    }

    double weight = jai_f32((double)track->registers[PARENT_WEIGHT] / PAN_SCALE);
    double others[3] = {parent->pan, parent->fx_mix, parent->dolby};
    double mixed[3];
    for (int index = 0; index < 3; index++) {
        mixed[index] = mix_pan(own[index], others[index], weight, track->parent_pan_types[index]);
    }

    JaiCombined combined = {parent->volume * volume, parent->pitch + pitch, mixed[0], mixed[1], mixed[2]};
    return combined;
}

static double bend_of(JaiCore *core, int32_t slot)
{
    double semitones = 0.0;
    while (slot != JAI_NONE) {
        JaiTrack *above = track_of(core, slot);
        semitones += jai_f32(jai_f32(BENDS_PER_PITCH * above->timed[1].value) * (double)above->bend_sense);
        int combines = above->parent != JAI_NONE && !(above->flags & OWN_VALUES);
        slot = combines ? above->parent : JAI_NONE;
    }

    return semitones;
}

static int fixed(JaiCore *core, double value, double *rounded)
{
    return jai_round(core, value * JAI_ONE, rounded);
}

static int reported_of(JaiCore *core, int32_t slot, const JaiCombined *combined, double *values)
{
    JaiTrack *track = track_of(core, slot);
    const double fractions[6] = {combined->volume, combined->pitch, combined->pan,
                                 combined->fx_mix, combined->dolby, track->timed[5].value};
    for (int index = 0; index < 6; index++) {
        if (fixed(core, fractions[index], &values[index]) < 0) {
            return JAI_FAILED;
        }
    }

    values[6] = (double)track->iir_cutoff;
    for (int line = 0; line < JAI_MIX_LINES; line++) {
        values[7 + line] = (double)track->mix[line];
    }

    if (fixed(core, bend_of(core, slot), &values[13]) < 0) {
        return JAI_FAILED;
    }

    for (int index = 0; index < 3; index++) {
        values[14 + index] = (double)track->registers[8 + index];
    }

    values[17] = (double)track->routes[0];
    values[18] = (double)track->routes[1];
    return JAI_OK;
}

static int changed_since(JaiCore *core, int32_t slot)
{
    while (slot != JAI_NONE) {
        JaiTrack *track = track_of(core, slot);
        if (JAI_PATH(core, track->path)->dirty) {
            return 1;
        }

        slot = track->parent;
    }

    return 0;
}

static int report_track(JaiCore *core, int32_t slot, const JaiCombined *parent)
{
    JaiTrack *track = track_of(core, slot);
    int32_t path = track->path;
    JaiPath *entry = JAI_PATH(core, path);
    JaiCombined combined;
    if (entry->has_combined && !changed_since(core, slot)) {
        combined = entry->combined;
    } else {
        combined = combined_of(track, parent);
        entry->has_combined = 1;
        entry->combined = combined;
        double values[19];
        if (reported_of(core, slot, &combined, values) < 0) {
            return JAI_FAILED;
        }

        entry = JAI_PATH(core, path);
        int differs = !entry->has_reported;
        for (int place = 0; place < 19 && !differs; place++) {
            differs = values[place] != entry->reported[place];
        }

        if (differs) {
            double before[19];
            for (int place = 0; place < 19; place++) {
                before[place] = entry->has_reported ? entry->reported[place] : NAN;
            }

            entry->has_reported = 1;
            memcpy(entry->reported, values, sizeof(values));
            static const int parameters[19] = {JAI_P_VOLUME,    JAI_P_PITCH,       JAI_P_PAN,        JAI_P_FX_MIX,
                                               JAI_P_DOLBY,     JAI_P_DIST_FILTER, JAI_P_IIR_CUTOFF, JAI_P_MIX,
                                               JAI_P_MIX,       JAI_P_MIX,         JAI_P_MIX,        JAI_P_MIX,
                                               JAI_P_MIX,       JAI_P_BEND,        JAI_P_PAN_POWER,  JAI_P_PAN_POWER,
                                               JAI_P_PAN_POWER, JAI_P_OSC_ROUTE,   JAI_P_OSC_ROUTE};
            static const int lfos[19] = {0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 0, 0, 1, 2, 0, 1};
            for (int place = 0; place < 19; place++) {
                if (values[place] == before[place]) {
                    continue;
                }

                JaiEvent *event = jai_event(core, JAI_EVENT_TRACK_CHANGE, path);
                if (event == NULL) {
                    return JAI_FAILED;
                }

                event->u.change.parameter = parameters[place];
                event->u.change.value = values[place];
                event->u.change.lfo = lfos[place];
            }
        }

        if (jai1_report_oscillators(core, slot) < 0) {
            return JAI_FAILED;
        }
    }

    for (int index = 0; index < JAI_CHILDREN; index++) {
        int32_t child = track_of(core, slot)->children[index];
        if (child != JAI_NONE && report_track(core, child, &combined) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}

static int path_order(JaiCore *core, int32_t one, int32_t other)
{
    JaiPath *first = JAI_PATH(core, one), *second = JAI_PATH(core, other);
    int32_t depth = first->depth < second->depth ? first->depth : second->depth;
    int order = depth ? memcmp(jai_path_of(core, one), jai_path_of(core, other), (size_t)depth) : 0;
    if (order) {
        return order < 0 ? -1 : 1;
    }

    return first->depth < second->depth ? -1 : first->depth > second->depth;
}

static int below_stale(JaiCore *core, int32_t slot)
{
    int32_t above = track_of(core, slot)->parent;
    while (above != JAI_NONE) {
        if (JAI_PATH(core, track_of(core, above)->path)->dirty) {
            return 1;
        }

        above = track_of(core, above)->parent;
    }

    return 0;
}

int jai1_report_values(JaiCore *core)
{
    int32_t root = core->root;
    if (!core->changed || root == JAI_NONE || !track_of(core, root)->is_open) {
        return JAI_OK;
    }

    core->changed = 0;
    JaiArray stale = core->dirty;
    jai_array_init(&core->dirty, sizeof(int32_t));
    JaiArray found;
    jai_array_init(&found, sizeof(int32_t));
    int status = JAI_OK;
    for (size_t index = 0; index < stale.count && status == JAI_OK; index++) {
        int32_t slot = jai_open_track(core, JAI_AT(stale, int32_t, index));
        int32_t *item = slot == JAI_NONE ? NULL : jai_array_push(&found);
        if (slot != JAI_NONE && item == NULL) {
            status = jai_out_of_memory(core);
        } else if (item != NULL) {
            *item = slot;
        }
    }

    int32_t *order = (int32_t *)found.data;
    for (size_t index = 1; index < found.count; index++) {
        int32_t slot = order[index];
        size_t place = index;
        while (place > 0 && path_order(core, track_of(core, order[place - 1])->path, track_of(core, slot)->path) > 0) {
            order[place] = order[place - 1];
            place--;
        }

        order[place] = slot;
    }

    size_t tops = 0;
    for (size_t index = 0; index < found.count; index++) {
        if (!below_stale(core, order[index])) {
            order[tops++] = order[index];
        }
    }

    int unknown = 0;
    for (size_t index = 0; index < tops; index++) {
        int32_t parent = track_of(core, order[index])->parent;
        unknown = unknown || (parent != JAI_NONE && !JAI_PATH(core, track_of(core, parent)->path)->has_combined);
    }

    if (unknown) {
        tops = 1;
        if (found.count == 0 && jai_array_push(&found) == NULL) {
            status = jai_out_of_memory(core);
        }

        order = (int32_t *)found.data;
        if (status == JAI_OK) {
            order[0] = root;
        }
    }

    for (size_t index = 0; index < tops && status == JAI_OK; index++) {
        int32_t parent = track_of(core, order[index])->parent;
        const JaiCombined *above = parent == JAI_NONE ? NULL : &JAI_PATH(core, track_of(core, parent)->path)->combined;
        JaiCombined known;
        if (above != NULL) {
            known = *above;
            above = &known;
        }

        status = report_track(core, order[index], above);
    }

    for (size_t index = 0; index < stale.count; index++) {
        JAI_PATH(core, JAI_AT(stale, int32_t, index))->dirty = 0;
    }

    for (size_t index = 0; index < core->dirty.count; index++) {
        JAI_PATH(core, JAI_AT(core->dirty, int32_t, index))->dirty = 1;
    }

    jai_array_free(&stale);
    jai_array_free(&found);
    return status;
}

int jai1_note_round(JaiCore *core, int32_t slot, int quiet)
{
    JaiTrack *track = track_of(core, slot);
    int32_t path = track->path;
    if (!quiet || track->waits_for_note || track->wait > 1) {
        JAI_PATH(core, path)->has_round = 0;
        return JAI_OK;
    }

    JaiBytes *state = &core->state_bytes;
    if (jai1_round_state(core, slot, state) < 0) {
        return jai_out_of_memory(core);
    }

    JaiPath *entry = JAI_PATH(core, path);
    int same = entry->has_round && entry->round_state.size == state->size &&
               memcmp(entry->round_state.data, state->data, state->size) == 0;
    int spins = same && (entry->round_spins || entry->round_tick == core->tick - 1);
    if (!entry->round_listed) {
        int32_t *item = jai_array_push(&core->round_paths);
        if (item == NULL) {
            return jai_out_of_memory(core);
        }

        *item = path;
        entry = JAI_PATH(core, path);
        entry->round_listed = 1;
    }

    entry->has_round = 1;
    entry->round_tick = core->tick;
    entry->round_spins = (uint8_t)spins;
    entry->round_state.size = 0;
    if (jai_bytes_append(&entry->round_state, state->data, state->size) < 0) {
        return jai_out_of_memory(core);
    }

    return JAI_OK;
}

int jai1_spins(JaiCore *core, int32_t slot, int *spins)
{
    *spins = 0;
    JaiPath *entry = JAI_PATH(core, track_of(core, slot)->path);
    if (!entry->has_round || !entry->round_spins || entry->round_tick != core->tick - 1) {
        return JAI_OK;
    }

    JaiBytes *state = &core->state_bytes;
    if (jai1_round_state(core, slot, state) < 0) {
        return jai_out_of_memory(core);
    }

    entry = JAI_PATH(core, track_of(core, slot)->path);
    *spins = entry->round_state.size == state->size && memcmp(entry->round_state.data, state->data, state->size) == 0;
    return JAI_OK;
}
