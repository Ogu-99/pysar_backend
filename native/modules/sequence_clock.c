#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <float.h>
#include <math.h>

#include "sequence/jai_clock.h"

static int check_state(double accumulator, double step)
{
    if (!isfinite(accumulator) || accumulator < 1.0 || accumulator > FLT_MAX) {
        PyErr_SetString(PyExc_ValueError, "The clock accumulator must be finite and at least one tick");
        return -1;
    }

    if (!isfinite(step) || fabs(step) > FLT_MAX) {
        PyErr_SetString(PyExc_ValueError, "The clock step must fit in a finite float");
        return -1;
    }

    if (step > 0.0 && (float)(0.5f + (float)step) == 0.5f) {
        PyErr_SetString(PyExc_ValueError, "The clock step is too small to advance the accumulator");
        return -1;
    }

    return 0;
}

static PyObject *advance(PyObject *module, PyObject *args)
{
    (void)module;

    long long subframe;
    double accumulator;
    double step;
    long long ticks;
    if (!PyArg_ParseTuple(args, "LddL:advance", &subframe, &accumulator, &step, &ticks)) {
        return NULL;
    }

    if (check_state(accumulator, step) < 0) {
        return NULL;
    }

    JaiClockState state = {.subframe = subframe, .accumulator = (float)accumulator};
    int64_t moved = jai_clock_advance(&state, (float)step, ticks);
    if (moved < 0) {
        PyErr_SetString(PyExc_OverflowError, "The clock's subframe exceeds the 64-bit range");
        return NULL;
    }

    return Py_BuildValue("(LdL)", (long long)state.subframe, (double)state.accumulator, (long long)moved);
}

static PyObject *count(PyObject *module, PyObject *args)
{
    (void)module;

    long long subframe;
    double accumulator;
    double step;
    int skip_next;
    long long most;
    long long limit;
    if (!PyArg_ParseTuple(args, "LddpLL:count", &subframe, &accumulator, &step, &skip_next, &most, &limit)) {
        return NULL;
    }

    if (check_state(accumulator, step) < 0) {
        return NULL;
    }

    JaiClockState state = {.subframe = subframe, .accumulator = (float)accumulator};
    int64_t counted = jai_clock_count(state, (float)step, skip_next, most, limit);
    if (counted < 0) {
        PyErr_SetString(PyExc_OverflowError, "The clock's subframe exceeds the 64-bit range");
        return NULL;
    }

    return PyLong_FromLongLong((long long)counted);
}

//
// Module
//

static PyMethodDef methods[] = {
    {"advance", advance, METH_VARARGS, NULL},
    {"count", count, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.sequence._clock",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__clock(void)
{
    return PyModuleDef_Init(&module_definition);
}
