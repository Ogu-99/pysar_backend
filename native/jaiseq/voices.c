#include <float.h>
#include <math.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"
#include "sequence/jai_clock.h"

#define RESTRIKE_SECONDS 10.0
#define LAST_SUBFRAME    ((int64_t)1 << 62)
#define TICK             1.0

//
// The clock
//

double jai_ticks_per_subframe(int64_t tempo, int64_t timebase)
{
    double factor = jai_f32(4.0 / 3.0);
    double dac_rate = jai_f32(32000.0 * jai_f32(1.0008897));
    double product = jai_f32(factor * jai_f32((double)(timebase * tempo)));
    return jai_f32(product / dac_rate);
}

double jai_tempo_factor_1(int64_t tempo, int64_t timebase)
{
    double divisor = jai_f32(jai_f32(32028.5 * 60.0) / 80.0);
    return jai_f32(jai_f32(jai_f32((double)timebase) * jai_f32((double)tempo)) / divisor);
}

double jai_clock_step(JaiCore *core, int64_t tempo, int64_t timebase)
{
    if (core->generation == JAI_GENERATION_1) {
        return core->clock_free ? TICK : jai_tempo_factor_1(tempo, timebase);
    }

    return jai_ticks_per_subframe(tempo, timebase);
}

double jai_time_of(JaiCore *core, int64_t subframe)
{
    return (double)subframe * core->subframe_seconds;
}

static JaiClockState clock_state(JaiCore *core)
{
    JaiClockState state = {.subframe = core->subframe, .accumulator = core->accumulator};
    return state;
}

static float step_of(JaiCore *core)
{
    return (float)jai_clock_step(core, core->tempo, core->timebase);
}

int64_t jai_ticks_until(JaiCore *core, int64_t last, int has_most, int64_t most)
{
    int64_t limit = last < LAST_SUBFRAME ? last + 1 : LAST_SUBFRAME;
    int64_t counted =
        jai_clock_count(clock_state(core), step_of(core), 0, has_most ? most : LAST_SUBFRAME, limit);
    if (counted < 0) {
        return jai_python_runtime_error(core, "The clock's subframe exceeds the 64-bit range");
    }

    return counted;
}

static int64_t first_subframe_at(JaiCore *core, double time)
{
    if (!(time > 0)) {
        return 0;
    }

    if (isinf(time)) {
        return LAST_SUBFRAME;
    }

    double guess = ceil(time / jai_time_of(core, 1));
    int64_t subframe = guess >= (double)LAST_SUBFRAME ? LAST_SUBFRAME : (int64_t)guess - 1;
    if (subframe < 0) {
        subframe = 0;
    }

    while (subframe < LAST_SUBFRAME && jai_time_of(core, subframe) < time) {
        subframe++;
    }

    while (subframe > 0 && !(jai_time_of(core, subframe - 1) < time)) {
        subframe--;
    }

    return subframe;
}

int64_t jai_ticks_before(JaiCore *core, double end, int64_t ticks)
{
    int64_t counted =
        jai_clock_count(clock_state(core), step_of(core), 1, ticks, first_subframe_at(core, end));
    if (counted < 0) {
        return jai_python_runtime_error(core, "The clock's subframe exceeds the 64-bit range");
    }

    return counted;
}

static int clock_stopped(JaiCore *core)
{
    if (jai_clock_step(core, core->tempo, core->timebase) > 0) {
        return 0;
    }

    return jai_f32((double)core->accumulator - TICK) < TICK;
}

static int advance(JaiCore *core, int64_t ticks)
{
    if (core->tick > INT64_MAX - ticks) {
        return jai_python_runtime_error(core, "The clock's tick exceeds the 64-bit range");
    }

    JaiClockState state = clock_state(core);
    if (jai_clock_advance(&state, step_of(core), ticks) < 0) {
        return jai_python_runtime_error(core, "The clock's subframe exceeds the 64-bit range");
    }

    core->tick += ticks;
    core->subframe = state.subframe;
    core->accumulator = state.accumulator;
    core->time = jai_time_of(core, core->subframe);
    return JAI_OK;
}

//
// Voices
//

JaiVoice *jai_voice(JaiCore *core, int64_t number)
{
    int64_t index;
    if (!jai_int_map_get(&core->sounding, number, &index)) {
        return NULL;
    }

    return JAI_VOICE(core, index);
}

int64_t jai_new_voice_number(JaiCore *core)
{
    return ++core->voice_count;
}

int jai_voice_end_at(JaiCore *core, JaiVoice *voice, double end)
{
    if (voice->has_end && voice->ends_at <= end) {
        return JAI_OK;
    }

    voice->ends_at = end;
    voice->has_end = 1;
    if (!core->ends_reported) {
        JaiHeapItem item = {.a = 0, .f = end, .b = voice->number};
        if (jai_heap_push(&core->endings, item) < 0) {
            return jai_out_of_memory(core);
        }
    }

    return JAI_OK;
}

int jai_add_voice(JaiCore *core, const JaiVoice *voice)
{
    double now = core->time;
    if (!core->sounding.count && now - core->ended_until >= RESTRIKE_SECONDS) {
        double *silence = jai_array_push(&core->silences);
        if (silence == NULL) {
            return jai_out_of_memory(core);
        }

        silence[0] = core->ended_until;
        silence[1] = now;
    }

    int64_t index;
    if (core->free_voices.count) {
        index = JAI_AT(core->free_voices, int64_t, --core->free_voices.count);
    } else {
        if (jai_array_push(&core->voices) == NULL) {
            return jai_out_of_memory(core);
        }

        index = (int64_t)core->voices.count - 1;
    }

    JaiVoice *added = JAI_VOICE(core, index);
    *added = *voice;
    added->order = ++core->order;
    added->started = now;
    if (jai_int_map_set(&core->sounding, added->number, index) < 0) {
        return jai_out_of_memory(core);
    }

    return added->has_duration ? jai_voice_end_at(core, added, now + added->duration) : JAI_OK;
}

static double release_after(const JaiVoice *voice, double held)
{
    if (held >= voice->decay_end) {
        return voice->release;
    }

    if (held <= voice->decay_start) {
        return voice->peak_release;
    }

    double done = (held - voice->decay_start) / (voice->decay_end - voice->decay_start);
    return voice->peak_release + (voice->release - voice->peak_release) * done;
}

int jai_release_voice(JaiCore *core, int32_t track, int64_t number, int immediately, int has_release,
                      int64_t release, int has_at, double at)
{
    JaiVoice *voice = jai_voice(core, number);
    if (voice == NULL || (voice->released && !immediately)) {
        return JAI_OK;
    }

    double now = has_at ? at : core->time;
    voice->released = 1;
    double held = now - voice->started;
    double time = held > 0 ? release_after(voice, held) : 0.0;
    if (jai_voice_end_at(core, voice, immediately ? now : now + time) < 0) {
        return JAI_FAILED;
    }

    JaiEvent *event = jai_event(core, JAI_EVENT_NOTE_OFF, track);
    if (event == NULL) {
        return JAI_FAILED;
    }

    event->u.off.voice = number;
    event->u.off.immediate = (uint8_t)(immediately != 0);
    event->u.off.has_release = (uint8_t)(has_release != 0);
    event->u.off.release = release;
    event->u.off.has_at = (uint8_t)(has_at != 0);
    event->u.off.at = at;
    return JAI_OK;
}

static void forget(JaiCore *core, const JaiVoice *voice)
{
    if (core->generation == JAI_GENERATION_1) {
        jai1_forget(core, voice);
    } else {
        jai2_forget(core, voice);
    }
}

static int free_voice(JaiCore *core, int64_t number)
{
    int64_t index;
    if (!jai_int_map_get(&core->sounding, number, &index)) {
        return JAI_OK;
    }

    jai_int_map_remove(&core->sounding, number);
    int64_t *free_index = jai_array_push(&core->free_voices);
    if (free_index == NULL) {
        return jai_out_of_memory(core);
    }

    *free_index = index;
    return JAI_OK;
}

int jai_drop_voice(JaiCore *core, int64_t number, double now)
{
    JaiVoice *voice = jai_voice(core, number);
    if (voice == NULL) {
        return JAI_OK;
    }

    JaiVoice dropped = *voice;
    if (free_voice(core, number) < 0) {
        return JAI_FAILED;
    }

    if (now > core->ended_until) {
        core->ended_until = now;
    }

    forget(core, &dropped);
    return JAI_OK;
}

int jai_forget_ended_voices(JaiCore *core)
{
    double now = core->time;
    while (core->endings.count && core->endings.items[0].f <= now) {
        JaiHeapItem item = jai_heap_pop(&core->endings);
        JaiVoice *voice = jai_voice(core, item.b);
        if (voice == NULL || !voice->has_end || voice->ends_at != item.f) {
            continue;
        }

        JaiVoice ended = *voice;
        if (free_voice(core, item.b) < 0) {
            return JAI_FAILED;
        }

        if (item.f > core->ended_until) {
            core->ended_until = item.f;
        }

        forget(core, &ended);
    }

    return JAI_OK;
}

int jai_make_room(JaiCore *core, int64_t priority, int *plays)
{
    *plays = 1;
    if ((int64_t)core->sounding.count < core->voice_limit) {
        return JAI_OK;
    }

    JaiVoice *lowest = NULL;
    JaiIntMap *sounding = &core->sounding;
    for (size_t slot = 0; slot < sounding->capacity; slot++) {
        if (!sounding->used[slot]) {
            continue;
        }

        JaiVoice *voice = JAI_VOICE(core, sounding->values[slot]);
        if (lowest == NULL || voice->priority < lowest->priority ||
            (voice->priority == lowest->priority && voice->order < lowest->order)) {
            lowest = voice;
        }
    }

    if (lowest == NULL) {
        return jai_python_min_error(core);
    }

    if (lowest->priority > priority) {
        *plays = 0;
        return JAI_OK;
    }

    int64_t number = lowest->number;
    if (jai2_steal(core, number) < 0) {
        return JAI_FAILED;
    }

    return jai_drop_voice(core, number, core->time);
}

int jai_next_end(JaiCore *core, double *end)
{
    if (!core->endings.count) {
        return 0;
    }

    *end = core->endings.items[0].f;
    return 1;
}

int jai_sounding_until(JaiCore *core, double *until)
{
    JaiIntMap *sounding = &core->sounding;
    if (!sounding->count) {
        *until = core->ended_until;
        return 1;
    }

    int found = 0;
    double latest = 0.0;
    for (size_t slot = 0; slot < sounding->capacity; slot++) {
        if (!sounding->used[slot]) {
            continue;
        }

        JaiVoice *voice = JAI_VOICE(core, sounding->values[slot]);
        if (!voice->has_end) {
            return 0;
        }

        if (!found || voice->ends_at > latest) {
            latest = voice->ends_at;
            found = 1;
        }
    }

    *until = latest;
    return 1;
}

double jai_unheld_until(JaiCore *core)
{
    double latest = core->ended_until;
    JaiIntMap *sounding = &core->sounding;
    for (size_t slot = 0; slot < sounding->capacity; slot++) {
        if (sounding->used[slot]) {
            JaiVoice *voice = JAI_VOICE(core, sounding->values[slot]);
            if (voice->has_end && voice->ends_at > latest) {
                latest = voice->ends_at;
            }
        }
    }

    return latest;
}

int jai_end_voice(JaiCore *core, int64_t number, int has_at, double at)
{
    if (jai_voice(core, number) == NULL) {
        return JAI_OK;
    }

    return jai_drop_voice(core, number, has_at ? at : core->time);
}

//
// The ticks
//

int jai_change(JaiCore *core, int parameter, int64_t value)
{
    int64_t current;
    if (parameter == JAI_TEMPO) {
        current = core->tempo;
        core->tempo = value;
    } else {
        current = core->timebase;
        core->timebase = value;
    }

    if (core->generation == JAI_GENERATION_1) {
        core->clock_free = 0;
        jai1_sync_first_track(core);
    } else {
        jai2_sync_first_track(core);
    }

    if (value == current) {
        return JAI_OK;
    }

    JaiEvent *event = jai_event(core, JAI_EVENT_PLAYER_CHANGE, JAI_NONE);
    if (event == NULL) {
        return JAI_FAILED;
    }

    event->u.player.parameter = parameter;
    event->u.player.value = value;
    return JAI_OK;
}

static int end(JaiCore *core, int64_t reason)
{
    JaiEvent *event = jai_event(core, JAI_EVENT_END, JAI_NONE);
    if (event == NULL) {
        return JAI_FAILED;
    }

    event->u.reason = reason;
    return JAI_OK;
}

static int finished(JaiCore *core)
{
    if (core->generation == JAI_GENERATION_1) {
        return jai1_finished(core);
    }

    return core->root != JAI_NONE && !JAI_TRACK(core, core->root)->is_open;
}

static int play_tick(JaiCore *core, int *ended)
{
    *ended = 0;
    int generation_1 = core->generation == JAI_GENERATION_1;
    int status = generation_1 ? jai1_run_tracks(core) : jai2_run_tracks(core);
    if (status == JAI_HANG) {
        *ended = 1;
        return end(core, JAI_END_HUNG);
    }

    if (status < 0) {
        return status;
    }

    int reason = 0;
    if (finished(core)) {
        reason = JAI_END_FINISHED;
    } else if (clock_stopped(core)) {
        reason = JAI_END_STALLED;
    } else if ((generation_1 ? jai1_stall(core, &reason) : jai2_stall(core, &reason)) < 0) {
        return JAI_FAILED;
    }

    if (reason) {
        *ended = 1;
        return end(core, reason);
    }

    if (advance(core, 1) < 0) {
        return JAI_FAILED;
    }
    if (!core->ends_reported && jai_forget_ended_voices(core) < 0) {
        return JAI_FAILED;
    }

    if (!core->finder.loop.found) {
        if (core->events.count > core->step_start &&
            jai_finder_played(core, core->tick, core->step_start, core->events.count) < 0) {
            return JAI_FAILED;
        }

        if (core->jumped.count && (generation_1 ? jai1_check_for_loop(core) : jai_check_for_loop(core)) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}

int jai_step(JaiCore *core)
{
    if (core->ended) {
        return jai_python_runtime_error(core, "The sequence has ended");
    }

    if (!core->started) {
        core->started = 1;
        if ((core->generation == JAI_GENERATION_1 ? jai1_begin(core) : jai2_begin(core)) < 0) {
            return JAI_FAILED;
        }
    }

    jai_gil_drop(core);
    int ended;
    int status = play_tick(core, &ended);
    core->ended = (uint8_t)ended;
    return status;
}

int64_t jai_idle_ticks(JaiCore *core, int has_most, int64_t most, int *failed)
{
    *failed = 0;
    if (!core->started || core->ended) {
        return 0;
    }

    int has_idle;
    int64_t idle = core->generation == JAI_GENERATION_1
                       ? jai1_idle_ticks(core, has_most, most, &has_idle, failed)
                       : jai2_idle_ticks(core, has_most, most, &has_idle, failed);
    if (core->failure) {
        *failed = 1;
    }

    if (*failed || !has_idle || idle <= 0) {
        return 0;
    }

    double end_time;
    if (core->ends_reported || !jai_next_end(core, &end_time)) {
        return idle;
    }

    int64_t before = jai_ticks_before(core, end_time, idle);
    if (before < 0) {
        *failed = 1;
        return 0;
    }

    return before;
}

static int count_down(JaiCore *core, int64_t ticks)
{
    if (ticks <= 0) {
        return JAI_OK;
    }

    if (advance(core, ticks) < 0) {
        return JAI_FAILED;
    }

    if (core->generation == JAI_GENERATION_1) {
        jai1_count_down(core, ticks);
    } else {
        jai2_count_down(core, ticks);
    }

    return JAI_OK;
}

int jai_skip(JaiCore *core, int64_t ticks)
{
    if (core->generation == JAI_GENERATION_1 && ticks > 0 && core->spinning.count &&
        !core->finder.loop.found) {
        if (count_down(core, 1) < 0) {
            return JAI_FAILED;
        }
        core->skipping = 1;
        int status = jai1_check_for_loop(core);
        core->skipping = 0;
        if (status < 0) {
            return JAI_FAILED;
        }

        ticks--;
        if (core->finder.loop.found) {
            return JAI_OK;
        }
    }

    return count_down(core, ticks);
}

static int64_t perform_end(const JaiLoop *loop, int64_t loops, int64_t max_ticks)
{
    if (!loop->found) {
        return max_ticks;
    }

    int64_t length = loop->end_tick - loop->start_tick;
    if (loops < 0) {
        if (length && loops < -(loop->end_tick / length)) {
            return 0;
        }

        int64_t end = loop->end_tick + loops * length;
        return end < max_ticks ? end : max_ticks;
    }

    if (loop->end_tick >= max_ticks || (length && loops > (max_ticks - loop->end_tick) / length)) {
        return max_ticks;
    }

    return loop->end_tick + loops * length;
}

int jai_perform(JaiCore *core, int64_t loops, int64_t max_ticks)
{
    const JaiLoop *loop = &core->finder.loop;
    while (!core->ended && core->tick < max_ticks) {
        if (core->tick >= perform_end(loop, loops, max_ticks)) {
            break;
        }

        if (jai_step(core) < 0) {
            return JAI_FAILED;
        }

        core->step_start = core->events.count;
        int64_t last = perform_end(loop, loops, max_ticks);

        int failed;
        int64_t idle = jai_idle_ticks(core, 1, last - core->tick, &failed);
        if (failed) {
            return JAI_FAILED;
        }

        if (jai_skip(core, idle) < 0) {
            return JAI_FAILED;
        }
    }

    return JAI_OK;
}
