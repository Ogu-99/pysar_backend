#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "neaacdec.h"

#define AAC_FRAME_SAMPLES 1024

typedef enum {
    DECODED,
    OUT_OF_MEMORY,
    DECODER_ERROR,
    STALLED,
    FORMAT_CHANGED,
} Outcome;

typedef struct {
    int16_t *samples;
    size_t count;
    size_t capacity;
    unsigned long sample_rate;
    unsigned char channels;
    Py_ssize_t frames;
    unsigned char error;
} Decoded;

static int reserve(Decoded *decoded, size_t needed)
{
    if (needed <= decoded->capacity) {
        return 1;
    }
    size_t capacity = decoded->capacity ? decoded->capacity : needed;
    while (capacity < needed) {
        capacity = capacity > SIZE_MAX / 2 / sizeof(int16_t) ? needed : capacity * 2;
    }
    int16_t *grown = realloc(decoded->samples, capacity * sizeof(int16_t));
    if (grown == NULL) {
        return 0;
    }
    decoded->samples = grown;
    decoded->capacity = capacity;
    return 1;
}

static int append(Decoded *decoded, const int16_t *samples, size_t count)
{
    if (count > SIZE_MAX / sizeof(int16_t) - decoded->count || !reserve(decoded, decoded->count + count)) {
        return 0;
    }
    memcpy(decoded->samples + decoded->count, samples, count * sizeof(int16_t));
    decoded->count += count;
    return 1;
}

// FAAD2 makes a mono element stereo when it first meets parametric stereo, which may start after the first frame.
// The frames before it play the same on both sides.
static int upmix_to_stereo(Decoded *decoded)
{
    if (decoded->count > SIZE_MAX / 2 / sizeof(int16_t) || !reserve(decoded, decoded->count * 2)) {
        return 0;
    }
    for (size_t i = decoded->count; i-- > 0;) {
        decoded->samples[2 * i] = decoded->samples[i];
        decoded->samples[2 * i + 1] = decoded->samples[i];
    }
    decoded->count *= 2;
    decoded->channels = 2;
    return 1;
}

// The samples of one frame. FAAD2 drops the first frame's by reporting none, but still writes them. The other frames
// tell their own count.
static size_t frame_samples(const NeAACDecFrameInfo *info, Py_ssize_t frame)
{
    if (frame > 0 || info->samples != 0) {
        return info->samples;
    }
    // Upsampling SBR doubles the samples of a frame.
    int doubled = info->sbr == SBR_UPSAMPLED || info->sbr == NO_SBR_UPSAMPLED;
    return (size_t)AAC_FRAME_SAMPLES * (doubled ? 2 : 1) * info->channels;
}

static Outcome decode_frames(NeAACDecHandle decoder, unsigned char *data, size_t size, size_t position,
                             Py_ssize_t max_frames, Decoded *decoded)
{
    while (position < size && (max_frames == 0 || decoded->frames < max_frames)) {
        NeAACDecFrameInfo info;
        int16_t *samples = NeAACDecDecode(decoder, &info, data + position, (unsigned long)(size - position));
        if (info.error) {
            decoded->error = info.error;
            return DECODER_ERROR;
        }
        if (info.bytesconsumed == 0 || samples == NULL) {
            return STALLED;
        }
        position += info.bytesconsumed;
        if (decoded->frames == 0) {
            decoded->sample_rate = info.samplerate;
            decoded->channels = info.channels;
        } else if (info.samplerate != decoded->sample_rate) {
            return FORMAT_CHANGED;
        } else if (info.ps && info.channels == 2 && decoded->channels == 1) {
            if (!upmix_to_stereo(decoded)) {
                return OUT_OF_MEMORY;
            }
        } else if (info.channels != decoded->channels) {
            return FORMAT_CHANGED;
        }
        if (!append(decoded, samples, frame_samples(&info, decoded->frames))) {
            return OUT_OF_MEMORY;
        }
        decoded->frames++;
    }
    return DECODED;
}

static NeAACDecHandle open_decoder(void)
{
    NeAACDecHandle decoder = NeAACDecOpen();
    if (decoder == NULL) {
        return NULL;
    }
    NeAACDecConfigurationPtr config = NeAACDecGetCurrentConfiguration(decoder);
    config->defObjectType = LC;
    config->outputFormat = FAAD_FMT_16BIT;
    config->downMatrix = 0;
    // Without SBR in the stream, FAAD2 would still play streams of 24 kHz or less at twice their rate.
    config->dontUpSampleImplicitSBR = 1;
    NeAACDecSetConfiguration(decoder, config);
    return decoder;
}

// Why the frame after the decoded ones failed, or None when every frame decoded.
static PyObject *problem(Outcome outcome, const Decoded *decoded)
{
    switch (outcome) {
    case DECODER_ERROR:
        return PyUnicode_FromFormat("is damaged: %s", NeAACDecGetErrorMessage(decoded->error));
    case STALLED:
        return PyUnicode_FromString("is incomplete");
    case FORMAT_CHANGED:
        return PyUnicode_FromString("changes the sample rate or channel count");
    case DECODED:
    case OUT_OF_MEMORY:
        break;
    }
    Py_RETURN_NONE;
}

static PyObject *decode(PyObject *module, PyObject *args)
{
    (void)module;
    Py_buffer data;
    Py_ssize_t max_frames;
    if (!PyArg_ParseTuple(args, "y*n:decode", &data, &max_frames)) {
        return NULL;
    }
    PyObject *result = NULL;
    NeAACDecHandle decoder = NULL;
    Decoded decoded = {0};
    unsigned char *copy = NULL;
    if (max_frames < 0) {
        PyErr_Format(PyExc_ValueError, "max_frames must be nonnegative, got %zd", max_frames);
        goto done;
    }
    if ((unsigned long long)data.len > ULONG_MAX) {
        PyErr_Format(PyExc_ValueError, "AAC data must be at most %lu bytes, got %zd", ULONG_MAX, data.len);
        goto done;
    }
    // Copy under the GIL because Python can change a bytearray while decoding runs without it.
    copy = malloc(data.len ? (size_t)data.len : 1);
    if (copy == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    memcpy(copy, data.buf, (size_t)data.len);
    decoder = open_decoder();
    if (decoder == NULL) {
        PyErr_NoMemory();
        goto done;
    }
    unsigned long sample_rate;
    unsigned char channels;
    long start = NeAACDecInit(decoder, copy, (unsigned long)data.len, &sample_rate, &channels);
    if (start < 0) {
        PyErr_SetString(PyExc_ValueError, "AAC data has no ADTS header FAAD2 can decode");
        goto done;
    }
    Outcome outcome;
    Py_BEGIN_ALLOW_THREADS
    outcome = decode_frames(decoder, copy, (size_t)data.len, (size_t)start, max_frames, &decoded);
    Py_END_ALLOW_THREADS
    if (outcome == OUT_OF_MEMORY || decoded.count > (size_t)PY_SSIZE_T_MAX / sizeof(int16_t)) {
        PyErr_NoMemory();
        goto done;
    }
    PyObject *pcm = PyBytes_FromStringAndSize((const char *)decoded.samples,
                                              (Py_ssize_t)(decoded.count * sizeof(int16_t)));
    PyObject *failure = pcm != NULL ? problem(outcome, &decoded) : NULL;
    if (failure != NULL) {
        result = Py_BuildValue("(NkinN)", pcm, decoded.sample_rate, (int)decoded.channels, decoded.frames, failure);
    } else {
        Py_XDECREF(pcm);
    }
done:
    if (decoder != NULL) {
        NeAACDecClose(decoder);
    }
    free(decoded.samples);
    free(copy);
    PyBuffer_Release(&data);
    return result;
}

static PyMethodDef methods[] = {
    {"decode", decode, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.codec._aac",
    .m_doc = "Decode ADTS AAC with FAAD2 to interleaved signed 16-bit samples.\n\n"
             "Calls hold no shared state and can run concurrently.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__aac(void)
{
    return PyModuleDef_Init(&module_definition);
}
