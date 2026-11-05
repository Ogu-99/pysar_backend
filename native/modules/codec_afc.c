#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>
#include <string.h>

#include "codec/afc.h"
#include "modules/buffer.h"

static int check_bits(int bits)
{
    if (afc_frame_size(bits) == 0) {
        PyErr_Format(PyExc_ValueError, "residual bits for AFC must be 2 or 4, got %d", bits);
        return -1;
    }

    return 0;
}

static int parse_history(long long hist1, long long hist2, AfcHistory *history)
{
    if (hist1 < INT16_MIN || hist1 > INT16_MAX || hist2 < INT16_MIN || hist2 > INT16_MAX) {
        PyErr_Format(PyExc_ValueError, "hist1=%lld and hist2=%lld must fit signed 16-bit samples", hist1, hist2);
        return -1;
    }

    history->hist1 = hist1;
    history->hist2 = hist2;
    return 0;
}

static int check_positions(const Py_buffer *data, Py_ssize_t sample_count, Py_ssize_t start_sample, int bits)
{
    if (sample_count < 0 || start_sample < 0) {
        PyErr_Format(PyExc_ValueError, "sample_count=%zd and start_sample=%zd must be nonnegative", sample_count,
                     start_sample);
        return -1;
    }

    if (sample_count > PY_SSIZE_T_MAX / (Py_ssize_t)sizeof(int16_t)) {
        PyErr_Format(PyExc_OverflowError, "sample_count %zd exceeds the PCM allocation limit", sample_count);
        return -1;
    }

    size_t needed = afc_needed_size((size_t)start_sample, (size_t)sample_count, bits);
    if (sample_count > 0 && (size_t)data->len < needed) {
        PyErr_Format(PyExc_ValueError, "decoding %zd samples from sample %zd needs %zu bytes, got %zd", sample_count,
                     start_sample, needed, data->len);
        return -1;
    }

    return 0;
}

static int16_t *copy_samples(const Py_buffer *pcm, size_t *sample_count)
{
    if (pcm->len % (Py_ssize_t)sizeof(int16_t) != 0) {
        PyErr_Format(PyExc_ValueError, "byte count for PCM must be divisible by 2, got %zd", pcm->len);
        return NULL;
    }

    *sample_count = (size_t)pcm->len / sizeof(int16_t);
    int16_t *samples = malloc(*sample_count > 0 ? (size_t)pcm->len : 1);
    if (samples == NULL) {
        PyErr_NoMemory();
        return NULL;
    }

    if (pcm->len > 0) {
        memcpy(samples, pcm->buf, (size_t)pcm->len);
    }

    return samples;
}

static PyObject *decode(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"data", "sample_count", "bits", "start_sample", "hist1", "hist2", NULL};

    Py_buffer data;
    Py_ssize_t sample_count;
    int bits = 4;
    Py_ssize_t start_sample = 0;
    long long hist1 = 0;
    long long hist2 = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*n|inLL:decode", keywords, &data, &sample_count, &bits,
                                     &start_sample, &hist1, &hist2)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = NULL;
    int16_t *samples = NULL;
    AfcHistory history;
    if (check_bits(bits) < 0 || check_positions(&data, sample_count, start_sample, bits) < 0 ||
        parse_history(hist1, hist2, &history) < 0) {
        goto done;
    }

    input = snapshot_buffer(&data);
    if (input == NULL) {
        goto done;
    }

    samples = malloc(sample_count > 0 ? (size_t)sample_count * sizeof(int16_t) : 1);
    if (samples == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    const uint8_t *bytes = (const uint8_t *)PyBytes_AsString(input);
    Py_BEGIN_ALLOW_THREADS
    afc_decode(bytes, (size_t)data.len, bits, (size_t)sample_count, (size_t)start_sample, &history, samples);
    Py_END_ALLOW_THREADS

    PyObject *pcm = PyBytes_FromStringAndSize((const char *)samples, sample_count * (Py_ssize_t)sizeof(int16_t));
    if (pcm != NULL) {
        result = Py_BuildValue("(NLL)", pcm, (long long)history.hist1, (long long)history.hist2);
    }

done:
    free(samples);
    Py_XDECREF(input);
    PyBuffer_Release(&data);
    return result;
}

static PyObject *encode(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"pcm", "bits", "hist1", "hist2", "closely", "plain_frame", NULL};

    Py_buffer pcm;
    int bits = 4;
    long long hist1 = 0;
    long long hist2 = 0;
    int closely = 0;
    Py_ssize_t plain_frame = -1;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*|iLLpn:encode", keywords, &pcm, &bits, &hist1, &hist2, &closely,
                                     &plain_frame)) {
        return NULL;
    }

    PyObject *result = NULL;
    int16_t *samples = NULL;
    uint8_t *encoded = NULL;
    AfcHistory history;
    size_t sample_count;
    if (check_bits(bits) < 0 || parse_history(hist1, hist2, &history) < 0) {
        goto done;
    }

    samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    size_t size = afc_encoded_size(sample_count, bits);
    encoded = malloc(size > 0 ? size : 1);
    if (encoded == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    size_t plain = plain_frame < 0 ? AFC_NO_PLAIN_FRAME : (size_t)plain_frame;
    Py_BEGIN_ALLOW_THREADS
    afc_encode(samples, sample_count, bits, &history, closely != 0, plain, encoded);
    Py_END_ALLOW_THREADS

    PyObject *frames = PyBytes_FromStringAndSize((const char *)encoded, (Py_ssize_t)size);
    if (frames != NULL) {
        result = Py_BuildValue("(NLL)", frames, (long long)history.hist1, (long long)history.hist2);
    }

done:
    free(encoded);
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyMethodDef methods[] = {
    {"decode", (PyCFunction)(void (*)(void))decode, METH_VARARGS | METH_KEYWORDS, NULL},
    {"encode", (PyCFunction)(void (*)(void))encode, METH_VARARGS | METH_KEYWORDS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.codec._afc",
    .m_doc = "Convert JAudio AFC samples.\n\n"
             "The Python afc module supplies container adapters. Native calls copy inputs before releasing the GIL.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__afc(void)
{
    return PyModuleDef_Init(&module_definition);
}
