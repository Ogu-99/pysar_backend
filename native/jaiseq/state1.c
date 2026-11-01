#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"
#include "jaiseq/state.h"

static void write_oscillator(JaiWriter *writer, const JaiOscillator *oscillator)
{
    jai_write_tuple(writer, 7);
    jai_write_int(writer, oscillator->target);
    jai_write_float(writer, oscillator->rate);
    jai_write_maybe(writer, oscillator->attack.content >= 0, oscillator->attack.content);
    jai_write_maybe(writer, oscillator->release.content >= 0, oscillator->release.content);
    jai_write_float(writer, oscillator->width);
    jai_write_float(writer, oscillator->vertex);
    jai_write_int(writer, oscillator->release_continues);
}

static void write_flow(JaiCore *core, int32_t slot, JaiWriter *writer)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    JaiVoice *voice = track->slots[0] ? jai_voice(core, track->slots[0]) : NULL;
    jai_write_int(writer, track->position);
    jai_write_ints(writer, track->returns, track->stack_depth);
    jai_write_ints(writer, track->counts, JAI_STACK_DEPTH);
    jai_write_int(writer, track->wait);
    jai_write_int(writer, track->waits_for_note);
    jai_write_int(writer, track->waits_for_note && voice != NULL);
    if (track->waits_for_note && voice != NULL && voice->has_end) {
        jai_write_float(writer, jai_round9(voice->ends_at - core->time));
    } else {
        jai_write_none(writer);
    }

    jai_write_tuple(writer, 4);
    jai_write_int(writer, track->enabled);
    jai_write_int(writer, track->raised);
    jai_write_int(writer, track->active);
    jai_write_ints(writer, track->handlers, JAI_INTERRUPTS_1);
    jai_write_tuple(writer, 2);
    jai_write_int(writer, track->saved_position);
    jai_write_int(writer, track->saved_wait);
    jai_write_tuple(writer, 3);
    jai_write_int(writer, track->timer_count);
    jai_write_int(writer, track->timer);
    jai_write_int(writer, track->timer_interval);
    jai_write_ints(writer, track->registers, JAI_REGISTERS_1);
    jai_write_ints(writer, track->ports, JAI_PORTS);
    jai_write_int(writer, track->imports);
    jai_write_int(writer, track->exports);
    jai_write_int(writer, jai_running_mask(core, slot));
    jai_write_tuple(writer, 4);
    jai_write_int(writer, track->tempo);
    jai_write_int(writer, track->tempo_set);
    jai_write_float(writer, track->accumulator);
    jai_write_float(writer, track->tempo_factor);
    jai_write_tuple(writer, 4);
    jai_write_int(writer, track->note_flags);
    jai_write_int(writer, track->gate_mode);
    jai_write_int(writer, track->note_played);
    jai_write_int(writer, track->note_ticks);
    jai_write_int(writer, track->final_transpose);
    jai_write_int(writer, track->last_note);
}

static void write_content(JaiCore *core, int32_t slot, JaiWriter *writer)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    jai_write_int(writer, track->transpose);
    jai_write_int(writer, track->gate_rate);
    jai_write_int(writer, track->time_relation);
    jai_write_int(writer, track->direct_release);
    if (track->has_adsr) {
        jai_write_ints(writer, track->adsr, 4);
    } else {
        jai_write_none(writer);
    }

    jai_write_ints(writer, track->routes, 2);
    jai_write_tuple(writer, 2);
    write_oscillator(writer, &track->oscillators[0]);
    write_oscillator(writer, &track->oscillators[1]);
    jai_write_ints(writer, track->mix, JAI_MIX_LINES);
    jai_write_ints(writer, track->pan_types, 3);
    jai_write_ints(writer, track->parent_pan_types, 3);
    jai_write_int(writer, track->muted);
    jai_write_tuple(writer, JAI_TIMED);
    for (int index = 0; index < JAI_TIMED; index++) {
        const JaiTimed *param = &track->timed[index];
        jai_write_tuple(writer, 4);
        jai_write_float(writer, param->value);
        jai_write_float(writer, param->target);
        jai_write_float(writer, param->duration);
        jai_write_float(writer, param->step);
    }

    jai_write_tuple(writer, JAI_SLOTS);
    for (int index = 0; index < JAI_SLOTS; index++) {
        JaiVoice *voice = track->slots[index] ? jai_voice(core, track->slots[index]) : NULL;
        jai_write_maybe(writer, voice != NULL, voice != NULL ? voice->key : 0);
    }
}

static int image_of_content(JaiCore *core, int32_t slot, JaiBytes *bytes)
{
    JaiImage image;
    if (jai_image_start(&image, bytes) < 0) {
        return -1;
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    const int64_t settings[] = {track->transpose,      track->gate_rate, track->time_relation,
                                track->direct_release, track->has_adsr,  track->routes[0],
                                track->routes[1],      track->muted};
    jai_image_ints(&image, settings, (int)(sizeof(settings) / sizeof(settings[0])));
    jai_image_ints(&image, track->adsr, 4);
    for (int index = 0; index < 2; index++) {
        const JaiOscillator *oscillator = &track->oscillators[index];
        jai_image_int(&image, oscillator->target);
        jai_image_float(&image, oscillator->rate);
        jai_image_int(&image, oscillator->attack.content);
        jai_image_int(&image, oscillator->release.content);
        jai_image_float(&image, oscillator->width);
        jai_image_float(&image, oscillator->vertex);
        jai_image_int(&image, oscillator->release_continues);
    }

    jai_image_ints(&image, track->mix, JAI_MIX_LINES);
    jai_image_ints(&image, track->pan_types, 3);
    jai_image_ints(&image, track->parent_pan_types, 3);
    for (int index = 0; index < JAI_TIMED; index++) {
        jai_image_float(&image, track->timed[index].value);
        jai_image_float(&image, track->timed[index].target);
        jai_image_float(&image, track->timed[index].duration);
        jai_image_float(&image, track->timed[index].step);
    }

    for (int index = 0; index < JAI_SLOTS; index++) {
        JaiVoice *voice = track->slots[index] ? jai_voice(core, track->slots[index]) : NULL;
        jai_image_int(&image, voice != NULL);
        jai_image_int(&image, voice != NULL ? voice->key : 0);
    }

    return jai_image_finish(&image, bytes);
}

static void write_note_ends(JaiCore *core, int32_t slot, JaiWriter *writer)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    if (!JAI_PATH(core, track->path)->watching) {
        return;
    }

    jai_write_tuple(writer, JAI_SLOTS);
    for (int index = 0; index < JAI_SLOTS; index++) {
        JaiVoice *voice = track->slots[index] ? jai_voice(core, track->slots[index]) : NULL;
        if (voice == NULL || !voice->has_end) {
            jai_write_none(writer);
        } else {
            jai_write_float(writer, jai_round9(voice->ends_at - core->time));
        }
    }
}

int jai1_round_state(JaiCore *core, int32_t slot, JaiBytes *bytes)
{
    JaiWriter writer;
    if (jai_writer_start(&writer, bytes) < 0) {
        return -1;
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    jai_write_tuple(&writer, 5);
    jai_write_tuple(&writer, 19);
    write_flow(core, slot, &writer);
    jai_write_tuple(&writer, 13);
    write_content(core, slot, &writer);
    jai_write_maybe(&writer, track->parent != JAI_NONE,
                    track->parent != JAI_NONE ? JAI_TRACK(core, track->parent)->final_transpose : 0);
    jai_write_int(&writer, jai1_stopped_slots(core, slot));
    jai_write_ints(&writer, core->arguments, 8);
    return jai_writer_finish(&writer, bytes);
}

static int number_of(JaiCore *core, JaiKeyMap *known, int32_t path, JaiBytes *state, int64_t *number)
{
    int added;
    int64_t slot = jai_key_map_put2(known, (const uint8_t *)&path, sizeof(path), state->data, state->size,
                                    (int64_t)known->count, &added);
    if (slot < 0) {
        return jai_out_of_memory(core);
    }

    *number = jai_key_map_value(known, slot);
    return JAI_OK;
}

int jai1_loop_state(JaiCore *core, JaiArray *flow, JaiArray *content, JaiArray *parts, JaiArray *tracks)
{
    JaiBytes *state = &core->state_bytes;
    size_t count = core->following.count;
    for (size_t index = 0; index < count; index++) {
        int32_t slot = JAI_AT(core->following, int32_t, index);
        JaiWriter writer;
        if (jai_writer_start(&writer, state) < 0) {
            return jai_out_of_memory(core);
        }

        write_flow(core, slot, &writer);
        write_note_ends(core, slot, &writer);
        int64_t number;
        if (jai_writer_finish(&writer, state) < 0 ||
            number_of(core, &core->flows, JAI_TRACK(core, slot)->path, state, &number) < 0) {
            return jai_out_of_memory(core);
        }

        int64_t *item = jai_array_push(flow);
        int64_t *part = parts != NULL ? jai_array_push(parts) : item;
        int32_t *listed = tracks != NULL ? jai_array_push(tracks) : (int32_t *)item;
        if (item == NULL || part == NULL || listed == NULL) {
            return jai_out_of_memory(core);
        }

        *item = number;
        if (parts != NULL) {
            *part = number;
        }

        if (tracks != NULL) {
            *listed = slot;
        }
    }

    for (size_t index = 0; index < count; index++) {
        int32_t slot = JAI_AT(core->following, int32_t, index);
        JaiBytes *image = &core->image_bytes;
        if (image_of_content(core, slot, image) < 0) {
            return jai_out_of_memory(core);
        }

        JaiTrack *track = JAI_TRACK(core, slot);
        int64_t number;
        if (track->content_image_epoch == core->number_epoch &&
            jai_image_known(image, track->has_content_image, &track->content_image)) {
            number = track->content_image_number;
        } else {
            JaiWriter writer;
            if (jai_writer_start(&writer, state) < 0) {
                return jai_out_of_memory(core);
            }

            write_content(core, slot, &writer);
            if (jai_writer_finish(&writer, state) < 0 ||
                number_of(core, &core->contents, JAI_TRACK(core, slot)->path, state, &number) < 0) {
                return jai_out_of_memory(core);
            }

            track = JAI_TRACK(core, slot);
            track->content_image.size = 0;
            if (jai_bytes_append(&track->content_image, image->data, image->size) < 0) {
                return jai_out_of_memory(core);
            }

            track->has_content_image = 1;
            track->content_image_number = number;
            track->content_image_epoch = core->number_epoch;
        }

        int64_t *item = jai_array_push(content);
        if (item == NULL) {
            return jai_out_of_memory(core);
        }

        *item = number;
    }

    return JAI_OK;
}

int jai1_check_for_loop(JaiCore *core)
{
    JaiArray *flow = &core->loop_flow, *content = &core->loop_content;
    JaiArray *parts = &core->loop_parts, *tracks = &core->loop_tracks;
    flow->count = content->count = parts->count = tracks->count = 0;
    if (jai_array_push(flow) == NULL || jai_array_push(flow) == NULL) {
        return jai_out_of_memory(core);
    }

    JAI_AT(*flow, int64_t, 0) = core->tempo;
    JAI_AT(*flow, int64_t, 1) = core->timebase;
    int status = jai1_loop_state(core, flow, content, parts, tracks);
    JaiArray polling;
    jai_array_init(&polling, sizeof(int32_t));
    if (status == JAI_OK) {
        status = jai1_polling(core, core->tick - 1, &polling);
    }

    if (status == JAI_OK) {
        status = jai_finder_check(core, &JAI_AT(*flow, int64_t, 0), flow->count, (int64_t *)content->data,
                                  content->count, (int32_t *)tracks->data, (int64_t *)parts->data,
                                  tracks->count, (int32_t *)polling.data, polling.count);
    }

    jai_array_free(&polling);
    if (status == JAI_OK && core->finder.loop.found) {
        jai_key_map_clear(&core->flows);
        jai_key_map_clear(&core->contents);
        core->number_epoch++;
    }

    return status;
}
