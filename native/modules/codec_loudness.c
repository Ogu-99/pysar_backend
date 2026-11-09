#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>

#include "codec/loudness.h"
#include "modules/buffer.h"

static int parse_filter(PyObject *coefficients, LoudnessFilter *filter)
{
    PyObject *sequence = PySequence_Tuple(coefficients);
    if (sequence == NULL) {
        return -1;
    }
    if (PyTuple_Size(sequence) != 10) {
        PyErr_Format(PyExc_ValueError, "loudness filter needs 10 coefficients, got %zd", PyTuple_Size(sequence));
        Py_DECREF(sequence);
        return -1;
    }
    for (Py_ssize_t index = 0; index < 10; index++) {
        double value = PyFloat_AsDouble(PyTuple_GetItem(sequence, index));
        if (value == -1.0 && PyErr_Occurred()) {
            Py_DECREF(sequence);
            return -1;
        }
        filter->stages[index / 5][index % 5] = value;
    }
    Py_DECREF(sequence);
    return 0;
}

static PyObject *block_energies(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *channels;
    PyObject *coefficients;
    Py_ssize_t block;
    Py_ssize_t hop;
    if (!PyArg_ParseTuple(args, "OOnn:block_energies", &channels, &coefficients, &block, &hop)) {
        return NULL;
    }
    if (block <= 0 || hop <= 0) {
        PyErr_Format(PyExc_ValueError, "block=%zd and hop=%zd must be positive", block, hop);
        return NULL;
    }

    LoudnessFilter filter;
    if (parse_filter(coefficients, &filter) < 0) {
        return NULL;
    }
    PyObject *list = PySequence_Tuple(channels);
    if (list == NULL) {
        return NULL;
    }

    Py_ssize_t channel_count = PyTuple_Size(list);
    PyObject **copies = calloc(channel_count == 0 ? 1 : (size_t)channel_count, sizeof(PyObject *));
    PyObject *result = NULL;
    double *blocks = NULL;
    Py_ssize_t count = -1;
    if (copies == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    for (Py_ssize_t index = 0; index < channel_count; index++) {
        Py_buffer view;
        if (PyObject_GetBuffer(PyTuple_GetItem(list, index), &view, PyBUF_SIMPLE) < 0) {
            goto done;
        }
        Py_ssize_t samples = view.len / (Py_ssize_t)sizeof(int16_t);
        if (view.len % (Py_ssize_t)sizeof(int16_t) != 0 || (count >= 0 && samples != count)) {
            PyErr_Format(PyExc_ValueError, "channel %zd has %zd bytes, expected %zd 16-bit samples", index, view.len,
                         count < 0 ? samples : count);
            PyBuffer_Release(&view);
            goto done;
        }
        count = samples;
        copies[index] = snapshot_buffer(&view);
        PyBuffer_Release(&view);
        if (copies[index] == NULL) {
            goto done;
        }
    }

    size_t block_count = loudness_block_count(count < 0 ? 0 : (size_t)count, (size_t)hop);
    blocks = calloc(block_count == 0 ? 1 : block_count, sizeof(double));
    if (blocks == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    int status = 0;
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t index = 0; index < channel_count && status == 0; index++) {
        const int16_t *samples = (const int16_t *)PyBytes_AsString(copies[index]);
        status = loudness_add_channel(samples, (size_t)count, &filter, (size_t)block, (size_t)hop, blocks);
    }
    Py_END_ALLOW_THREADS
    if (status < 0) {
        PyErr_NoMemory();
        goto done;
    }
    result = PyBytes_FromStringAndSize((const char *)blocks, (Py_ssize_t)(block_count * sizeof(double)));

done:
    free(blocks);
    if (copies != NULL) {
        for (Py_ssize_t index = 0; index < channel_count; index++) {
            Py_XDECREF(copies[index]);
        }
        free(copies);
    }
    Py_DECREF(list);
    return result;
}

static PyMethodDef methods[] = {
    {"block_energies", block_energies, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.codec._loudness",
    .m_doc = "Filter PCM16 channels for BS.1770 loudness and sum their energy per block in native code.\n\n"
             "Public callers use codec.loudness. Input is snapshotted before the filter releases the GIL.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__loudness(void)
{
    return PyModuleDef_Init(&module_definition);
}
