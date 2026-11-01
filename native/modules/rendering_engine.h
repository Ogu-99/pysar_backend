#ifndef PYSAR_CORE_RENDERING_ENGINE_H
#define PYSAR_CORE_RENDERING_ENGINE_H

#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include "render/render.h"

typedef struct {
    RenderWave wave;
    int16_t samples[];
} OwnedWave;

typedef struct {
    uint32_t count;
    TablePoint points[];
} OwnedTable;

typedef struct {
    RenderEngine *engine;
    OwnedWave **waves;
    Py_ssize_t wave_count;
    Py_ssize_t wave_capacity;
    OwnedTable **tables;
    Py_ssize_t table_count;
    Py_ssize_t table_capacity;
    int rendering;
} Engine;

Engine *render_module_engine(PyObject *capsule);

int render_module_check_float(double value, const char *what);

PyObject *render_module_add_table(PyObject *module, PyObject *args);
PyObject *render_module_set_oscillators(PyObject *module, PyObject *args);
PyObject *render_module_set_track_oscillator(PyObject *module, PyObject *args);
PyObject *render_module_end_track(PyObject *module, PyObject *args);

// JHell
PyObject *render_module_jaudio_tables(PyObject *module, PyObject *unused);
PyObject *render_module_jaudio1_tables(PyObject *module, PyObject *unused);

#endif
