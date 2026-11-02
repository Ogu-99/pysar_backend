// Stateful Opus packets, with independent streams allowed to run without the GIL.

#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <stdlib.h>
#include <string.h>

#include "opus.h"

#define ENCODER_NAME "pysar_core.codec._opus.encoder"
#define DECODER_NAME "pysar_core.codec._opus.decoder"
// A 120 ms packet can hold at most 48 frames of 1275 bytes, plus framing.
#define MAX_PACKET_BYTES 65535

typedef struct {
    OpusEncoder *opus;
    int rate;
    int channels;
    int busy;
} Encoder;

typedef struct {
    OpusDecoder *opus;
    int rate;
    int channels;
    int busy;
} Decoder;

static int check_format(int rate, int channels)
{
    if (rate != 8000 && rate != 12000 && rate != 16000 && rate != 24000 && rate != 48000) {
        PyErr_Format(PyExc_ValueError,
                     "Opus needs a sample rate of 8000, 12000, 16000, 24000 or 48000, not %d", rate);
        return -1;
    }
    if (channels != 1 && channels != 2) {
        PyErr_Format(PyExc_ValueError, "Opus packets need one or two channels, not %d", channels);
        return -1;
    }
    return 0;
}

static void opus_error(int code)
{
    if (code == OPUS_ALLOC_FAIL) {
        PyErr_NoMemory();
    } else {
        PyErr_Format(PyExc_ValueError, "Opus: %s", opus_strerror(code));
    }
}

static void destroy_encoder(PyObject *capsule)
{
    Encoder *encoder = PyCapsule_GetPointer(capsule, ENCODER_NAME);
    if (encoder != NULL) {
        opus_encoder_destroy(encoder->opus);
        free(encoder);
    }
}

static void destroy_decoder(PyObject *capsule)
{
    Decoder *decoder = PyCapsule_GetPointer(capsule, DECODER_NAME);
    if (decoder != NULL) {
        opus_decoder_destroy(decoder->opus);
        free(decoder);
    }
}

static PyObject *create_encoder(PyObject *module, PyObject *args)
{
    (void)module;
    int rate, channels, bitrate;
    if (!PyArg_ParseTuple(args, "iii:encoder", &rate, &channels, &bitrate)) {
        return NULL;
    }
    if (check_format(rate, channels) < 0) {
        return NULL;
    }
    if (bitrate < 500 || bitrate > 512000) {
        PyErr_SetString(PyExc_ValueError, "Opus bitrate must be between 500 and 512000 bits per second");
        return NULL;
    }
    Encoder *encoder = calloc(1, sizeof(*encoder));
    if (encoder == NULL) {
        return PyErr_NoMemory();
    }
    int code;
    int lookahead = 0;
    Py_BEGIN_ALLOW_THREADS
    encoder->opus = opus_encoder_create(rate, channels, OPUS_APPLICATION_AUDIO, &code);
    if (encoder->opus != NULL && code == OPUS_OK) {
        code = opus_encoder_ctl(encoder->opus, OPUS_SET_BITRATE(bitrate));
        if (code == OPUS_OK) {
            code = opus_encoder_ctl(encoder->opus, OPUS_GET_LOOKAHEAD(&lookahead));
        }
    }
    Py_END_ALLOW_THREADS
    if (encoder->opus == NULL || code != OPUS_OK) {
        opus_encoder_destroy(encoder->opus);
        free(encoder);
        opus_error(code);
        return NULL;
    }
    encoder->rate = rate;
    encoder->channels = channels;
    PyObject *capsule = PyCapsule_New(encoder, ENCODER_NAME, destroy_encoder);
    if (capsule == NULL) {
        opus_encoder_destroy(encoder->opus);
        free(encoder);
        return NULL;
    }
    return Py_BuildValue("(Ni)", capsule, lookahead);
}

static PyObject *create_decoder(PyObject *module, PyObject *args)
{
    (void)module;
    int rate, channels;
    if (!PyArg_ParseTuple(args, "ii:decoder", &rate, &channels)) {
        return NULL;
    }
    if (check_format(rate, channels) < 0) {
        return NULL;
    }
    Decoder *decoder = calloc(1, sizeof(*decoder));
    if (decoder == NULL) {
        return PyErr_NoMemory();
    }
    int code;
    Py_BEGIN_ALLOW_THREADS
    decoder->opus = opus_decoder_create(rate, channels, &code);
    Py_END_ALLOW_THREADS
    if (decoder->opus == NULL || code != OPUS_OK) {
        opus_decoder_destroy(decoder->opus);
        free(decoder);
        opus_error(code);
        return NULL;
    }
    decoder->rate = rate;
    decoder->channels = channels;
    PyObject *capsule = PyCapsule_New(decoder, DECODER_NAME, destroy_decoder);
    if (capsule == NULL) {
        opus_decoder_destroy(decoder->opus);
        free(decoder);
    }
    return capsule;
}

static PyObject *encode(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule;
    Py_buffer pcm;
    if (!PyArg_ParseTuple(args, "Oy*:encode", &capsule, &pcm)) {
        return NULL;
    }
    PyObject *result = NULL;
    int entered = 0;
    opus_int16 *samples = NULL;
    unsigned char *packet = NULL;
    Encoder *encoder = PyCapsule_GetPointer(capsule, ENCODER_NAME);
    if (encoder == NULL) {
        goto done;
    }
    if (encoder->busy) {
        PyErr_SetString(PyExc_RuntimeError, "This Opus encoder is already encoding a packet");
        goto done;
    }
    encoder->busy = 1;
    entered = 1;
    Py_ssize_t frame = pcm.len / (2 * encoder->channels);
    int rate = encoder->rate;
    if (pcm.len % (2 * encoder->channels) != 0 ||
        (frame != rate / 400 && frame != rate / 200 && frame != rate / 100 && frame != rate / 50 &&
         frame != rate / 25 && frame != 3 * rate / 50)) {
        PyErr_SetString(PyExc_ValueError,
                        "PCM must contain 2.5, 5, 10, 20, 40 or 60 ms of interleaved 16-bit audio");
        goto done;
    }
    // Copy while holding the GIL: the input may be a writable or unaligned buffer.
    samples = malloc((size_t)pcm.len);
    packet = malloc(MAX_PACKET_BYTES);
    if (samples == NULL || packet == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    memcpy(samples, pcm.buf, (size_t)pcm.len);
    int size;
    opus_uint32 final_range = 0;
    Py_BEGIN_ALLOW_THREADS
    size = opus_encode(encoder->opus, samples, (int)frame, packet, MAX_PACKET_BYTES);
    if (size >= 0) {
        int code = opus_encoder_ctl(encoder->opus, OPUS_GET_FINAL_RANGE(&final_range));
        if (code != OPUS_OK) {
            size = code;
        }
    }
    Py_END_ALLOW_THREADS
    if (size < 0) {
        opus_error(size);
    } else {
        PyObject *encoded = PyBytes_FromStringAndSize((const char *)packet, size);
        if (encoded != NULL) {
            result = Py_BuildValue("(NI)", encoded, (unsigned int)final_range);
        }
    }
done:
    free(packet);
    free(samples);
    PyBuffer_Release(&pcm);
    if (entered) {
        encoder->busy = 0;
    }
    return result;
}

static PyObject *decode(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule;
    Py_buffer data;
    if (!PyArg_ParseTuple(args, "Oy*:decode", &capsule, &data)) {
        return NULL;
    }
    PyObject *result = NULL;
    int entered = 0;
    opus_int16 *samples = NULL;
    unsigned char *packet = NULL;
    Decoder *decoder = PyCapsule_GetPointer(capsule, DECODER_NAME);
    if (decoder == NULL) {
        goto done;
    }
    if (decoder->busy) {
        PyErr_SetString(PyExc_RuntimeError, "This Opus decoder is already decoding a packet");
        goto done;
    }
    decoder->busy = 1;
    entered = 1;
    if (data.len < 1 || data.len > MAX_PACKET_BYTES) {
        PyErr_SetString(PyExc_ValueError, "An Opus packet must contain 1 to 65535 bytes");
        goto done;
    }
    packet = malloc((size_t)data.len);
    if (packet == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    memcpy(packet, data.buf, (size_t)data.len);
    int frame = opus_packet_get_nb_samples(packet, (opus_int32)data.len, decoder->rate);
    if (frame < 0) {
        opus_error(frame);
        goto done;
    }
    if (frame == 0 || frame > decoder->rate * 120 / 1000) {
        PyErr_SetString(PyExc_ValueError, "An Opus packet must hold at most 120 ms of audio");
        goto done;
    }
    samples = malloc((size_t)frame * (size_t)decoder->channels * sizeof(*samples));
    if (samples == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    int count;
    Py_BEGIN_ALLOW_THREADS
    count = opus_decode(decoder->opus, packet, (opus_int32)data.len, samples, frame, 0);
    Py_END_ALLOW_THREADS
    if (count < 0) {
        opus_error(count);
    } else {
        result = PyBytes_FromStringAndSize((const char *)samples, (Py_ssize_t)count * decoder->channels * 2);
    }
done:
    free(packet);
    free(samples);
    PyBuffer_Release(&data);
    if (entered) {
        decoder->busy = 0;
    }
    return result;
}

static PyObject *packet_samples(PyObject *module, PyObject *args)
{
    (void)module;
    Py_buffer data;
    int rate;
    if (!PyArg_ParseTuple(args, "y*i:packet_samples", &data, &rate)) {
        return NULL;
    }
    PyObject *result = NULL;
    if (check_format(rate, 1) < 0) {
        goto done;
    }
    if (data.len < 1 || data.len > MAX_PACKET_BYTES) {
        PyErr_SetString(PyExc_ValueError, "An Opus packet must contain 1 to 65535 bytes");
        goto done;
    }
    int samples = opus_packet_get_nb_samples(data.buf, (opus_int32)data.len, rate);
    if (samples <= 0) {
        opus_error(samples < 0 ? samples : OPUS_INVALID_PACKET);
    } else {
        result = PyLong_FromLong(samples);
    }
done:
    PyBuffer_Release(&data);
    return result;
}

static PyMethodDef methods[] = {
    {"encoder", create_encoder, METH_VARARGS, NULL},
    {"decoder", create_decoder, METH_VARARGS, NULL},
    {"encode", encode, METH_VARARGS, NULL},
    {"decode", decode, METH_VARARGS, NULL},
    {"packet_samples", packet_samples, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.codec._opus",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__opus(void)
{
    return PyModuleDef_Init(&module_definition);
}
