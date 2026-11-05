#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <float.h>
#include <math.h>

#include "sequence/jai_clock.h"

static int float_error(const char *format, double value)
{
    PyObject *number = PyFloat_FromDouble(value);
    if (number != NULL) {
        PyErr_Format(PyExc_ValueError, format, number);
        Py_DECREF(number);
    }

    return -1;
}

static int check_state(double accumulator, double step)
{
    if (!isfinite(accumulator) || accumulator < 1.0 || accumulator > FLT_MAX) {
        return float_error("clock accumulator must fit a finite float and be at least 1 tick, got %R", accumulator);
    }

    if (!isfinite(step) || fabs(step) > FLT_MAX) {
        return float_error("clock step must fit a finite float, got %R", step);
    }

    if (step > 0.0 && (float)(0.5f + (float)step) == 0.5f) {
        return float_error("clock step is too small to advance the accumulator, got %R", step);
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
        PyErr_Format(PyExc_OverflowError, "clock subframe exceeds the 64-bit range from subframe %lld", subframe);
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
        PyErr_Format(PyExc_OverflowError, "clock subframe exceeds the 64-bit range from subframe %lld", subframe);
        return NULL;
    }

    return PyLong_FromLongLong((long long)counted);
}

static PyMethodDef methods[] = {
    {"advance", advance, METH_VARARGS, NULL},
    {"count", count, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.sequence._clock",
    .m_doc = "Advance JAudio clocks with single-precision accumulators.\n\n"
             "The Python clock classes call advance() and count() for subframe timing.\n"
             "Both functions reject states that cannot advance within the native numeric limits.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__clock(void)
{
    return PyModuleDef_Init(&module_definition);
}
