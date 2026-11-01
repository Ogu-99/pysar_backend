#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/state.h"

//
// round(x, 9)
//

static double round_by_text(double value)
{
    char text[64];
    snprintf(text, sizeof(text), "%.9f", value);
    return strtod(text, NULL);
}

// A number of 128 bits which fit in mantissa x 10^9
typedef struct {
    uint64_t high;
    uint64_t low;
} Wide;

static int bit_of(Wide number, int index)
{
    return (int)((index >= 64 ? number.high >> (index - 64) : number.low >> index) & 1);
}

static int any_below(Wide number, int index)
{
    if (index <= 0) {
        return 0;
    }

    if (index >= 64) {
        uint64_t high = index >= 128 ? number.high : number.high & ((UINT64_C(1) << (index - 64)) - 1);
        return number.low != 0 || (index > 64 && high != 0);
    }

    return (number.low & ((UINT64_C(1) << index) - 1)) != 0;
}

static uint64_t shifted(Wide number, int shift)
{
    if (shift >= 128) {
        return 0;
    }

    if (shift >= 64) {
        return number.high >> (shift - 64);
    }

    return shift == 0 ? number.low : number.low >> shift | number.high << (64 - shift);
}

double jai_round9(double value)
{
    if (!isfinite(value) || value == 0.0) {
        return value;
    }

    double magnitude = fabs(value);
    if (magnitude >= 9007199.0) {
        return round_by_text(value);
    }

    int exponent;
    double fraction = frexp(magnitude, &exponent);
    uint64_t mantissa = (uint64_t)ldexp(fraction, 53);
    int shift = 53 - exponent;
    if (shift <= 0) {
        return value;
    }

    const uint64_t billion = 1000000000u;
    uint64_t upper = (mantissa >> 32) * billion;
    uint64_t lower = (mantissa & 0xFFFFFFFFu) * billion;
    Wide product;
    product.low = lower + (upper << 32);
    product.high = (upper >> 32) + (product.low < lower);
    uint64_t quotient = shifted(product, shift);
    int half = shift - 1 < 128 && bit_of(product, shift - 1);
    if (half && (any_below(product, shift - 1) || (quotient & 1))) {
        quotient++;
    }

    double rounded = (double)quotient / 1e9;
    return value < 0 ? -rounded : rounded;
}

static int write_flow_2(JaiCore *core, int32_t slot, JaiBytes *bytes)
{
    JaiWriter writer;
    if (jai_writer_start(&writer, bytes) < 0) {
        return -1;
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    JaiVoice *voice = track->slots[0] ? jai_voice(core, track->slots[0]) : NULL;
    jai_write_tuple(&writer, 17);
    jai_write_int(&writer, track->position);
    jai_write_ints(&writer, track->returns, track->stack_depth);
    jai_write_ints(&writer, track->counts, JAI_STACK_DEPTH);
    jai_write_int(&writer, track->wait);
    jai_write_int(&writer, track->waits_for_note);
    jai_write_int(&writer, track->waits_for_note && voice != NULL);
    if (track->waits_for_note && voice != NULL && voice->has_end) {
        jai_write_float(&writer, jai_round9(voice->ends_at - core->time));
    } else {
        jai_write_none(&writer);
    }

    jai_write_int(&writer, track->interrupt_table);
    jai_write_int(&writer, track->interrupt_mask);
    jai_write_int(&writer, track->interrupts);
    jai_write_maybe(&writer, track->has_interrupted_at, track->interrupted_at);
    jai_write_tuple(&writer, 3);
    jai_write_int(&writer, track->timer_count);
    jai_write_int(&writer, track->timer);
    jai_write_int(&writer, track->timer_interval);
    jai_write_ints(&writer, track->registers, JAI_REGISTERS_2);
    jai_write_ints(&writer, track->ports, JAI_PORTS);
    jai_write_int(&writer, track->imports);
    jai_write_int(&writer, track->exports);
    jai_write_int(&writer, jai_running_mask(core, slot));
    return jai_writer_finish(&writer, bytes);
}

static int write_content_2(JaiCore *core, int32_t slot, JaiBytes *bytes)
{
    JaiWriter writer;
    if (jai_writer_start(&writer, bytes) < 0) {
        return -1;
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    const int64_t settings[9] = {track->transpose, track->latest_key,       track->bend_sense,
                                 track->gate_rate, track->skip_samples,     track->bank,
                                 track->program,   track->note_on_priority, track->release_priority};
    jai_write_tuple(&writer, 26);
    for (int index = 0; index < 9; index++) {
        jai_write_int(&writer, settings[index]);
    }

    jai_write_float(&writer, track->pan_power);
    jai_write_int(&writer, track->direct_release);
    jai_write_tuple(&writer, 3);
    jai_write_float(&writer, track->vibrato_depth);
    jai_write_float(&writer, track->vibrato_rate);
    jai_write_int(&writer, track->vibrato_delay);
    jai_write_tuple(&writer, 3);
    jai_write_float(&writer, track->tremolo_depth);
    jai_write_float(&writer, track->tremolo_rate);
    jai_write_int(&writer, track->tremolo_delay);
    jai_write_tuple(&writer, 2);
    for (int index = 0; index < 2; index++) {
        jai_write_maybe(&writer, track->has_envelope[index], track->envelopes[index]);
    }

    if (track->has_adsr) {
        jai_write_ints(&writer, track->adsr, 4);
    } else {
        jai_write_none(&writer);
    }

    jai_write_tuple(&writer, 2);
    jai_write_float(&writer, track->envelope_scales[0]);
    jai_write_float(&writer, track->envelope_scales[1]);
    jai_write_ints(&writer, track->mix, JAI_MIX_LINES);
    jai_write_ints(&writer, track->fir, JAI_FILTER_TAPS);
    jai_write_ints(&writer, track->iir, JAI_FILTER_TAPS);
    jai_write_int(&writer, track->filter_mode);
    jai_write_int(&writer, track->iir_cutoff);
    jai_write_int(&writer, track->muted);
    jai_write_int(&writer, track->tied);
    jai_write_int(&writer, track->key_sweep);
    jai_write_tuple(&writer, JAI_MOVERS);
    for (int index = 0; index < JAI_MOVERS; index++) {
        const JaiMover *mover = &track->movers[index];
        jai_write_tuple(&writer, 3);
        jai_write_float(&writer, mover->value);
        jai_write_float(&writer, mover->target);
        jai_write_int(&writer, mover->ticks);
    }

    jai_write_tuple(&writer, JAI_SLOTS);
    for (int index = 0; index < JAI_SLOTS; index++) {
        JaiVoice *voice = track->slots[index] ? jai_voice(core, track->slots[index]) : NULL;
        jai_write_maybe(&writer, voice != NULL, voice != NULL ? voice->key : 0);
    }

    return jai_writer_finish(&writer, bytes);
}

static int image_of_content_2(JaiCore *core, int32_t slot, JaiBytes *bytes)
{
    JaiImage image;
    if (jai_image_start(&image, bytes) < 0) {
        return -1;
    }

    JaiTrack *track = JAI_TRACK(core, slot);
    const int64_t settings[] = {track->transpose,
                                track->latest_key,
                                track->bend_sense,
                                track->gate_rate,
                                track->skip_samples,
                                track->bank,
                                track->program,
                                track->note_on_priority,
                                track->release_priority,
                                track->direct_release,
                                track->vibrato_delay,
                                track->tremolo_delay,
                                track->has_envelope[0],
                                track->envelopes[0],
                                track->has_envelope[1],
                                track->envelopes[1],
                                track->has_adsr,
                                track->filter_mode,
                                track->iir_cutoff,
                                track->muted,
                                track->tied,
                                track->key_sweep};
    jai_image_ints(&image, settings, (int)(sizeof(settings) / sizeof(settings[0])));
    jai_image_ints(&image, track->adsr, 4);
    const double floats[] = {track->pan_power,         track->vibrato_depth, track->vibrato_rate,
                             track->tremolo_depth,     track->tremolo_rate,  track->envelope_scales[0],
                             track->envelope_scales[1]};
    for (size_t index = 0; index < sizeof(floats) / sizeof(floats[0]); index++) {
        jai_image_float(&image, floats[index]);
    }

    jai_image_ints(&image, track->mix, JAI_MIX_LINES);
    jai_image_ints(&image, track->fir, JAI_FILTER_TAPS);
    jai_image_ints(&image, track->iir, JAI_FILTER_TAPS);
    for (int index = 0; index < JAI_MOVERS; index++) {
        jai_image_float(&image, track->movers[index].value);
        jai_image_float(&image, track->movers[index].target);
        jai_image_int(&image, track->movers[index].ticks);
    }

    for (int index = 0; index < JAI_SLOTS; index++) {
        JaiVoice *voice = track->slots[index] ? jai_voice(core, track->slots[index]) : NULL;
        jai_image_int(&image, voice != NULL);
        jai_image_int(&image, voice != NULL ? voice->key : 0);
    }

    return jai_image_finish(&image, bytes);
}

static int number_state(JaiCore *core, JaiKeyMap *known, int32_t path, JaiBytes *state, uint8_t *has_cached,
                        int64_t *cached, JaiBytes *cached_state, int64_t *number)
{
    if (*has_cached && cached_state->size == state->size &&
        (state->size == 0 || memcmp(cached_state->data, state->data, state->size) == 0)) {
        *number = *cached;
        return JAI_OK;
    }

    int added;
    int64_t slot = jai_key_map_put2(known, (const uint8_t *)&path, sizeof(path), state->data, state->size,
                                    (int64_t)known->count, &added);
    if (slot < 0) {
        return jai_out_of_memory(core);
    }

    *number = jai_key_map_value(known, slot);
    cached_state->size = 0;
    if (jai_bytes_append(cached_state, state->data, state->size) < 0) {
        return jai_out_of_memory(core);
    }

    *has_cached = 1;
    *cached = *number;
    return JAI_OK;
}

int jai_loop_state(JaiCore *core, JaiArray *flow, JaiArray *content, JaiArray *parts, JaiArray *tracks)
{
    JaiBytes *state = &core->state_bytes;
    for (size_t place = 0; place < core->open_tracks.count; place++) {
        int32_t slot = JAI_AT(core->open_tracks, int32_t, place);
        JaiTrack *track = JAI_TRACK(core, slot);
        int64_t number;
        state->size = 0;
        if (write_flow_2(core, slot, state) < 0) {
            return jai_out_of_memory(core);
        }

        if (number_state(core, &core->flows, track->path, state, &track->has_numbered_flow,
                         &track->numbered_flow, &track->numbered_flow_state, &number) < 0) {
            return JAI_FAILED;
        }

        int64_t *flow_item = jai_array_push(flow);
        int64_t *part = parts ? jai_array_push(parts) : flow_item;
        int32_t *track_item = tracks ? jai_array_push(tracks) : (int32_t *)flow_item;
        if (flow_item == NULL || part == NULL || track_item == NULL) {
            return jai_out_of_memory(core);
        }

        *flow_item = number;
        if (parts) {
            *part = number;
        }

        if (tracks) {
            *track_item = slot;
        }

        JaiBytes *image = &core->image_bytes;
        if (image_of_content_2(core, slot, image) < 0) {
            return jai_out_of_memory(core);
        }

        track = JAI_TRACK(core, slot);
        if (jai_image_known(image, track->has_content_image, &track->content_image)) {
            number = track->content_image_number;
        } else {
            state->size = 0;
            if (write_content_2(core, slot, state) < 0) {
                return jai_out_of_memory(core);
            }

            track = JAI_TRACK(core, slot);
            if (number_state(core, &core->contents, track->path, state, &track->has_numbered_content,
                             &track->numbered_content, &track->numbered_content_state, &number) < 0) {
                return JAI_FAILED;
            }

            track = JAI_TRACK(core, slot);
            track->content_image.size = 0;
            if (jai_bytes_append(&track->content_image, image->data, image->size) < 0) {
                return jai_out_of_memory(core);
            }

            track->has_content_image = 1;
            track->content_image_number = number;
        }

        int64_t *content_item = jai_array_push(content);
        if (content_item == NULL) {
            return jai_out_of_memory(core);
        }

        *content_item = number;
    }

    return JAI_OK;
}

int jai_check_for_loop(JaiCore *core)
{
    JaiArray *flow = &core->loop_flow, *content = &core->loop_content;
    JaiArray *parts = &core->loop_parts, *tracks = &core->loop_tracks;
    flow->count = content->count = parts->count = tracks->count = 0;
    if (jai_array_push(flow) == NULL || jai_array_push(flow) == NULL) {
        return jai_out_of_memory(core);
    }

    JAI_AT(*flow, int64_t, 0) = core->tempo;
    JAI_AT(*flow, int64_t, 1) = core->timebase;
    int status = jai_loop_state(core, flow, content, parts, tracks);
    if (status == JAI_OK) {
        status = jai_finder_check(core, &JAI_AT(*flow, int64_t, 0), flow->count, (int64_t *)content->data,
                                  content->count, (int32_t *)tracks->data, (int64_t *)parts->data,
                                  tracks->count, NULL, 0);
    }

    if (status == JAI_OK && core->finder.loop.found) {
        jai_key_map_clear(&core->flows);
        jai_key_map_clear(&core->contents);
        core->number_epoch++;
    }

    return status;
}
