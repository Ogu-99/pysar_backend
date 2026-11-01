#ifndef PYSAR_CORE_SEQUENCE_JAISEQ_CORE_H
#define PYSAR_CORE_SEQUENCE_JAISEQ_CORE_H

#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include "jaiseq/core.h"

enum {
    NAME_TICK,
    NAME_TIME,
    NAME_TRACK,
    NAME_VOICE,
    NAME_KEY,
    NAME_VELOCITY,
    NAME_LENGTH,
    NAME_PROGRAM,
    NAME_INITIAL_PAN,
    NAME_PRIORITY,
    NAME_ATTACK,
    NAME_DECAY,
    NAME_SUSTAIN,
    NAME_RELEASE,
    NAME_HOLD,
    NAME_SWEEP,
    NAME_CONTINUES,
    NAME_BANK,
    NAME_IMMEDIATE,
    NAME_AT,
    NAME_PARAMETER,
    NAME_VALUE,
    NAME_LFO,
    NAME_SLOT,
    NAME_TARGET,
    NAME_RATE,
    NAME_WIDTH,
    NAME_VERTEX,
    NAME_RELEASE_CONTINUES,
    NAME_COMMAND,
    NAME_REASON,
    NAME_SEMITONES,
    NAME_IN_MILLISECONDS,
    NAME_IN_SUBFRAMES,
    NAME_DURATION,
    NAME_PEAK_RELEASE,
    NAME_MESSAGE,
    NAME_VOICE_INFO,
    NAME_STATE,
    NAME_COUNT,
};

typedef struct {
    PyObject *note_on;
    PyObject *note_off;
    PyObject *track_change;
    PyObject *oscillator_change;
    PyObject *player_change;
    PyObject *track_start;
    PyObject *track_end;
    PyObject *end;
    PyObject *sweep;
    PyObject *player_warning;
    PyObject *track_parameters[JAI_P_COUNT];
    PyObject *player_parameters[2];
    PyObject *end_reasons[4];
    PyObject *empty;
    PyObject *names[NAME_COUNT];
} JaiPython;

extern JaiPython jai_python;

typedef struct {
    JaiCore core;
    int busy;
    PyObject *command_at;
    PyObject *random;
    PyObject *tables;
} JaiPlayerObject;


PyObject *jai_take_events(JaiPlayerObject *player);
PyObject *jai_take_warnings(JaiPlayerObject *player);
PyObject *jai_take_silences(JaiPlayerObject *player);
PyObject *jai_track_number(JaiCore *core, int32_t path);

void jai_release_objects(JaiCore *core);

void jai_hold_objects(JaiCore *core);
int jai_setup_python(PyObject *namespace_);

int jai_read_settings(JaiPlayerObject *player, PyObject *settings);
int jai_read_random(JaiPlayerObject *player);
int jai_write_random(JaiPlayerObject *player);

PyObject *jai_tracks(JaiPlayerObject *player);
PyObject *jai_take_traced(JaiPlayerObject *player);
PyObject *jai_table_object(JaiPlayerObject *player, JaiTable table);

#endif
