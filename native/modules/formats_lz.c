#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>

#include "modules/buffer.h"

#include "compression/lz.h"

static void raise_status(int status, Py_ssize_t input_size)
{
    switch (status) {
        case LZ_NO_MEMORY:
            PyErr_NoMemory();
            break;
        case LZ_NOT_LZ:
            PyErr_Format(PyExc_ValueError, "input of %zd bytes has no LZ10 or LZ11 header", input_size);
            break;
        case LZ_BAD_DISTANCE:
            PyErr_Format(PyExc_ValueError, "back-reference precedes the start of the LZ output (%zd input bytes)",
                         input_size);
            break;
        case LZ_TOO_LARGE:
            PyErr_SetString(PyExc_OverflowError,
                            "output size for LZ10/LZ11 exceeds the 4 GiB format limit or addressable memory");
            break;
        case LZ_OUTPUT_TOO_SMALL:
            PyErr_Format(PyExc_ValueError, "output buffer is shorter than the declared LZ output (%zd input bytes)",
                         input_size);
            break;
        case LZ_TRUNCATED:
            PyErr_Format(PyExc_ValueError, "compressed LZ input ends before the stream is complete (%zd bytes)",
                         input_size);
            break;
        default:
            PyErr_Format(PyExc_RuntimeError, "unexpected LZ codec status %d", status);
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
    int kind;
    size_t length;
    size_t header_size;
    int status = lz_header(bytes, (size_t)data.len, &kind, &length, &header_size);
    if (status != LZ_OK) {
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
    status = lz_decompress(bytes, (size_t)data.len, out, length);
    Py_END_ALLOW_THREADS

    if (status != LZ_OK) {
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
    if (!PyArg_ParseTuple(args, "y*:compress", &data)) {
        return NULL;
    }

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
    status = lz11_compress(bytes, (size_t)data.len, &out, &out_size);
    Py_END_ALLOW_THREADS

    PyObject *result = NULL;
    if (status != LZ_OK) {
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
    .m_name = "pysar_core.formats._lz",
    .m_doc = "Compress and decompress LZ data in native code.\n\n"
             "Public callers use formats.lz. Input is snapshotted before the codec releases the GIL.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__lz(void)
{
    return PyModuleDef_Init(&module_definition);
}
