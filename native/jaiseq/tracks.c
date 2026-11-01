#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "jaiseq/internal.h"

int jai_out_of_memory(JaiCore *core)
{
    core->failure = JAI_FAILURE_MEMORY;
    return JAI_FAILED;
}

//
// Paths
//

static uint64_t number_of(const uint8_t *path, int32_t depth)
{
    if (depth == 2) {
        return (uint64_t)path[0] << 4 | path[1];
    }

    if (depth == 0) {
        return JAI_FIRST_TRACK;
    }

    if (depth == 1) {
        return JAI_DEPTH_1_TRACKS | path[0];
    }

    uint64_t number = 1;
    for (int32_t index = 0; index < depth && index < JAI_NUMBER_DEPTH; index++) {
        number = number << 4 | path[index];
    }

    return number;
}

int32_t jai_path_id(JaiCore *core, const uint8_t *path, int32_t depth)
{
    int64_t found = jai_key_map_get(&core->path_ids, path, (size_t)depth);
    if (found >= 0) {
        return (int32_t)found;
    }

    int32_t id = (int32_t)core->paths.count;
    uint64_t offset = core->path_bytes.size;
    if (jai_bytes_append(&core->path_bytes, path, (size_t)depth) < 0) {
        return -1;
    }

    JaiPath *entry = jai_array_push(&core->paths);
    if (entry == NULL) {
        return -1;
    }

    entry->depth = depth;
    entry->offset = offset;
    entry->number = number_of(path, depth);
    entry->open_slot = JAI_NONE;
    entry->jumped = -1;
    entry->last_note = JAI_NONE;
    entry->heard = -1;
    for (size_t index = 0; index < core->muted_paths.count; index++) {
        uint64_t *muted = &JAI_AT(core->muted_paths, uint64_t, index * 2);
        if ((int32_t)muted[1] == depth &&
            (depth == 0 || memcmp(core->muted_bytes.data + muted[0], path, (size_t)depth) == 0)) {
            entry->muted = 1;
        }
    }

    int added;
    if (jai_key_map_put(&core->path_ids, path, (size_t)depth, id, &added) < 0) {
        return -1;
    }

    return id;
}

const uint8_t *jai_path_of(JaiCore *core, int32_t id)
{
    return core->path_bytes.data + JAI_PATH(core, id)->offset;
}

static int32_t number_class(int32_t depth)
{
    if (depth == 2) {
        return 0;
    }

    return depth < 2 ? depth + 1 : depth;
}

int jai_path_compare(JaiCore *core, int32_t one, int32_t other)
{
    if (one == other) {
        return 0;
    }

    JaiPath *first = JAI_PATH(core, one);
    JaiPath *second = JAI_PATH(core, other);
    int32_t first_class = number_class(first->depth);
    int32_t second_class = number_class(second->depth);
    if (first_class != second_class) {
        return first_class < second_class ? -1 : 1;
    }

    if (first->depth == 0) {
        return 0;
    }

    int order = memcmp(jai_path_of(core, one), jai_path_of(core, other), (size_t)first->depth);
    return order < 0 ? -1 : order > 0;
}

int jai_path_extends(JaiCore *core, int32_t path, int32_t prefix)
{
    JaiPath *entry = JAI_PATH(core, path);
    JaiPath *start = JAI_PATH(core, prefix);
    if (start->depth > entry->depth) {
        return 0;
    }

    return start->depth == 0 ||
           memcmp(jai_path_of(core, path), jai_path_of(core, prefix), (size_t)start->depth) == 0;
}

//
// The pool
//

int32_t jai_track_new(JaiCore *core, int32_t parent, uint8_t index, int64_t position)
{
    int32_t depth = 0;
    core->scratch.size = 0;
    if (parent != JAI_NONE) {
        JaiTrack *above = JAI_TRACK(core, parent);
        depth = above->depth + 1;
        if (jai_bytes_append(&core->scratch, jai_path_of(core, above->path), (size_t)above->depth) < 0 ||
            jai_bytes_append(&core->scratch, &index, 1) < 0) {
            return -1;
        }
    }

    int32_t path = jai_path_id(core, core->scratch.data, depth);
    if (path < 0) {
        return -1;
    }

    int32_t slot;
    if (core->free_tracks.count) {
        slot = JAI_AT(core->free_tracks, int32_t, --core->free_tracks.count);
    } else {
        if (jai_array_push(&core->tracks) == NULL) {
            return -1;
        }

        slot = (int32_t)(core->tracks.count - 1);
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    memset(track, 0, sizeof(*track));
    track->parent = parent;
    track->index = index;
    track->depth = depth;
    track->path = path;
    track->position = position;
    track->is_open = 1;
    for (int child = 0; child < JAI_CHILDREN; child++) {
        track->children[child] = JAI_NONE;
    }

    if (parent != JAI_NONE) {
        jai_track_ref(core, parent);
    }

    return slot;
}

void jai_track_ref(JaiCore *core, int32_t slot)
{
    JAI_TRACK(core, slot)->refs++;
}

void jai_track_unref(JaiCore *core, int32_t slot)
{
    while (slot != JAI_NONE) {
        JaiTrack *track = JAI_TRACK(core, slot);
        if (--track->refs > 0) {
            return;
        }

        int32_t parent = track->parent;
        for (int child = 0; child < JAI_CHILDREN; child++) {
            if (track->children[child] != JAI_NONE) {
                int32_t held = track->children[child];
                track->children[child] = JAI_NONE;
                jai_track_unref(core, held);
            }
        }

        jai_bytes_free(&track->numbered_flow_state);
        jai_bytes_free(&track->numbered_content_state);
        jai_bytes_free(&track->content_image);
        int32_t *free_slot = jai_array_push(&core->free_tracks);
        if (free_slot != NULL) {
            *free_slot = slot;
        }

        slot = parent;
    }
}

void jai_set_child(JaiCore *core, int32_t slot, int index, int32_t child)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    int32_t old = track->children[index];
    if (child != JAI_NONE) {
        jai_track_ref(core, child);
    }

    track->children[index] = child;
    if (old != JAI_NONE) {
        jai_track_unref(core, old);
    }
}

int32_t jai_open_track(JaiCore *core, int32_t path)
{
    return JAI_PATH(core, path)->open_slot;
}

int jai_set_open(JaiCore *core, int32_t slot)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    JaiPath *path = JAI_PATH(core, track->path);
    int32_t old = path->open_slot;
    jai_track_ref(core, slot);
    path->open_slot = slot;
    if (old != JAI_NONE) {
        int32_t *order = &JAI_AT(core->open_tracks, int32_t, 0);
        for (size_t place = 0; place < core->open_tracks.count; place++) {
            if (order[place] == old) {
                order[place] = slot;
            }
        }

        jai_track_unref(core, old);
        return JAI_OK;
    }

    if (jai_array_push(&core->open_tracks) == NULL) {
        return jai_out_of_memory(core);
    }

    int32_t *order = &JAI_AT(core->open_tracks, int32_t, 0);
    size_t place = core->open_tracks.count - 1;
    while (place > 0 && jai_path_compare(core, JAI_TRACK(core, order[place - 1])->path, track->path) > 0) {
        order[place] = order[place - 1];
        place--;
    }

    order[place] = slot;
    core->open_count++;
    return JAI_OK;
}

void jai_unset_open(JaiCore *core, int32_t slot)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    JaiPath *path = JAI_PATH(core, track->path);
    if (path->open_slot != slot) {
        return;
    }

    int32_t *order = &JAI_AT(core->open_tracks, int32_t, 0);
    size_t count = core->open_tracks.count;
    for (size_t place = 0; place < count; place++) {
        if (order[place] == slot) {
            memmove(order + place, order + place + 1, (count - place - 1) * sizeof(int32_t));
            break;
        }
    }

    core->open_tracks.count--;
    core->open_count--;
    path->open_slot = JAI_NONE;
    jai_track_unref(core, slot);
}

int jai_is_muted(JaiCore *core, int32_t slot)
{
    while (slot != JAI_NONE) {
        JaiTrack *track = JAI_TRACK(core, slot);
        if (track->muted) {
            return 1;
        }

        slot = track->parent;
    }

    return 0;
}

int64_t jai_transpose_total(JaiCore *core, int32_t slot)
{
    int64_t total = 0;
    while (slot != JAI_NONE) {
        JaiTrack *track = JAI_TRACK(core, slot);
        total += track->transpose;
        slot = track->parent;
    }

    return total;
}

int jai_has_children(JaiTrack *track)
{
    for (int index = 0; index < JAI_CHILDREN; index++) {
        if (track->children[index] != JAI_NONE) {
            return 1;
        }
    }

    return 0;
}

int64_t jai_running_mask(JaiCore *core, int32_t slot)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    int64_t mask = 0;
    for (int index = 0; index < JAI_CHILDREN; index++) {
        int32_t child = track->children[index];
        if (child != JAI_NONE && JAI_TRACK(core, child)->is_open) {
            mask |= (int64_t)1 << index;
        }
    }

    return mask;
}

//
// Events, warnings and jumps
//

JaiEvent *jai_event(JaiCore *core, uint8_t kind, int32_t track)
{
    JaiEvent *event = jai_array_push(&core->events);
    if (event == NULL) {
        jai_out_of_memory(core);
        return NULL;
    }

    event->kind = kind;
    event->serial = ++core->event_serial;
    event->tick = core->tick;
    event->time = core->time;
    event->track = track;
    return event;
}

int jai_warn(JaiCore *core, int32_t slot, const char *format, ...)
{
    JaiWarning *warning = jai_array_push(&core->warnings);
    if (warning == NULL) {
        return jai_out_of_memory(core);
    }

    warning->tick = core->tick;
    warning->track = slot == JAI_NONE ? JAI_NONE : JAI_TRACK(core, slot)->path;
    va_list arguments;
    va_start(arguments, format);
    vsnprintf(warning->message, sizeof(warning->message), format, arguments);
    va_end(arguments);
    return JAI_OK;
}

int jai_jumped(JaiCore *core, int32_t slot)
{
    int32_t id = JAI_TRACK(core, slot)->path;
    JaiPath *path = JAI_PATH(core, id);
    if (path->jumped == core->jump_epoch) {
        return JAI_OK;
    }

    path->jumped = core->jump_epoch;
    int32_t *item = jai_array_push(&core->jumped);
    if (item == NULL) {
        return jai_out_of_memory(core);
    }

    *item = id;
    return JAI_OK;
}

int jai_was_jumped(JaiCore *core, int32_t path)
{
    return JAI_PATH(core, path)->jumped == core->jump_epoch;
}

//
// Tracing
//

int jai_trace_begin(JaiCore *core, int32_t slot, size_t *index)
{
    JaiTraced *traced = jai_array_push(&core->traced);
    if (traced == NULL) {
        return jai_out_of_memory(core);
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    traced->track = track->path;
    traced->position = track->position;
    traced->after = track->position;
    traced->first = traced->last = core->events.count;
    *index = core->traced.count - 1;
    return JAI_OK;
}

void jai_trace_end(JaiCore *core, int32_t slot, size_t index)
{
    JaiTraced *traced = &JAI_AT(core->traced, JaiTraced, index);
    traced->after = JAI_TRACK(core, slot)->position;
    traced->last = core->events.count;
}
