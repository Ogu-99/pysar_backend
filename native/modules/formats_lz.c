#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>

#include "compression/lz.h"

static void raise_status(int status)
{
    switch (status) {
        case LZ_NO_MEMORY:
            PyErr_NoMemory();
            break;
        case LZ_NOT_LZ:
            PyErr_SetString(PyExc_ValueError, "The data isn't compressed with LZ10 or LZ11");
            break;
        case LZ_BAD_DISTANCE:
            PyErr_SetString(PyExc_ValueError, "The compressed data repeats bytes from before its start");
            break;
        case LZ_TOO_LARGE:
            PyErr_SetString(PyExc_OverflowError,
                            "LZ10 and LZ11 cannot store 4 GiB or more of uncompressed data");
            break;
        case LZ_OUTPUT_TOO_SMALL:
            PyErr_SetString(PyExc_ValueError, "The output buffer is smaller than the decompressed data");
            break;
        case LZ_TRUNCATED:
            PyErr_SetString(PyExc_ValueError, "The compressed data ends too early");
            break;
        default:
            PyErr_Format(PyExc_RuntimeError, "Unknown LZ status: %d", status);
            break;
    }
}

static PyObject *decompress(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer data;
    if (!PyArg_ParseTuple(args, "y*:decompress", &data)) {
        return NULL;
    }

    PyObject *result = NULL;
    uint8_t *out = NULL;
    int kind;
    size_t length;
    size_t header_size;
    int status = lz_header(data.buf, (size_t)data.len, &kind, &length, &header_size);
    if (status != LZ_OK) {
        raise_status(status);
        goto done;
    }

    out = malloc(length > 0 ? length : 1);
    if (out == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    status = lz_decompress(data.buf, (size_t)data.len, out, length);
    Py_END_ALLOW_THREADS

    if (status != LZ_OK) {
        raise_status(status);
        goto done;
    }

    result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)length);

done:
    free(out);
    PyBuffer_Release(&data);
    return result;
}

static PyObject *compress(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer data;
    if (!PyArg_ParseTuple(args, "y*:compress", &data)) {
        return NULL;
    }

    uint8_t *out = NULL;
    size_t out_size = 0;
    int status;

    Py_BEGIN_ALLOW_THREADS
    status = lz11_compress(data.buf, (size_t)data.len, &out, &out_size);
    Py_END_ALLOW_THREADS

    PyObject *result = NULL;
    if (status != LZ_OK) {
        raise_status(status);
    } else {
        result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)out_size);
    }

    free(out);
    PyBuffer_Release(&data);
    return result;
}

//
// Module
//

static PyMethodDef methods[] = {
    {"decompress", decompress, METH_VARARGS, NULL},
    {"compress", compress, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.formats._lz",
    .m_doc = "LZ10 and LZ11 compression for Pysar",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__lz(void)
{
    return PyModuleDef_Init(&module_definition);
}
