#ifndef PYSAR_CORE_JAISEQ_JAUDIO1_H
#define PYSAR_CORE_JAISEQ_JAUDIO1_H

#include "jaiseq/core.h"

#define JAI1_GO_ON    0
#define JAI1_END_TICK 1
#define JAI1_AGAIN    2
#define JAI1_FINISH   3

// registers1.c
int64_t jai1_extend8(int64_t value);
void jai1_mirror(JaiTrack *track);
void jai1_write_direct(JaiTrack *track, int64_t number, int64_t value);
int64_t jai1_read_direct(JaiCore *core, int32_t slot, int64_t number, int64_t stopped);
int64_t jai1_read32(JaiCore *core, int32_t slot, int64_t number, int64_t stopped);
int64_t jai1_exchange(JaiCore *core, int32_t slot, int64_t number, int64_t stopped);
int jai1_stopped_for(JaiCore *core, int32_t slot, int64_t number, int64_t *stopped);
int64_t jai1_random_next(JaiCore *core);
void jai1_time_param(JaiTrack *track, const JaiCommand *command);
void jai1_write_result(JaiTrack *track, int64_t number, int64_t value, int64_t wide_value);
int jai1_reg_param(JaiCore *core, int32_t slot, const JaiCommand *command);

// interp1.c
int jai1_run_tick(JaiCore *core, int32_t slot, int *finished);
void jai1_write_port(JaiTrack *track, int64_t port, int64_t value);
int jai1_wakes_by_interrupt(JaiTrack *track);
int64_t jai1_dsp_time(JaiCore *core, JaiTrack *track, int64_t ticks, int64_t gate, int *failed);

// settings1.c
int jai1_init_tables(JaiCore *core);
void jai1_start_oscillators(JaiCore *core, JaiTrack *track);
int jai1_settings(JaiCore *core, int32_t slot, int opcode, const int64_t *values, int count, int *handled);
void jai1_moved(JaiTrack *track, int param, double value);
int jai1_same_oscillator(const JaiOscillator *one, const JaiOscillator *other);

// notes1.c
int jai1_play(JaiCore *core, int32_t slot, int64_t index, int64_t key, int64_t velocity, int64_t subframes,
              int has_ticks, int64_t ticks, int held, int *played);
int jai1_sweep(JaiCore *core, int32_t slot, int64_t key, int64_t subframes);
int jai1_release_note(JaiCore *core, int32_t slot, int64_t index, int64_t release);
int jai1_stopped(JaiCore *core, int32_t slot, int64_t *stopped);
int64_t jai1_stopped_slots(JaiCore *core, int32_t slot);
int jai1_stop_notes(JaiCore *core, int32_t slot);
int jai1_end_timeouts(JaiCore *core);
int jai1_next_timeout(JaiCore *core, int64_t *timeout);
void jai1_forget(JaiCore *core, const JaiVoice *voice);
int jai1_report_values(JaiCore *core);
int jai1_note_round(JaiCore *core, int32_t slot, int quiet);
int jai1_spins(JaiCore *core, int32_t slot, int *spins);

// player1.c
int jai1_begin(JaiCore *core);
int jai1_run_tracks(JaiCore *core);
int jai1_finished(JaiCore *core);
int jai1_stall(JaiCore *core, int *reason);
int64_t jai1_idle_ticks(JaiCore *core, int has_most, int64_t most, int *has_idle, int *failed);
int jai1_skip(JaiCore *core, int64_t ticks);
void jai1_count_down(JaiCore *core, int64_t ticks);
void jai1_sync_first_track(JaiCore *core);
int jai1_open_child(JaiCore *core, int32_t slot, int64_t flags, int64_t position);
int jai1_close_child(JaiCore *core, int32_t slot, int64_t index);
int jai1_jumps_into_command(JaiCore *core, int64_t target);
void jai1_exported(JaiCore *core, int32_t slot, int64_t port, int64_t value);
int jai1_stuck(JaiCore *core, int32_t slot);
int jai1_polling(JaiCore *core, int64_t tick, JaiArray *polling);

// state1.c
int jai1_loop_state(JaiCore *core, JaiArray *flow, JaiArray *content, JaiArray *parts, JaiArray *tracks);
int jai1_check_for_loop(JaiCore *core);
int jai1_round_state(JaiCore *core, int32_t slot, JaiBytes *bytes);

#endif
