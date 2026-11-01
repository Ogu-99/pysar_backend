#include <stdlib.h>
#include <string.h>
#include "jaiseq/internal.h"

void jai_core_init(JaiCore *core, int generation)
{
    memset(core, 0, sizeof(*core));
    core->generation = generation;
    jai_array_init(&core->prepared, sizeof(JaiCommand));
    jai_array_init(&core->muted_paths, 2 * sizeof(uint64_t));
    jai_array_init(&core->events, sizeof(JaiEvent));
    jai_array_init(&core->warnings, sizeof(JaiWarning));
    jai_array_init(&core->silences, 2 * sizeof(double));
    jai_array_init(&core->voices, sizeof(JaiVoice));
    jai_array_init(&core->free_voices, sizeof(int64_t));
    jai_array_init(&core->tracks, sizeof(JaiTrack));
    jai_array_init(&core->free_tracks, sizeof(int32_t));
    jai_array_init(&core->open_tracks, sizeof(int32_t));
    jai_array_init(&core->paths, sizeof(JaiPath));
    jai_array_init(&core->jumped, sizeof(int32_t));
    jai_array_init(&core->last_notes, sizeof(JaiEvent));
    jai_array_init(&core->following, sizeof(int32_t));
    jai_array_init(&core->spinning, sizeof(int32_t));
    jai_array_init(&core->dirty, sizeof(int32_t));
    jai_array_init(&core->stale, sizeof(int32_t));
    jai_array_init(&core->table_points, 2 * sizeof(uint64_t));
    jai_array_init(&core->round_paths, sizeof(int32_t));
    jai_array_init(&core->traced, sizeof(JaiTraced));
    jai_finder_init(&core->finder);
    jai_array_init(&core->loop_flow, sizeof(int64_t));
    jai_array_init(&core->loop_content, sizeof(int64_t));
    jai_array_init(&core->loop_parts, sizeof(int64_t));
    jai_array_init(&core->loop_tracks, sizeof(int32_t));
    jai_array_init(&core->going_paths, sizeof(int32_t));
    jai_array_init(&core->going_parts, sizeof(int64_t));
    core->root = JAI_NONE;
    core->busy = JAI_NONE;
    core->going = JAI_NONE;
    core->requested = JAI_NONE;
    core->tempo = 120;
    core->timebase = 48;
    core->accumulator = 1.0f;
    core->direct = 1;
}

void jai_core_free(JaiCore *core)
{
    jai_int_map_free(&core->prepared_map);
    jai_array_free(&core->prepared);
    free(core->starts);
    free(core->starts_commands);
    jai_array_free(&core->muted_paths);
    jai_bytes_free(&core->muted_bytes);
    jai_int_map_free(&core->sync_answers);
    jai_array_free(&core->events);
    jai_array_free(&core->warnings);
    jai_array_free(&core->silences);
    jai_array_free(&core->voices);
    jai_array_free(&core->free_voices);
    jai_int_map_free(&core->sounding);
    jai_heap_free(&core->endings);
    for (size_t slot = 0; slot < core->tracks.count; slot++) {
        JaiTrack *track = JAI_TRACK(core, slot);
        jai_bytes_free(&track->numbered_flow_state);
        jai_bytes_free(&track->numbered_content_state);
        jai_bytes_free(&track->content_image);
    }

    jai_array_free(&core->tracks);
    jai_array_free(&core->free_tracks);
    jai_array_free(&core->open_tracks);
    for (size_t id = 0; id < core->paths.count; id++) {
        jai_bytes_free(&JAI_PATH(core, id)->round_state);
    }

    jai_array_free(&core->paths);
    jai_key_map_free(&core->path_ids);
    jai_bytes_free(&core->path_bytes);
    jai_heap_free(&core->gates);
    jai_key_map_free(&core->flows);
    jai_key_map_free(&core->contents);
    jai_array_free(&core->jumped);
    jai_int_map_free(&core->timeouts);
    jai_heap_free(&core->timeout_heap);
    jai_array_free(&core->last_notes);
    jai_bytes_free(&core->request_path);
    jai_array_free(&core->following);
    jai_array_free(&core->spinning);
    jai_array_free(&core->dirty);
    jai_array_free(&core->stale);
    jai_key_map_free(&core->table_contents);
    jai_array_free(&core->table_points);
    jai_bytes_free(&core->table_bytes);
    jai_array_free(&core->round_paths);
    jai_array_free(&core->traced);
    jai_finder_free(&core->finder);
    jai_bytes_free(&core->scratch);
    jai_bytes_free(&core->state_bytes);
    jai_bytes_free(&core->image_bytes);
    jai_array_free(&core->loop_flow);
    jai_array_free(&core->loop_content);
    jai_array_free(&core->loop_parts);
    jai_array_free(&core->loop_tracks);
    jai_array_free(&core->going_paths);
    jai_array_free(&core->going_parts);
}

static int copy_nested(JaiCore *to, const JaiCore *from)
{
    if (jai_array_copy(&to->tracks, &from->tracks) < 0) {
        return -1;
    }

    // Drop borrowed buffers before another allocation can fail and trigger cleanup.
    for (size_t slot = 0; slot < to->tracks.count; slot++) {
        JaiTrack *track = JAI_TRACK(to, slot);
        memset(&track->numbered_flow_state, 0, sizeof(JaiBytes));
        memset(&track->numbered_content_state, 0, sizeof(JaiBytes));
        memset(&track->content_image, 0, sizeof(JaiBytes));
    }

    if (jai_array_copy(&to->paths, &from->paths) < 0) {
        return -1;
    }

    for (size_t id = 0; id < to->paths.count; id++) {
        memset(&JAI_PATH(to, id)->round_state, 0, sizeof(JaiBytes));
    }

    for (size_t slot = 0; slot < to->tracks.count; slot++) {
        JaiTrack *track = JAI_TRACK(to, slot);
        const JaiTrack *original = &JAI_AT(from->tracks, JaiTrack, slot);
        if (jai_bytes_copy(&track->numbered_flow_state, &original->numbered_flow_state) < 0 ||
            jai_bytes_copy(&track->numbered_content_state, &original->numbered_content_state) < 0 ||
            jai_bytes_copy(&track->content_image, &original->content_image) < 0) {
            return -1;
        }
    }

    for (size_t id = 0; id < to->paths.count; id++) {
        if (jai_bytes_copy(&JAI_PATH(to, id)->round_state, &JAI_AT(from->paths, JaiPath, id).round_state) <
            0) {
            return -1;
        }
    }

    return 0;
}

int jai_core_copy(JaiCore *to, const JaiCore *from)
{
    *to = *from;
    to->starts = NULL;
    to->starts_commands = NULL;
    memset(&to->prepared_map, 0, sizeof(to->prepared_map));
    to->prepared.data = NULL;
    to->prepared.count = to->prepared.capacity = 0;
    jai_array_init(&to->muted_paths, from->muted_paths.item_size);
    memset(&to->muted_bytes, 0, sizeof(to->muted_bytes));
    memset(&to->sync_answers, 0, sizeof(to->sync_answers));
    jai_array_init(&to->events, sizeof(JaiEvent));
    jai_array_init(&to->warnings, sizeof(JaiWarning));
    jai_array_init(&to->silences, 2 * sizeof(double));
    jai_array_init(&to->voices, sizeof(JaiVoice));
    jai_array_init(&to->free_voices, sizeof(int64_t));
    memset(&to->sounding, 0, sizeof(to->sounding));
    memset(&to->endings, 0, sizeof(to->endings));
    jai_array_init(&to->tracks, sizeof(JaiTrack));
    jai_array_init(&to->free_tracks, sizeof(int32_t));
    jai_array_init(&to->open_tracks, sizeof(int32_t));
    jai_array_init(&to->paths, sizeof(JaiPath));
    memset(&to->path_ids, 0, sizeof(to->path_ids));
    memset(&to->path_bytes, 0, sizeof(to->path_bytes));
    memset(&to->gates, 0, sizeof(to->gates));
    memset(&to->flows, 0, sizeof(to->flows));
    memset(&to->contents, 0, sizeof(to->contents));
    jai_array_init(&to->jumped, sizeof(int32_t));
    memset(&to->timeouts, 0, sizeof(to->timeouts));
    memset(&to->timeout_heap, 0, sizeof(to->timeout_heap));
    jai_array_init(&to->last_notes, sizeof(JaiEvent));
    memset(&to->request_path, 0, sizeof(to->request_path));
    jai_array_init(&to->following, sizeof(int32_t));
    jai_array_init(&to->spinning, sizeof(int32_t));
    jai_array_init(&to->dirty, sizeof(int32_t));
    jai_array_init(&to->stale, sizeof(int32_t));
    memset(&to->table_contents, 0, sizeof(to->table_contents));
    jai_array_init(&to->table_points, 2 * sizeof(uint64_t));
    memset(&to->table_bytes, 0, sizeof(to->table_bytes));
    jai_array_init(&to->round_paths, sizeof(int32_t));
    jai_array_init(&to->traced, sizeof(JaiTraced));
    to->tracing = 0;
    jai_finder_init(&to->finder);
    memset(&to->scratch, 0, sizeof(to->scratch));
    memset(&to->state_bytes, 0, sizeof(to->state_bytes));
    memset(&to->image_bytes, 0, sizeof(to->image_bytes));
    jai_array_init(&to->loop_flow, sizeof(int64_t));
    jai_array_init(&to->loop_content, sizeof(int64_t));
    jai_array_init(&to->loop_parts, sizeof(int64_t));
    jai_array_init(&to->loop_tracks, sizeof(int32_t));
    jai_array_init(&to->going_paths, sizeof(int32_t));
    jai_array_init(&to->going_parts, sizeof(int64_t));
    if (from->start_count) {
        size_t count = (size_t)from->start_count;
        to->starts = malloc(count * sizeof(int64_t));
        to->starts_commands = malloc(count);
        if (to->starts == NULL || to->starts_commands == NULL) {
            return -1;
        }

        memcpy(to->starts, from->starts, count * sizeof(int64_t));
        memcpy(to->starts_commands, from->starts_commands, count);
    }

    if (copy_nested(to, from) < 0) {
        return -1;
    }

    if (jai_finder_copy(&to->finder, &from->finder) < 0) {
        return -1;
    }

    int failed =
        jai_int_map_copy(&to->prepared_map, &from->prepared_map) < 0 ||
        jai_array_copy(&to->prepared, &from->prepared) < 0 ||
        jai_array_copy(&to->muted_paths, &from->muted_paths) < 0 ||
        jai_bytes_copy(&to->muted_bytes, &from->muted_bytes) < 0 ||
        jai_int_map_copy(&to->sync_answers, &from->sync_answers) < 0 ||
        jai_array_copy(&to->events, &from->events) < 0 ||
        jai_array_copy(&to->warnings, &from->warnings) < 0 ||
        jai_array_copy(&to->silences, &from->silences) < 0 ||
        jai_array_copy(&to->voices, &from->voices) < 0 ||
        jai_array_copy(&to->free_voices, &from->free_voices) < 0 ||
        jai_int_map_copy(&to->sounding, &from->sounding) < 0 ||
        jai_heap_copy(&to->endings, &from->endings) < 0 ||
        jai_array_copy(&to->free_tracks, &from->free_tracks) < 0 ||
        jai_array_copy(&to->open_tracks, &from->open_tracks) < 0 ||
        jai_key_map_copy(&to->path_ids, &from->path_ids) < 0 ||
        jai_bytes_copy(&to->path_bytes, &from->path_bytes) < 0 ||
        jai_heap_copy(&to->gates, &from->gates) < 0 || jai_key_map_copy(&to->flows, &from->flows) < 0 ||
        jai_key_map_copy(&to->contents, &from->contents) < 0 ||
        jai_array_copy(&to->jumped, &from->jumped) < 0 ||
        jai_int_map_copy(&to->timeouts, &from->timeouts) < 0 ||
        jai_heap_copy(&to->timeout_heap, &from->timeout_heap) < 0 ||
        jai_array_copy(&to->last_notes, &from->last_notes) < 0 ||
        jai_bytes_copy(&to->request_path, &from->request_path) < 0 ||
        jai_array_copy(&to->following, &from->following) < 0 ||
        jai_array_copy(&to->spinning, &from->spinning) < 0 || jai_array_copy(&to->dirty, &from->dirty) < 0 ||
        jai_array_copy(&to->stale, &from->stale) < 0 ||
        jai_key_map_copy(&to->table_contents, &from->table_contents) < 0 ||
        jai_array_copy(&to->table_points, &from->table_points) < 0 ||
        jai_bytes_copy(&to->table_bytes, &from->table_bytes) < 0 ||
        jai_array_copy(&to->round_paths, &from->round_paths) < 0;
    return failed ? -1 : 0;
}
