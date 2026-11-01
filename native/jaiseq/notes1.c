#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define OVERWRITES 4

static JaiTrack *track_of(JaiCore *core, int32_t slot)
{
    return JAI_TRACK(core, slot);
}

static void note_of(JaiCore *core, int32_t slot, JaiEvent *event, int64_t number, int64_t key,
                    int64_t velocity, int has_length, int64_t length)
{
    JaiTrack *track = track_of(core, slot);
    memset(event, 0, sizeof(*event));
    event->kind = JAI_EVENT_NOTE_ON;
    event->serial = ++core->event_serial;
    event->tick = core->tick;
    event->time = core->time;
    event->track = track->path;
    JaiNote *note = &event->u.note;
    note->voice = number;
    note->key = key & U8;
    note->velocity = velocity & U8;
    if (has_length) {
        note->has |= JAI_HAS_LENGTH;
        note->length = length;
    }

    note->program = track->program;
    note->priority = track->note_on_priority;
    int overwrites = track->routes[0] >= 0 && track->routes[0] < OVERWRITES;
    if (overwrites && track->has_adsr) {
        note->has |= JAI_HAS_ATTACK | JAI_HAS_HOLD | JAI_HAS_DECAY | JAI_HAS_SUSTAIN;
        note->attack = track->adsr[0];
        note->hold = track->adsr[1];
        note->decay = track->adsr[2];
        note->sustain = track->adsr[3];
        if (track->direct_release) {
            note->has |= JAI_HAS_RELEASE;
            note->release = track->direct_release;
        }
    }

    note->bank = track->bank;
}

static int keep_last_note(JaiCore *core, int32_t path, const JaiEvent *event)
{
    JaiPath *entry = JAI_PATH(core, path);
    if (entry->last_note == JAI_NONE) {
        JaiEvent *kept = jai_array_push(&core->last_notes);
        if (kept == NULL) {
            return jai_out_of_memory(core);
        }

        JAI_PATH(core, path)->last_note = (int64_t)core->last_notes.count - 1;
    }

    JaiEvent *kept = &JAI_AT(core->last_notes, JaiEvent, JAI_PATH(core, path)->last_note);
    *kept = *event;
    kept->object = NULL;
    return JAI_OK;
}

static int time_out(JaiCore *core, int64_t number, int64_t subframes)
{
    int64_t release = core->subframe + subframes;
    JaiHeapItem item = {.a = release, .f = 0.0, .b = number};
    if (jai_int_map_set(&core->timeouts, number, release) < 0 ||
        jai_heap_push(&core->timeout_heap, item) < 0) {
        return jai_out_of_memory(core);
    }

    return JAI_OK;
}

static int report_setup(JaiCore *core, int32_t slot);

static int start(JaiCore *core, int32_t slot, int64_t index, int64_t key, int64_t velocity, int64_t subframes,
                 int has_ticks, int64_t ticks, int *played)
{
    *played = 0;
    int64_t number = jai_new_voice_number(core);
    JaiEvent event;
    note_of(core, slot, &event, number, key, velocity, has_ticks && subframes > 0, ticks);
    JaiVoice voice;
    int plays;
    if (jai_python_voice_info(core, &event, &voice, &plays) < 0) {
        return JAI_FAILED;
    }

    int64_t priority = track_of(core, slot)->note_on_priority;
    int status = plays ? jai_make_room(core, priority, &plays) : JAI_OK;
    if (status < 0 || !plays) {
        jai_python_release(core, event.object);
        return status;
    }

    JaiTrack *track = track_of(core, slot);
    voice.number = number;
    voice.track = track->path;
    voice.key = event.u.note.key;
    voice.priority = priority;
    voice.has_release_priority = 1;
    voice.release_priority = track->release_priority;
    status = jai_add_voice(core, &voice);
    if (status == JAI_OK) {
        track_of(core, slot)->slots[index] = number;
        if (subframes > 0) {
            status = time_out(core, number, subframes);
        }
    }

    if (status == JAI_OK) {
        status = report_setup(core, slot);
    }

    JaiEvent *kept = status == JAI_OK ? jai_array_push(&core->events) : NULL;
    if (kept == NULL) {
        jai_python_release(core, event.object);
        return status == JAI_OK ? jai_out_of_memory(core) : status;
    }

    *kept = event;
    *played = 1;
    return keep_last_note(core, track_of(core, slot)->path, &event);
}

static int go_on(JaiCore *core, int32_t slot, int64_t number, int64_t key, int64_t velocity,
                 int64_t subframes, int has_ticks, int64_t ticks)
{
    JaiEvent event;
    note_of(core, slot, &event, number, key, velocity, has_ticks && subframes > 0, ticks);
    event.u.note.continues = 1;
    JaiVoice *voice = jai_voice(core, number);
    if (voice != NULL) {
        voice->key = event.u.note.key;
    }

    if (subframes >= 0 && time_out(core, number, subframes) < 0) {
        return JAI_FAILED;
    }

    JaiEvent *kept = jai_array_push(&core->events);
    if (kept == NULL) {
        return jai_out_of_memory(core);
    }

    *kept = event;
    return keep_last_note(core, track_of(core, slot)->path, &event);
}

int jai1_play(JaiCore *core, int32_t slot, int64_t index, int64_t key, int64_t velocity, int64_t subframes,
              int has_ticks, int64_t ticks, int held, int *played)
{
    *played = 0;
    JaiTrack *track = track_of(core, slot);
    if (held) {
        int64_t number = track->slots[index];
        JaiVoice *voice = number ? jai_voice(core, number) : NULL;
        if (!number) {
            return JAI_OK;
        }

        int64_t timeout;
        if (voice != NULL && !voice->released && !jai_int_map_get(&core->timeouts, number, &timeout) &&
            go_on(core, slot, number, key, velocity, subframes, has_ticks, ticks) < 0) {
            return JAI_FAILED;
        }

        *played = 1;
        return JAI_OK;
    }

    if (jai_is_muted(core, slot)) {
        return JAI_OK;
    }

    if (jai1_release_note(core, slot, index, 0) < 0) {
        return JAI_FAILED;
    }

    return start(core, slot, index, key, velocity, subframes, has_ticks, ticks, played);
}

int jai1_sweep(JaiCore *core, int32_t slot, int64_t key, int64_t subframes)
{
    JaiTrack *track = track_of(core, slot);
    int64_t number = track->slots[JAI_GATE_SLOT];
    if (!number) {
        return JAI_OK;
    }

    JaiVoice *voice = jai_voice(core, number);
    int64_t voice_key = voice != NULL ? voice->key : 0;
    int64_t last = JAI_PATH(core, track->path)->last_note;
    JaiEvent *started = last == JAI_NONE ? NULL : &JAI_AT(core->last_notes, JaiEvent, last);
    if (started != NULL && started->u.note.voice != number) {
        started = NULL;
    }

    JaiEvent note;
    if (started != NULL) {
        note = *started;
    } else {
        note_of(core, slot, &note, number, key, 0, 0, 0);
    }

    note.serial = ++core->event_serial;
    note.object = NULL;
    note.u.note.key = key & U8;
    note.u.note.has |= JAI_HAS_SWEEP;
    note.u.note.sweep_semitones = voice_key - key;
    note.u.note.sweep_length = subframes;
    note.u.note.continues = started != NULL ? started->u.note.continues : 1;
    JaiEvent *replaced = NULL;
    for (size_t index = core->events.count; started != NULL && index > core->step_start; index--) {
        JaiEvent *event = &JAI_AT(core->events, JaiEvent, index - 1);
        if (event->serial == started->serial) {
            replaced = event;
            break;
        }
    }

    if (replaced != NULL) {
        jai_python_release(core, replaced->object);
        *replaced = note;
    } else {
        JaiEvent *appended = jai_array_push(&core->events);
        if (appended == NULL) {
            return jai_out_of_memory(core);
        }

        *appended = note;
    }

    if (keep_last_note(core, track_of(core, slot)->path, &note) < 0) {
        return JAI_FAILED;
    }

    voice = jai_voice(core, number);
    if (voice != NULL) {
        voice->key = key & U8;
    }

    return JAI_OK;
}

int jai1_release_note(JaiCore *core, int32_t slot, int64_t index, int64_t release)
{
    JaiTrack *track = track_of(core, slot);
    int64_t number = track->slots[index];
    if (!number) {
        return JAI_OK;
    }

    track->slots[index] = 0;
    JaiVoice *voice = jai_voice(core, number);
    if (voice == NULL || voice->released) {
        return JAI_OK;
    }

    jai_int_map_remove(&core->timeouts, number);
    if (jai_release_voice(core, track->path, number, 0, release != 0, release, 0, 0.0) < 0) {
        return JAI_FAILED;
    }

    voice = jai_voice(core, number);
    if (voice != NULL && voice->has_release_priority) {
        voice->priority = voice->release_priority;
    }

    return JAI_OK;
}

int64_t jai1_stopped_slots(JaiCore *core, int32_t slot)
{
    JaiTrack *track = track_of(core, slot);
    int64_t stopped = 0;
    for (int index = 0; index < JAI_SLOTS; index++) {
        if (!track->slots[index] || jai_voice(core, track->slots[index]) == NULL) {
            stopped |= (int64_t)1 << index;
        }
    }

    return stopped;
}

int jai1_stopped(JaiCore *core, int32_t slot, int64_t *stopped)
{
    JAI_PATH(core, track_of(core, slot)->path)->watching = 1;
    *stopped = jai1_stopped_slots(core, slot);
    return JAI_OK;
}

int jai1_stop_notes(JaiCore *core, int32_t slot)
{
    for (int index = 0; index < JAI_SLOTS; index++) {
        JaiTrack *track = track_of(core, slot);
        int64_t number = track->slots[index];
        if (!number) {
            continue;
        }

        track->slots[index] = 0;
        jai_int_map_remove(&core->timeouts, number);
        if (jai2_release(core, number, 0, 0.0, 1) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}

int jai1_end_timeouts(JaiCore *core)
{
    while (core->timeout_heap.count && core->timeout_heap.items[0].a <= core->subframe) {
        JaiHeapItem item = jai_heap_pop(&core->timeout_heap);
        int64_t release;
        if (!jai_int_map_get(&core->timeouts, item.b, &release) || release != item.a) {
            continue;
        }

        jai_int_map_remove(&core->timeouts, item.b);
        JaiVoice *voice = jai_voice(core, item.b);
        if (voice != NULL && !voice->released &&
            jai2_release(core, item.b, 1, jai_time_of(core, item.a), 0) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}

int jai1_next_timeout(JaiCore *core, int64_t *timeout)
{
    JaiHeap *heap = &core->timeout_heap;
    int64_t release;
    while (heap->count &&
           (!jai_int_map_get(&core->timeouts, heap->items[0].b, &release) || release != heap->items[0].a)) {
        jai_heap_pop(heap);
    }

    if (!heap->count) {
        return 0;
    }

    *timeout = heap->items[0].a;
    return 1;
}

void jai1_forget(JaiCore *core, const JaiVoice *voice)
{
    jai_int_map_remove(&core->timeouts, voice->number);
    jai2_forget(core, voice);
}

static int change(JaiCore *core, int32_t path, int place, double value)
{
    static const int parameters[19] = {JAI_P_VOLUME,    JAI_P_PITCH,       JAI_P_PAN,        JAI_P_FX_MIX,
                                       JAI_P_DOLBY,     JAI_P_DIST_FILTER, JAI_P_IIR_CUTOFF, JAI_P_MIX,
                                       JAI_P_MIX,       JAI_P_MIX,         JAI_P_MIX,        JAI_P_MIX,
                                       JAI_P_MIX,       JAI_P_BEND,        JAI_P_PAN_POWER,  JAI_P_PAN_POWER,
                                       JAI_P_PAN_POWER, JAI_P_OSC_ROUTE,   JAI_P_OSC_ROUTE};
    static const int lfos[19] = {0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 0, 0, 1, 2, 0, 1};
    JaiEvent *event = jai_event(core, JAI_EVENT_TRACK_CHANGE, path);
    if (event == NULL) {
        return JAI_FAILED;
    }

    event->u.change.parameter = parameters[place];
    event->u.change.value = value;
    event->u.change.lfo = lfos[place];
    return JAI_OK;
}

int jai1_report_oscillators(JaiCore *core, int32_t slot)
{
    // the oscillators that changed since they were reported
    for (int index = 0; index < 2; index++) {
        JaiTrack *track = track_of(core, slot);
        const JaiOscillator *oscillator = &track->oscillators[index];
        if (track->has_reported_oscillator[index] &&
            jai1_same_oscillator(oscillator, &track->reported_oscillators[index])) {
            continue;
        }

        track->has_reported_oscillator[index] = 1;
        track->reported_oscillators[index] = *oscillator;
        JaiEvent *event = jai_event(core, JAI_EVENT_OSCILLATOR_CHANGE, track->path);
        if (event == NULL) {
            return JAI_FAILED;
        }

        event->u.oscillator.slot = index;
        event->u.oscillator.oscillator = track_of(core, slot)->oscillators[index];
    }

    return JAI_OK;
}

static int report_setup(JaiCore *core, int32_t slot)
{
    // the mix lines, the pan powers and the routes since they were last reported
    JaiTrack *track = track_of(core, slot);
    int32_t path = track->path;
    JaiPath *entry = JAI_PATH(core, path);
    double before[19];
    for (int place = 0; place < 19; place++) {
        before[place] = entry->has_reported ? entry->reported[place] : NAN;
    }

    double setup[11];
    for (int line = 0; line < JAI_MIX_LINES; line++) {
        setup[line] = (double)track->mix[line];
    }

    for (int index = 0; index < 3; index++) {
        setup[6 + index] = (double)track->registers[8 + index];
    }

    setup[9] = (double)track->routes[0];
    setup[10] = (double)track->routes[1];
    static const int places[11] = {7, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18};
    for (int index = 0; index < 11; index++) {
        int place = places[index];
        if (setup[index] != before[place]) {
            if (change(core, path, place, setup[index]) < 0) {
                return JAI_FAILED;
            }

            before[place] = setup[index];
        }
    }

    entry = JAI_PATH(core, path);
    entry->has_reported = 1;
    memcpy(entry->reported, before, sizeof(before));
    return jai1_report_oscillators(core, slot);
}
