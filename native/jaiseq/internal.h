#ifndef PYSAR_CORE_JAISEQ_INTERNAL_H
#define PYSAR_CORE_JAISEQ_INTERNAL_H

#include <float.h>
#include <math.h>

#include "jaiseq/core.h"

#define U8  0xFFLL
#define U16 0xFFFFLL
#define U32 0xFFFFFFFFLL

#define JAI_FIRST_TRACK    0x100
#define JAI_DEPTH_1_TRACKS 0x110
#define JAI_NUMBER_DEPTH   15

static inline int64_t jai_s8(int64_t value)
{
    return (int64_t)(int8_t)(uint8_t)(value & U8);
}

static inline int64_t jai_s16(int64_t value)
{
    return (int64_t)(int16_t)(uint16_t)(value & U16);
}

static inline int64_t jai_s32(int64_t value)
{
    return (int64_t)(int32_t)(uint32_t)(value & U32);
}

static inline double jai_f32(double value)
{
    if (value > FLT_MAX || value < -FLT_MAX) {
        // Half a step beyond the largest float, 2^128 - 2^103
        double magnitude = value < 0 ? -value : value;
        double rounded = magnitude < 0x1.ffffffp127 ? (double)FLT_MAX : INFINITY;
        return value < 0 ? -rounded : rounded;
    }

    return (double)(float)value;
}

static inline int64_t jai_trunc(double value)
{
    if (!(value > -9.2e18)) {
        return value != value ? 0 : INT64_MIN;
    }

    return value < 9.2e18 ? (int64_t)value : INT64_MAX;
}

void jai_core_init(JaiCore *core, int generation);
void jai_core_free(JaiCore *core);
int jai_core_copy(JaiCore *to, const JaiCore *from);

// Interns a path and returns it's id if there is enough memory available.
// Otherwise returns -1
int32_t jai_path_id(JaiCore *core, const uint8_t *path, int32_t depth);
const uint8_t *jai_path_of(JaiCore *core, int32_t id);

int jai_path_compare(JaiCore *core, int32_t one, int32_t other);
int jai_path_extends(JaiCore *core, int32_t path, int32_t prefix);

int32_t jai_track_new(JaiCore *core, int32_t parent, uint8_t index, int64_t position);
void jai_track_ref(JaiCore *core, int32_t slot);
void jai_track_unref(JaiCore *core, int32_t slot);

void jai_set_child(JaiCore *core, int32_t slot, int index, int32_t child);

int32_t jai_open_track(JaiCore *core, int32_t path);
int jai_set_open(JaiCore *core, int32_t slot);
void jai_unset_open(JaiCore *core, int32_t slot);
int jai_is_muted(JaiCore *core, int32_t slot);
int64_t jai_transpose_total(JaiCore *core, int32_t slot);
int64_t jai_running_mask(JaiCore *core, int32_t slot);
int jai_has_children(JaiTrack *track);

JaiEvent *jai_event(JaiCore *core, uint8_t kind, int32_t track);
int jai_warn(JaiCore *core, int32_t track, const char *format, ...);
int jai_jumped(JaiCore *core, int32_t slot);

int jai_trace_begin(JaiCore *core, int32_t slot, size_t *index);
void jai_trace_end(JaiCore *core, int32_t slot, size_t index);
int jai_was_jumped(JaiCore *core, int32_t path);


const JaiCommand *jai_command_at(JaiCore *core, int64_t position);

int jai_read_bytes(JaiCore *core, int64_t offset, int size, int64_t *value);


double jai_ticks_per_subframe(int64_t tempo, int64_t timebase);
double jai_tempo_factor_1(int64_t tempo, int64_t timebase);
double jai_clock_step(JaiCore *core, int64_t tempo, int64_t timebase);
double jai_time_of(JaiCore *core, int64_t subframe);
int64_t jai_ticks_until(JaiCore *core, int64_t last, int has_most, int64_t most);
int64_t jai_ticks_before(JaiCore *core, double end, int64_t ticks);

JaiVoice *jai_voice(JaiCore *core, int64_t number);
int64_t jai_new_voice_number(JaiCore *core);

int jai_make_room(JaiCore *core, int64_t priority, int *plays);
int jai_add_voice(JaiCore *core, const JaiVoice *voice);
int jai_release_voice(JaiCore *core, int32_t track, int64_t number, int immediately, int has_release,
                      int64_t release, int has_at, double at);
int jai_voice_end_at(JaiCore *core, JaiVoice *voice, double end);
int jai_drop_voice(JaiCore *core, int64_t number, double now);
int jai_forget_ended_voices(JaiCore *core);
int jai_next_end(JaiCore *core, double *end);
int jai_sounding_until(JaiCore *core, double *until);
double jai_unheld_until(JaiCore *core);

int jai_step(JaiCore *core);
int64_t jai_idle_ticks(JaiCore *core, int has_most, int64_t most, int *failed);
int jai_skip(JaiCore *core, int64_t ticks);
int jai_change(JaiCore *core, int parameter, int64_t value);
int jai_perform(JaiCore *core, int64_t loops, int64_t max_ticks);
int jai_end_voice(JaiCore *core, int64_t number, int has_at, double at);

int jai2_begin(JaiCore *core);
int jai2_run_tracks(JaiCore *core);
int jai2_stall(JaiCore *core, int *reason);
int64_t jai2_idle_ticks(JaiCore *core, int has_most, int64_t most, int *has_idle, int *failed);
void jai2_count_down(JaiCore *core, int64_t ticks);
void jai2_forget(JaiCore *core, const JaiVoice *voice);
int jai2_steal(JaiCore *core, int64_t number);
int jai2_release(JaiCore *core, int64_t number, int has_at, double at, int immediately);
void jai2_sync_first_track(JaiCore *core);
int jai2_run_tick(JaiCore *core, int32_t slot, int *finished);
int jai2_note_on(JaiCore *core, int32_t slot, int64_t voice, int64_t key, int64_t velocity);
int jai2_gate_on(JaiCore *core, int32_t slot, int64_t key, int64_t velocity, int64_t ticks, int64_t flags);
int jai2_release_slot(JaiCore *core, int32_t slot, int index);
int jai2_open_child(JaiCore *core, int32_t slot, int64_t index, int64_t position);
int jai2_close_child(JaiCore *core, int32_t slot, int64_t index);
int jai2_close(JaiCore *core, int32_t slot);
void jai2_init_track(JaiTrack *track);
int jai2_stuck(JaiCore *core, int32_t slot);
int jai2_wakes_by_interrupt(JaiTrack *track);


double jai_round9(double value);
int jai_loop_state(JaiCore *core, JaiArray *flow, JaiArray *content, JaiArray *parts, JaiArray *tracks);
int jai_check_for_loop(JaiCore *core);



int jai_finder_init(JaiFinder *finder);
void jai_finder_free(JaiFinder *finder);
int jai_finder_copy(JaiFinder *to, const JaiFinder *from);
void jai_finder_found(JaiCore *core, const JaiLoop *loop);
int jai_finder_played(JaiCore *core, int64_t tick, size_t first, size_t last);
int jai_finder_check(JaiCore *core, const int64_t *flow, size_t flow_count, const int64_t *content,
                     size_t content_count, const int32_t *tracks, const int64_t *parts, size_t track_count,
                     const int32_t *polling, size_t polling_count);



int jai_python_voice_info(JaiCore *core, JaiEvent *event, JaiVoice *voice, int *plays);

int jai_python_round_error(JaiCore *core, double value);
int jai_python_zero_division(JaiCore *core);
int jai_python_unpack_error(JaiCore *core, int64_t count, int64_t expected);
int jai_python_index_error(JaiCore *core);
int jai_python_min_error(JaiCore *core);
int jai_python_runtime_error(JaiCore *core, const char *message);

void jai_python_release(JaiCore *core, void *object);

void jai_gil_drop(JaiCore *core);
void jai_gil_take(JaiCore *core);

int jai_round(JaiCore *core, double value, double *rounded);

#endif
