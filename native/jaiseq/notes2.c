#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio2.h"

#define TRACK_POOL     200
#define SWEEP          0x80
#define TIE            0x40
#define FULL_GATE_RATE 100
#define PERCENT        100.0
#define JAI_ONE        65536.0

static JaiTrack *track_of(JaiCore *core, int32_t slot)
{
    return JAI_TRACK(core, slot);
}

//
// Notes
//

static double gate_subframes(JaiTrack *track, int64_t ticks)
{
    double time = jai_f32((double)ticks);
    if (track->gate_rate != FULL_GATE_RATE) {
        time = jai_f32(time * jai_f32((double)track->gate_rate / PERCENT));
    }

    double step = track->ticks_per_subframe;
    if (step <= 0) {
        return -1;
    }

    return jai_f32(time / step);
}

static void note_event(JaiCore *core, int32_t slot, JaiNote *note, int64_t number, int64_t key,
                       int64_t velocity, int has_length, int64_t length, int has_sweep, int64_t up,
                       int64_t subframes)
{
    JaiTrack *track = track_of(core, slot);
    memset(note, 0, sizeof(*note));
    note->voice = number;
    if (has_sweep) {
        note->has |= JAI_HAS_SWEEP;
        note->sweep_semitones = -up;
        note->sweep_length = subframes;
        key += up;
    }

    note->key = key & U8;
    note->velocity = velocity;
    if (has_length) {
        note->has |= JAI_HAS_LENGTH;
        note->length = length;
    }

    note->program = track->program;
    note->priority = track->note_on_priority;
    if (track->has_adsr) {
        note->has |= JAI_HAS_ATTACK | JAI_HAS_HOLD | JAI_HAS_DECAY | JAI_HAS_SUSTAIN;
        note->attack = track->adsr[0];
        note->hold = track->adsr[1];
        note->decay = track->adsr[2];
        note->sustain = track->adsr[3];
    }

    if (track->direct_release) {
        note->has |= JAI_HAS_RELEASE;
        note->release = track->direct_release;
    }

    note->bank = track->bank;
}

static int time_gate(JaiCore *core, int32_t slot, int64_t number, int64_t start, int64_t timer)
{
    JaiTrack *track = track_of(core, slot);
    if (!timer) {
        track->has_gate_release = 0;
        return JAI_OK;
    }

    track->has_gate_release = 1;
    track->gate_release = start + timer;
    JaiHeapItem item = {.a = track->gate_release, .f = 0.0, .b = number};
    return jai_heap_push(&core->gates, item) < 0 ? jai_out_of_memory(core) : JAI_OK;
}

static int start_note(JaiCore *core, int32_t slot, int index, int64_t key, int64_t velocity, int64_t timer,
                      int has_length, int64_t length, int has_sweep, int64_t up, int64_t subframes)
{
    int64_t number = jai_new_voice_number(core);
    JaiEvent event;
    memset(&event, 0, sizeof(event));
    event.kind = JAI_EVENT_NOTE_ON;
    event.serial = ++core->event_serial;
    event.tick = core->tick;
    event.time = core->time;
    event.track = track_of(core, slot)->path;
    note_event(core, slot, &event.u.note, number, key, velocity, has_length, length, has_sweep, up,
               subframes);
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
        track = track_of(core, slot);
        track->slots[index] = number;
        if (index == JAI_GATE_SLOT) {
            track->key_sweep = has_sweep ? up : 0;
            status = time_gate(core, slot, number, core->subframe, timer);
        }
    }

    JaiEvent *kept = status == JAI_OK ? jai_array_push(&core->events) : NULL;
    if (kept == NULL) {
        jai_python_release(core, event.object);
        return status == JAI_OK ? jai_out_of_memory(core) : status;
    }

    *kept = event;
    return JAI_OK;
}

int jai2_release_slot(JaiCore *core, int32_t slot, int index)
{
    JaiTrack *track = track_of(core, slot);
    int64_t number = track->slots[index];
    if (!number) {
        return JAI_OK;
    }

    track->slots[index] = 0;
    if (index == JAI_GATE_SLOT) {
        track->has_gate_release = 0;
    }

    return jai2_release(core, number, 0, 0.0, 0);
}

int jai2_release(JaiCore *core, int64_t number, int has_at, double at, int immediately)
{
    JaiVoice *voice = jai_voice(core, number);
    if (voice == NULL) {
        return JAI_OK;
    }

    if (jai_release_voice(core, voice->track, number, immediately, 0, 0, has_at, at) < 0) {
        return JAI_FAILED;
    }

    voice = jai_voice(core, number);
    if (voice != NULL && voice->has_release_priority) {
        voice->priority = voice->release_priority;
    }

    return JAI_OK;
}

int jai2_steal(JaiCore *core, int64_t number)
{
    return jai2_release(core, number, 0, 0.0, 1);
}

int jai2_note_on(JaiCore *core, int32_t slot, int64_t index, int64_t key, int64_t velocity)
{
    if (index >= JAI_SLOTS) {
        return jai_warn(core, slot, "A track has no note %lld", (long long)index);
    }

    if (index == JAI_GATE_SLOT &&
        jai_warn(core, slot, "A note-on on voice 0 takes the place of the gate note") < 0) {
        return JAI_FAILED;
    }

    if (jai_is_muted(core, slot)) {
        return JAI_OK;
    }

    if (jai2_release_slot(core, slot, (int)index) < 0) {
        return JAI_FAILED;
    }

    key = (key + jai_transpose_total(core, slot)) & U8;
    return start_note(core, slot, (int)index, key, velocity & U8, 0, 0, 0, 0, 0, 0);
}

static int go_on(JaiCore *core, int32_t slot, int64_t number, int64_t key, int64_t velocity, int64_t timer,
                 int has_length, int64_t length, int has_sweep, int64_t up, int64_t subframes)
{
    JaiTrack *track = track_of(core, slot);
    if (has_sweep) {
        track->key_sweep = up;
    } else {
        key += track->key_sweep;
    }

    JaiEvent *event = jai_event(core, JAI_EVENT_NOTE_ON, track->path);
    if (event == NULL) {
        return JAI_FAILED;
    }

    note_event(core, slot, &event->u.note, number, key, velocity, has_length, length, has_sweep, up,
               subframes);
    event->u.note.continues = 1;
    JaiVoice *voice = jai_voice(core, number);
    if (voice != NULL) {
        voice->key = event->u.note.key;
    }

    return time_gate(core, slot, number, core->subframe - 1, timer);
}

int jai2_gate_on(JaiCore *core, int32_t slot, int64_t key, int64_t velocity, int64_t ticks, int64_t flags)
{
    int sweeps = (flags & SWEEP) != 0;
    int ties = (flags & TIE) != 0;
    JaiTrack *track = track_of(core, slot);
    int64_t target = key + jai_transpose_total(core, slot);
    int64_t start = sweeps ? track->latest_key : target;
    double cut = gate_subframes(track, ticks);
    int64_t subframes = cut < 0 ? 0 : (jai_trunc(cut) & U32);
    int64_t timer = ties || ticks == 0 ? 0 : subframes;
    int64_t up = target - start;
    velocity &= U8;
    if (!track->tied) {
        if (jai2_release_slot(core, slot, JAI_GATE_SLOT) < 0) {
            return JAI_FAILED;
        }

        if (!jai_is_muted(core, slot) && start_note(core, slot, JAI_GATE_SLOT, start & U8, velocity, timer,
                                                    timer != 0, ticks, sweeps, up, subframes) < 0) {
            return JAI_FAILED;
        }
    } else {
        int64_t number = track->slots[JAI_GATE_SLOT];
        if (number && go_on(core, slot, number, start & U8, velocity, timer, timer != 0, ticks, sweeps, up,
                            subframes) < 0) {
            return JAI_FAILED;
        }
    }

    track = track_of(core, slot);
    track->tied = (uint8_t)ties;
    track->latest_key = target & U8;
    return JAI_OK;
}

static int sounding_gate(JaiCore *core, int64_t release, int64_t number)
{
    JaiVoice *voice = jai_voice(core, number);
    if (voice == NULL) {
        return 0;
    }

    int32_t slot = jai_open_track(core, voice->track);
    if (slot == JAI_NONE) {
        return 0;
    }

    JaiTrack *track = track_of(core, slot);
    return track->slots[JAI_GATE_SLOT] == number && track->has_gate_release && track->gate_release == release;
}

int jai2_end_gates(JaiCore *core)
{
    while (core->gates.count && core->gates.items[0].a < core->subframe) {
        JaiHeapItem item = jai_heap_pop(&core->gates);
        if (!sounding_gate(core, item.a, item.b)) {
            continue;
        }

        JaiTrack *track = track_of(core, jai_open_track(core, jai_voice(core, item.b)->track));
        track->slots[JAI_GATE_SLOT] = 0;
        track->has_gate_release = 0;
        if (jai2_release(core, item.b, 1, jai_time_of(core, item.a), 0) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}

int jai2_next_gate(JaiCore *core, int64_t *gate)
{
    while (core->gates.count && !sounding_gate(core, core->gates.items[0].a, core->gates.items[0].b)) {
        jai_heap_pop(&core->gates);
    }

    if (!core->gates.count) {
        return 0;
    }

    *gate = core->gates.items[0].a;
    return 1;
}

void jai2_forget(JaiCore *core, const JaiVoice *voice)
{
    int32_t slot = jai_open_track(core, voice->track);
    if (slot == JAI_NONE) {
        return;
    }

    JaiTrack *track = track_of(core, slot);
    for (int index = 0; index < JAI_SLOTS; index++) {
        if (track->slots[index] == voice->number) {
            track->slots[index] = 0;
            if (index == JAI_GATE_SLOT) {
                track->has_gate_release = 0;
            }
        }
    }
}
