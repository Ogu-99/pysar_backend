#ifndef PYSAR_CORE_JAISEQ_JAUDIO2_H
#define PYSAR_CORE_JAISEQ_JAUDIO2_H

#include "jaiseq/core.h"

int64_t jai2_read_register(JaiCore *core, int32_t slot, int64_t number);
int jai2_write_register(JaiCore *core, int32_t slot, int64_t number, int64_t value);
void jai2_registers_write(JaiTrack *track, int64_t number, int64_t value);
int64_t jai2_read_import(JaiTrack *track, int64_t port);
int64_t jai2_read_export(JaiTrack *track, int64_t port);
void jai2_write_port(JaiTrack *track, int64_t port, int64_t value);
void jai2_count_timer(JaiTrack *track);
int jai2_read_data(JaiCore *core, int32_t slot, int64_t offset, int size, int64_t *value, int *found);
int jai2_check_interrupt(JaiCore *core, int32_t slot);
int jai2_first_track_sets(JaiCore *core, int32_t slot, int parameter, int64_t value);
int jai2_reg(JaiCore *core, int32_t slot, int64_t operation, int64_t number, int64_t operand);
int jai2_reg_table_load(JaiCore *core, int32_t slot, const int64_t *values, int *finish);
double jai2_from_byte(int64_t value);
double jai2_from_half(int64_t value);
int jai2_move(JaiCore *core, int32_t slot, int64_t target, double value, int64_t ticks);
int jai2_has_oscillator(JaiCore *core, int32_t slot, int64_t oscillator);
int jai2_fir_set(JaiCore *core, int32_t slot, int64_t table, int *finish);
int jai2_sync_cpu(JaiCore *core, int64_t value);
void jai2_raise_interrupt(JaiTrack *track, int kind);

// notes2.c
int jai2_end_gates(JaiCore *core);
int jai2_next_gate(JaiCore *core, int64_t *gate);

#endif
