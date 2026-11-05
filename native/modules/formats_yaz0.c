#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>

#include "modules/buffer.h"

#include "compression/yaz0.h"

static void raise_status(int status, Py_ssize_t input_size)
{
    switch (status) {
        case YAZ0_NO_MEMORY:
            PyErr_NoMemory();
            break;
        case YAZ0_NOT_YAZ0:
            PyErr_Format(PyExc_ValueError, "input of %zd bytes has no Yaz0 header", input_size);
            break;
        case YAZ0_BAD_DISTANCE:
            PyErr_Format(PyExc_ValueError, "back-reference precedes the start of the Yaz0 output (%zd input bytes)",
                         input_size);
            break;
        case YAZ0_TOO_LARGE:
            PyErr_SetString(PyExc_OverflowError,
                            "output size for Yaz0 exceeds the 4 GiB format limit or addressable memory");
            break;
        case YAZ0_BAD_LEVEL:
            PyErr_Format(PyExc_ValueError, "compression level must be between %d and %d", YAZ0_MIN_LEVEL,
                         YAZ0_MAX_LEVEL);
            break;
        case YAZ0_OUTPUT_TOO_SMALL:
            PyErr_Format(PyExc_ValueError, "output buffer is shorter than the declared Yaz0 output (%zd input bytes)",
                         input_size);
            break;
        case YAZ0_TRUNCATED:
            PyErr_Format(PyExc_ValueError, "compressed Yaz0 input ends before the stream is complete (%zd bytes)",
                         input_size);
            break;
        default:
            PyErr_Format(PyExc_RuntimeError, "unexpected Yaz0 codec status %d", status);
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
    PyObject *input = snapshot_buffer(&data);
    if (input == NULL) {
        PyBuffer_Release(&data);
        return NULL;
    }

    const uint8_t *bytes = (const uint8_t *)PyBytes_AsString(input);
    uint8_t *out = NULL;
    size_t length;
    int status = yaz0_header(bytes, (size_t)data.len, &length);
    if (status != YAZ0_OK) {
        raise_status(status, data.len);
        goto done;
    }

    if (length > (size_t)PY_SSIZE_T_MAX) {
        PyErr_Format(PyExc_OverflowError, "decompressed size %zu exceeds Python\'s bytes limit", length);
        goto done;
    }

    out = malloc(length > 0 ? length : 1);
    if (out == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    status = yaz0_decompress(bytes, (size_t)data.len, out, length);
    Py_END_ALLOW_THREADS

    if (status != YAZ0_OK) {
        raise_status(status, data.len);
        goto done;
    }

    result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)length);

done:
    free(out);
    Py_DECREF(input);
    PyBuffer_Release(&data);
    return result;
}

static PyObject *compress(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer data;
    int level;
    if (!PyArg_ParseTuple(args, "y*i:compress", &data, &level)) {
        // Out-of-range levels remain ValueError even when they exceed a C int.
        if (PyErr_ExceptionMatches(PyExc_OverflowError)) {
            PyErr_Format(PyExc_ValueError, "compression level must be %d-%d, got %R", YAZ0_MIN_LEVEL, YAZ0_MAX_LEVEL,
                         PyTuple_GetItem(args, 1));
        }
        return NULL;
    }

    if (level < YAZ0_MIN_LEVEL || level > YAZ0_MAX_LEVEL) {
        PyErr_Format(PyExc_ValueError, "compression level must be %d-%d, got %d", YAZ0_MIN_LEVEL, YAZ0_MAX_LEVEL,
                     level);
        PyBuffer_Release(&data);
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = snapshot_buffer(&data);
    if (input == NULL) {
        PyBuffer_Release(&data);
        return NULL;
    }

    const uint8_t *bytes = (const uint8_t *)PyBytes_AsString(input);
    uint8_t *out = NULL;
    size_t out_size = 0;
    int status;
    Py_BEGIN_ALLOW_THREADS
    status = yaz0_compress(bytes, (size_t)data.len, level, &out, &out_size);
    Py_END_ALLOW_THREADS

    if (status != YAZ0_OK) {
        raise_status(status, data.len);
    } else if (out_size > (size_t)PY_SSIZE_T_MAX) {
        PyErr_Format(PyExc_OverflowError, "compressed size %zu exceeds Python\'s bytes limit", out_size);
    } else {
        result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)out_size);
    }

    free(out);
    Py_DECREF(input);
    PyBuffer_Release(&data);
    return result;
}

static PyMethodDef methods[] = {
    {"decompress", decompress, METH_VARARGS, NULL},
    {"compress", compress, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.formats._yaz0",
    .m_doc = "Compress and decompress Yaz0 data in native code.\n\n"
             "Public callers use formats.yaz0. Input is snapshotted before the codec releases the GIL.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__yaz0(void)
{
    return PyModuleDef_Init(&module_definition);
}
