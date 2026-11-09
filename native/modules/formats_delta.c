#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>

#include "modules/buffer.h"

#include "compression/delta.h"

static PyObject *encode(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer base;
    Py_buffer data;
    if (!PyArg_ParseTuple(args, "y*y*:encode", &base, &data)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *data_copy = NULL;
    uint8_t *out = NULL;
    PyObject *base_copy = snapshot_buffer(&base);
    if (base_copy == NULL) {
        goto done;
    }
    data_copy = snapshot_buffer(&data);
    if (data_copy == NULL) {
        goto done;
    }

    const uint8_t *base_bytes = (const uint8_t *)PyBytes_AsString(base_copy);
    const uint8_t *data_bytes = (const uint8_t *)PyBytes_AsString(data_copy);
    size_t out_size = 0;
    int status;
    Py_BEGIN_ALLOW_THREADS
    status = delta_encode(base_bytes, (size_t)base.len, data_bytes, (size_t)data.len, &out, &out_size);
    Py_END_ALLOW_THREADS

    if (status == DELTA_NO_MEMORY) {
        PyErr_NoMemory();
    } else if (out_size > (size_t)PY_SSIZE_T_MAX) {
        PyErr_Format(PyExc_OverflowError, "delta size %zu exceeds Python\'s bytes limit", out_size);
    } else {
        result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)out_size);
    }

done:
    free(out);
    Py_XDECREF(data_copy);
    Py_XDECREF(base_copy);
    PyBuffer_Release(&base);
    PyBuffer_Release(&data);
    return result;
}

static PyMethodDef methods[] = {
    {"encode", encode, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.formats._delta",
    .m_doc = "Find the instructions that rebuild data from a base in native code.\n\n"
             "Public callers use formats.deltas. Input is snapshotted before the encoder releases the GIL.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__delta(void)
{
    return PyModuleDef_Init(&module_definition);
}
