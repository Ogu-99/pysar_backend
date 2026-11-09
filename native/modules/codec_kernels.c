#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "codec/dsp_adpcm.h"
#include "codec/ima_adpcm.h"
#include "codec/pcm.h"
#include "codec/psg.h"
#include "codec/resample.h"
#include "modules/buffer.h"

static int check_16_bit(long long value, const char *what)
{
    if (value < INT16_MIN || value > INT16_MAX) {
        PyErr_Format(PyExc_ValueError, "%s %lld is outside the signed 16-bit range", what, value);
        return -1;
    }

    return 0;
}

static int parse_coefficients(PyObject *sequence, int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT])
{
    Py_ssize_t count = PySequence_Size(sequence);
    if (count < 0) {
        return -1;
    }

    if (count != DSP_ADPCM_COEFFICIENT_COUNT) {
        PyErr_Format(PyExc_ValueError, "expected %d DSP-ADPCM coefficients, got %zd", DSP_ADPCM_COEFFICIENT_COUNT,
                     count);
        return -1;
    }

    for (Py_ssize_t i = 0; i < count; i++) {
        PyObject *item = PySequence_GetItem(sequence, i);
        if (item == NULL) {
            return -1;
        }

        long long value = PyLong_AsLongLong(item);
        Py_DECREF(item);
        if (value == -1 && PyErr_Occurred()) {
            return -1;
        }

        if (check_16_bit(value, "coefficient") < 0) {
            return -1;
        }

        coefficients[i] = value;
    }

    return 0;
}

static int parse_history(long long hist1, long long hist2, DspAdpcmHistory *history)
{
    if (check_16_bit(hist1, "history sample") < 0 || check_16_bit(hist2, "history sample") < 0) {
        return -1;
    }

    history->hist1 = hist1;
    history->hist2 = hist2;
    return 0;
}

static int check_positions(const Py_buffer *data, Py_ssize_t sample_count, Py_ssize_t start_sample)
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

    size_t needed = dsp_adpcm_needed_size((size_t)start_sample, (size_t)sample_count);
    if (sample_count > 0 && (size_t)data->len < needed) {
        PyErr_Format(PyExc_ValueError, "decoding %zd samples from sample %zd needs %zu bytes, got %zd", sample_count,
                     start_sample, needed, data->len);
        return -1;
    }

    return 0;
}

static int check_ima_adpcm_positions(Py_ssize_t codes_size, Py_ssize_t sample_count, Py_ssize_t start_sample)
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

    size_t needed = ima_adpcm_needed_size((size_t)start_sample, (size_t)sample_count);
    if (sample_count > 0 && (size_t)codes_size < needed) {
        PyErr_Format(PyExc_ValueError, "decoding %zd samples from sample %zd needs %zu code bytes, got %zd",
                     sample_count, start_sample, needed, codes_size);
        return -1;
    }

    return 0;
}

static int parse_ima_adpcm_state(long long sample, long long index, ImaAdpcmState *state)
{
    if (check_16_bit(sample, "sample") < 0) {
        return -1;
    }

    if (index < 0 || index > IMA_ADPCM_MAX_HEADER_INDEX) {
        PyErr_Format(PyExc_ValueError, "step index %lld is outside 0 through %d", index, IMA_ADPCM_MAX_HEADER_INDEX);
        return -1;
    }

    state->sample = (int32_t)sample;
    state->index = (int32_t)index;
    return 0;
}

static int check_rates(double from_rate, double to_rate)
{
    double rates[] = {from_rate, to_rate};
    const char *names[] = {"from_rate", "to_rate"};
    for (int i = 0; i < 2; i++) {
        if (!(rates[i] > 0) || !isfinite(rates[i])) {
            PyObject *rate = PyFloat_FromDouble(rates[i]);
            if (rate != NULL) {
                PyErr_Format(PyExc_ValueError, "%s must be finite and positive, got %R", names[i], rate);
                Py_DECREF(rate);
            }
            return -1;
        }
    }

    return 0;
}

static int check_resampling(size_t sample_count, double from_rate, double to_rate, Py_ssize_t loop_start,
                            Py_ssize_t loop_end)
{
    if (check_rates(from_rate, to_rate) < 0) {
        return -1;
    }

    if (loop_start < 0 || loop_end < 0) {
        PyErr_Format(PyExc_ValueError, "loop_start=%zd and loop_end=%zd must be nonnegative", loop_start, loop_end);
        return -1;
    }

    double new_count = (double)sample_count * to_rate / from_rate;
    if (!(new_count < (double)(PY_SSIZE_T_MAX / (Py_ssize_t)sizeof(int16_t)))) {
        PyObject *count = PyFloat_FromDouble(new_count);
        if (count != NULL) {
            PyErr_Format(PyExc_ValueError, "resampled count %R exceeds the PCM allocation limit", count);
            Py_DECREF(count);
        }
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
    static char *keywords[] = {"data", "coefficients", "sample_count", "start_sample", "hist1", "hist2", NULL};

    Py_buffer data;
    PyObject *coefficient_sequence;
    Py_ssize_t sample_count;
    Py_ssize_t start_sample = 0;
    long long hist1 = 0;
    long long hist2 = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*On|nLL:decode", keywords, &data, &coefficient_sequence,
                                     &sample_count, &start_sample, &hist1, &hist2)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = NULL;
    int16_t *samples = NULL;
    int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT];
    DspAdpcmHistory history;
    if (check_positions(&data, sample_count, start_sample) < 0 ||
        parse_coefficients(coefficient_sequence, coefficients) < 0 || parse_history(hist1, hist2, &history) < 0) {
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
    dsp_adpcm_decode(bytes, (size_t)data.len, coefficients, (size_t)sample_count, (size_t)start_sample, &history,
                     samples);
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
    static char *keywords[] = {"pcm", "coefficients", "hist1", "hist2", "closely", NULL};

    Py_buffer pcm;
    PyObject *coefficient_sequence;
    long long hist1 = 0;
    long long hist2 = 0;
    int closely = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*O|LLp:encode", keywords, &pcm, &coefficient_sequence, &hist1,
                                     &hist2, &closely)) {
        return NULL;
    }

    PyObject *result = NULL;
    int16_t *samples = NULL;
    uint8_t *encoded = NULL;
    int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT];
    DspAdpcmHistory history;
    size_t sample_count;

    if (parse_coefficients(coefficient_sequence, coefficients) < 0 || parse_history(hist1, hist2, &history) < 0) {
        goto done;
    }

    samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    size_t size = dsp_adpcm_encoded_size(sample_count);
    encoded = malloc(size > 0 ? size : 1);
    if (encoded == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    if (closely) {
        dsp_adpcm_encode_closely(samples, sample_count, coefficients, &history, encoded);
    } else {
        dsp_adpcm_encode(samples, sample_count, coefficients, &history, encoded);
    }
    Py_END_ALLOW_THREADS

    result = PyBytes_FromStringAndSize((const char *)encoded, (Py_ssize_t)size);

done:
    free(encoded);
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyObject *calculate_coefficients(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer pcm;
    if (!PyArg_ParseTuple(args, "y*:calculate_coefficients", &pcm)) {
        return NULL;
    }

    PyObject *result = NULL;
    int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT];
    size_t sample_count;
    int status;

    int16_t *samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    status = dsp_adpcm_calculate_coefficients(samples, sample_count, coefficients);
    Py_END_ALLOW_THREADS

    if (status < 0) {
        PyErr_NoMemory();
        goto done;
    }

    result = PyList_New(DSP_ADPCM_COEFFICIENT_COUNT);
    for (Py_ssize_t i = 0; result != NULL && i < DSP_ADPCM_COEFFICIENT_COUNT; i++) {
        PyObject *value = PyLong_FromLongLong(coefficients[i]);
        if (value == NULL) {
            Py_CLEAR(result);
            break;
        }

        PyList_SetItem(result, i, value);
    }

done:
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

#define PCM24_SIZE 3
#define PCM32_SIZE 4
typedef enum { FLOAT32, FLOAT64, WIDE } SampleKind;

static PyObject *to_pcm16(Py_buffer *data, Py_ssize_t sample_size, int dither, SampleKind kind)
{
    PyObject *result = NULL;
    PyObject *input = NULL;
    int16_t *samples = NULL;

    if (data->len % sample_size != 0) {
        PyErr_Format(PyExc_ValueError, "data byte count %zd must be divisible by sample_size %zd", data->len,
                     sample_size);
        goto done;
    }

    input = snapshot_buffer(data);
    if (input == NULL) {
        goto done;
    }

    size_t count = (size_t)(data->len / sample_size);
    samples = malloc(count > 0 ? count * sizeof(int16_t) : 1);
    if (samples == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    PcmDither noise;
    pcm_dither_start(&noise);
    PcmDither *source = dither ? &noise : NULL;
    const uint8_t *bytes = (const uint8_t *)PyBytes_AsString(input);
    Py_BEGIN_ALLOW_THREADS
    if (kind == FLOAT32) {
        pcm_from_float32(bytes, count, source, samples);
    } else if (kind == FLOAT64) {
        pcm_from_float64(bytes, count, source, samples);
    } else {
        pcm_from_wide(bytes, count, (size_t)sample_size, source, samples);
    }
    Py_END_ALLOW_THREADS

    result = PyBytes_FromStringAndSize((const char *)samples, (Py_ssize_t)(count * sizeof(int16_t)));

done:
    free(samples);
    Py_XDECREF(input);
    PyBuffer_Release(data);
    return result;
}

static PyObject *float_to_pcm16(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"data", "sample_size", "dither", NULL};

    Py_buffer data;
    Py_ssize_t sample_size;
    int dither = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*n|p:float_to_pcm16", keywords, &data, &sample_size, &dither)) {
        return NULL;
    }

    if (sample_size != sizeof(float) && sample_size != sizeof(double)) {
        PyErr_Format(PyExc_ValueError, "floating-point sample_size must be 4 or 8 bytes, got %zd", sample_size);
        PyBuffer_Release(&data);
        return NULL;
    }

    return to_pcm16(&data, sample_size, dither, sample_size == sizeof(float) ? FLOAT32 : FLOAT64);
}

static PyObject *wide_to_pcm16(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"data", "sample_size", "dither", NULL};

    Py_buffer data;
    Py_ssize_t sample_size;
    int dither = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*n|p:wide_to_pcm16", keywords, &data, &sample_size, &dither)) {
        return NULL;
    }

    if (sample_size != PCM24_SIZE && sample_size != PCM32_SIZE) {
        PyErr_Format(PyExc_ValueError, "wide PCM sample_size must be 3 or 4 bytes, got %zd", sample_size);
        PyBuffer_Release(&data);
        return NULL;
    }

    return to_pcm16(&data, sample_size, dither, WIDE);
}

static PyObject *resample_pcm(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;

    static char *keywords[] = {"pcm", "from_rate", "to_rate", "loop_start", "loop_end", NULL};
    Py_buffer pcm;
    double from_rate;
    double to_rate;
    Py_ssize_t loop_start = 0;
    Py_ssize_t loop_end = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*dd|nn:resample", keywords, &pcm, &from_rate, &to_rate,
                                     &loop_start, &loop_end)) {
        return NULL;
    }

    PyObject *result = NULL;
    int16_t *samples = NULL;
    int16_t *resampled = NULL;
    size_t sample_count;
    int status;

    samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL || check_resampling(sample_count, from_rate, to_rate, loop_start, loop_end) < 0) {
        goto done;
    }

    size_t new_count = resample_count(sample_count, from_rate, to_rate);
    resampled = malloc(new_count > 0 ? new_count * sizeof(int16_t) : 1);
    if (resampled == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    status = resample(samples, sample_count, from_rate, to_rate, (size_t)loop_start, (size_t)loop_end, resampled);
    Py_END_ALLOW_THREADS

    if (status < 0) {
        PyErr_NoMemory();
        goto done;
    }

    result = PyBytes_FromStringAndSize((const char *)resampled, (Py_ssize_t)(new_count * sizeof(int16_t)));

done:
    free(resampled);
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyObject *resample_float_frames(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;

    static char *keywords[] = {"frames", "channel_count", "from_rate", "to_rate", "loop_start", "loop_end", NULL};
    Py_buffer frames;
    Py_ssize_t channel_count;
    double from_rate;
    double to_rate;
    Py_ssize_t loop_start = 0;
    Py_ssize_t loop_end = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*ndd|nn:resample_floats", keywords, &frames, &channel_count,
                                     &from_rate, &to_rate, &loop_start, &loop_end)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = NULL;
    if (channel_count < 1 || channel_count > PY_SSIZE_T_MAX / (Py_ssize_t)sizeof(double)) {
        PyErr_Format(PyExc_ValueError, "channel_count must be positive, got %zd", channel_count);
        goto done;
    }

    size_t frame_size = (size_t)channel_count * sizeof(float);
    if ((size_t)frames.len % frame_size != 0) {
        PyErr_Format(PyExc_ValueError, "byte count for float frames %zd must be divisible by frame size %zu",
                     frames.len, frame_size);
        goto done;
    }

    size_t count = (size_t)frames.len / frame_size;
    if (check_resampling(count, from_rate, to_rate, loop_start, loop_end) < 0) {
        goto done;
    }

    size_t new_count = resample_count(count, from_rate, to_rate);
    if (new_count > (size_t)PY_SSIZE_T_MAX / frame_size) {
        PyErr_Format(PyExc_ValueError, "resampled frame count %zu exceeds the limit for %zu-byte frames", new_count,
                     frame_size);
        goto done;
    }

    input = snapshot_buffer(&frames);
    if (input == NULL) {
        goto done;
    }

    result = PyBytes_FromStringAndSize(NULL, (Py_ssize_t)(new_count * frame_size));
    if (result == NULL) {
        goto done;
    }

    const float *samples = (const float *)PyBytes_AsString(input);
    float *out = (float *)PyBytes_AsString(result);
    int status;
    Py_BEGIN_ALLOW_THREADS
    status = resample_floats(samples, count, (size_t)channel_count, from_rate, to_rate, (size_t)loop_start,
                             (size_t)loop_end, out);
    Py_END_ALLOW_THREADS

    if (status < 0) {
        Py_CLEAR(result);
        PyErr_NoMemory();
    }

done:
    Py_XDECREF(input);
    PyBuffer_Release(&frames);
    return result;
}

static PyObject *limit_float32(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer data;
    double ceiling;
    if (!PyArg_ParseTuple(args, "y*d:limit_float32", &data, &ceiling)) {
        return NULL;
    }

    PyObject *result = NULL;
    if (!(ceiling > 0) || !isfinite(ceiling)) {
        PyObject *value = PyFloat_FromDouble(ceiling);
        if (value != NULL) {
            PyErr_Format(PyExc_ValueError, "ceiling must be finite and positive, got %R", value);
            Py_DECREF(value);
        }
        goto done;
    }

    if (data.len % (Py_ssize_t)sizeof(float) != 0) {
        PyErr_Format(PyExc_ValueError, "byte count for float samples must be divisible by 4, got %zd", data.len);
        goto done;
    }

    result = PyBytes_FromStringAndSize(data.buf, data.len);
    if (result == NULL) {
        goto done;
    }

    float *samples = (float *)PyBytes_AsString(result);
    size_t count = (size_t)data.len / sizeof(float);
    Py_BEGIN_ALLOW_THREADS
    pcm_limit_float32(samples, count, ceiling);
    Py_END_ALLOW_THREADS

done:
    PyBuffer_Release(&data);
    return result;
}

static PyObject *mix_down(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"pcm", "channel_count", NULL};

    Py_buffer pcm;
    Py_ssize_t channel_count;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*n:mix_down", keywords, &pcm, &channel_count)) {
        return NULL;
    }

    PyObject *result = NULL;
    int16_t *samples = NULL;
    int16_t *mixed = NULL;
    size_t sample_count;

    if (channel_count < 1) {
        PyErr_Format(PyExc_ValueError, "channel_count must be positive, got %zd", channel_count);
        goto done;
    }

    samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    if (sample_count % (size_t)channel_count != 0) {
        PyErr_Format(PyExc_ValueError, "sample count %zu must be divisible by channel_count %zd", sample_count,
                     channel_count);
        goto done;
    }

    size_t frame_count = sample_count / (size_t)channel_count;
    mixed = malloc(frame_count > 0 ? frame_count * sizeof(int16_t) : 1);
    if (mixed == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    pcm_mix_down(samples, frame_count, (size_t)channel_count, mixed);
    Py_END_ALLOW_THREADS

    result = PyBytes_FromStringAndSize((const char *)mixed, (Py_ssize_t)(frame_count * sizeof(int16_t)));

done:
    free(mixed);
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyObject *decode_ima_adpcm_from(const uint8_t *codes, size_t codes_size, Py_ssize_t sample_count,
                                       Py_ssize_t start_sample, ImaAdpcmState *state)
{
    int16_t *samples = malloc(sample_count > 0 ? (size_t)sample_count * sizeof(int16_t) : 1);
    if (samples == NULL) {
        return PyErr_NoMemory();
    }

    Py_BEGIN_ALLOW_THREADS
    ima_adpcm_decode(codes, codes_size, (size_t)sample_count, (size_t)start_sample, state, samples);
    Py_END_ALLOW_THREADS

    PyObject *result = NULL;
    PyObject *pcm = PyBytes_FromStringAndSize((const char *)samples, sample_count * (Py_ssize_t)sizeof(int16_t));
    if (pcm != NULL) {
        result = Py_BuildValue("(Nii)", pcm, (int)state->sample, (int)state->index);
    }

    free(samples);
    return result;
}

static PyObject *decode_ima_adpcm(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"data", "sample_count", NULL};

    Py_buffer data;
    Py_ssize_t sample_count;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*n:decode_ima_adpcm", keywords, &data, &sample_count)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = NULL;
    if (data.len < IMA_ADPCM_HEADER_SIZE) {
        PyErr_Format(PyExc_ValueError, "expected at least %d bytes for the IMA-ADPCM header, got %zd",
                     IMA_ADPCM_HEADER_SIZE, data.len);
        goto done;
    }

    Py_ssize_t codes_size = data.len - IMA_ADPCM_HEADER_SIZE;
    if (check_ima_adpcm_positions(codes_size, sample_count, 0) < 0) {
        goto done;
    }

    input = snapshot_buffer(&data);
    if (input == NULL) {
        goto done;
    }

    const uint8_t *bytes = (const uint8_t *)PyBytes_AsString(input);
    ImaAdpcmState state;
    ima_adpcm_read_header(bytes, &state);
    result = decode_ima_adpcm_from(bytes + IMA_ADPCM_HEADER_SIZE, (size_t)codes_size, sample_count, 0, &state);

done:
    Py_XDECREF(input);
    PyBuffer_Release(&data);
    return result;
}

static PyObject *decode_ima_adpcm_codes(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"codes", "sample_count", "sample", "index", "start_sample", NULL};

    Py_buffer codes;
    Py_ssize_t sample_count;
    long long sample;
    long long index;
    Py_ssize_t start_sample = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*nLL|n:decode_ima_adpcm_codes", keywords, &codes, &sample_count,
                                     &sample, &index, &start_sample)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = NULL;
    ImaAdpcmState state;
    if (check_ima_adpcm_positions(codes.len, sample_count, start_sample) < 0 ||
        parse_ima_adpcm_state(sample, index, &state) < 0) {
        goto done;
    }

    input = snapshot_buffer(&codes);
    if (input == NULL) {
        goto done;
    }

    result = decode_ima_adpcm_from((const uint8_t *)PyBytes_AsString(input), (size_t)codes.len, sample_count,
                                   start_sample, &state);

done:
    Py_XDECREF(input);
    PyBuffer_Release(&codes);
    return result;
}

static PyObject *encode_ima_adpcm(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"pcm", "block_samples", "closely", NULL};

    Py_buffer pcm;
    Py_ssize_t block_samples = 0;
    int closely = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "y*|np:encode_ima_adpcm", keywords, &pcm, &block_samples,
                                     &closely)) {
        return NULL;
    }

    PyObject *result = NULL;
    int16_t *samples = NULL;
    uint8_t *encoded = NULL;
    size_t sample_count;
    int status;
    if (block_samples < 0) {
        PyErr_Format(PyExc_ValueError, "block_samples must be nonnegative, got %zd", block_samples);
        goto done;
    }

    samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    size_t size = ima_adpcm_blocks_size(sample_count, (size_t)block_samples);
    if (size > (size_t)PY_SSIZE_T_MAX) {
        PyErr_Format(PyExc_OverflowError, "encoded IMA-ADPCM size %zu exceeds the allocation limit", size);
        goto done;
    }

    encoded = malloc(size > 0 ? size : 1);
    if (encoded == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    status = ima_adpcm_encode_blocks(samples, sample_count, (size_t)block_samples, closely, encoded);
    Py_END_ALLOW_THREADS

    if (status < 0) {
        PyErr_NoMemory();
        goto done;
    }

    result = PyBytes_FromStringAndSize((const char *)encoded, (Py_ssize_t)size);

done:
    free(encoded);
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyObject *scale_pcm16(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer pcm;
    long long numerator;
    long long denominator;
    if (!PyArg_ParseTuple(args, "y*LL:scale_pcm16", &pcm, &numerator, &denominator)) {
        return NULL;
    }

    PyObject *result = NULL;
    int16_t *samples = NULL;
    size_t sample_count;

    if (numerator < 0 || denominator <= 0 || numerator > INT32_MAX || denominator > INT32_MAX) {
        PyErr_Format(PyExc_ValueError,
                     "scale fraction %lld/%lld requires a nonnegative 32-bit numerator and positive 32-bit denominator",
                     numerator, denominator);
        goto done;
    }

    samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    pcm_scale(samples, sample_count, numerator, denominator, samples);
    Py_END_ALLOW_THREADS

    result = PyBytes_FromStringAndSize((const char *)samples, (Py_ssize_t)(sample_count * sizeof(int16_t)));

done:
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyObject *pcm16_to_pcm8(PyObject *module, PyObject *args)
{
    (void)module;

    Py_buffer pcm;
    if (!PyArg_ParseTuple(args, "y*:pcm16_to_pcm8", &pcm)) {
        return NULL;
    }

    PyObject *result = NULL;
    uint8_t *converted = NULL;
    size_t sample_count;
    int16_t *samples = copy_samples(&pcm, &sample_count);
    if (samples == NULL) {
        goto done;
    }

    converted = malloc(sample_count > 0 ? sample_count : 1);
    if (converted == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    Py_BEGIN_ALLOW_THREADS
    pcm_to_8_bit(samples, sample_count, converted);
    Py_END_ALLOW_THREADS

    result = PyBytes_FromStringAndSize((const char *)converted, (Py_ssize_t)sample_count);

done:
    free(converted);
    free(samples);
    PyBuffer_Release(&pcm);
    return result;
}

static PyObject *noise(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"sample_count", NULL};

    Py_ssize_t sample_count;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "n:psg_noise", keywords, &sample_count)) {
        return NULL;
    }

    if (sample_count < 0 || sample_count > PY_SSIZE_T_MAX / (Py_ssize_t)sizeof(int16_t)) {
        PyErr_Format(PyExc_ValueError, "noise sample_count %zd is outside 0 through %zd", sample_count,
                     PY_SSIZE_T_MAX / (Py_ssize_t)sizeof(int16_t));
        return NULL;
    }

    int16_t *samples = malloc(sample_count > 0 ? (size_t)sample_count * sizeof(int16_t) : 1);
    if (samples == NULL) {
        return PyErr_NoMemory();
    }

    Py_BEGIN_ALLOW_THREADS
    psg_noise((size_t)sample_count, samples);
    Py_END_ALLOW_THREADS

    PyObject *result = PyBytes_FromStringAndSize((const char *)samples, sample_count * (Py_ssize_t)sizeof(int16_t));
    free(samples);
    return result;
}

#define STREAM_CAPSULE_NAME "pysar_core.codec._kernels.ResampleStream"

typedef struct {
    ResampleStream *stream;
    size_t channel_count;
    int busy;
} Stream;

static void free_stream(PyObject *capsule)
{
    Stream *self = PyCapsule_GetPointer(capsule, STREAM_CAPSULE_NAME);
    resample_stream_free(self->stream);
    free(self);
}

static Stream *get_stream(PyObject *capsule)
{
    Stream *self = PyCapsule_GetPointer(capsule, STREAM_CAPSULE_NAME);
    if (self != NULL && self->busy) {
        PyErr_SetString(PyExc_RuntimeError, "resampling stream is already in use");
        return NULL;
    }

    return self;
}

static PyObject *new_frames(const Stream *self, size_t count)
{
    size_t frame_size = self->channel_count * sizeof(int16_t);
    if (count > (size_t)PY_SSIZE_T_MAX / frame_size) {
        PyErr_Format(PyExc_ValueError, "resampled frame count %zu exceeds the limit for %zu-byte frames", count,
                     frame_size);
        return NULL;
    }

    return PyBytes_FromStringAndSize(NULL, (Py_ssize_t)(count * frame_size));
}

static PyObject *stream_new(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"from_rate", "to_rate", "channel_count", NULL};

    double from_rate;
    double to_rate;
    Py_ssize_t channel_count;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "ddn:resample_stream_new", keywords, &from_rate, &to_rate,
                                     &channel_count) ||
        check_rates(from_rate, to_rate) < 0) {
        return NULL;
    }

    if (channel_count < 1) {
        PyErr_Format(PyExc_ValueError, "channel_count must be positive, got %zd", channel_count);
        return NULL;
    }

    Stream *self = calloc(1, sizeof(Stream));
    if (self == NULL) {
        return PyErr_NoMemory();
    }

    self->channel_count = (size_t)channel_count;
    self->stream = resample_stream_new(from_rate, to_rate, (size_t)channel_count);
    if (self->stream == NULL) {
        free(self);
        return PyErr_NoMemory();
    }

    PyObject *capsule = PyCapsule_New(self, STREAM_CAPSULE_NAME, free_stream);
    if (capsule == NULL) {
        resample_stream_free(self->stream);
        free(self);
    }

    return capsule;
}

static PyObject *stream_process(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"stream", "pcm", NULL};

    PyObject *capsule;
    Py_buffer pcm;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "Oy*:resample_stream_process", keywords, &capsule, &pcm)) {
        return NULL;
    }

    PyObject *result = NULL;
    PyObject *input = NULL;
    Stream *self = get_stream(capsule);
    if (self == NULL) {
        goto done;
    }

    // Python allocation hooks can reenter this stream while the GIL is still held.
    self->busy = 1;
    size_t frame_size = self->channel_count * sizeof(int16_t);
    if ((size_t)pcm.len % frame_size != 0) {
        PyErr_Format(PyExc_ValueError, "byte count for PCM %zd must be divisible by frame size %zu", pcm.len,
                     frame_size);
        goto done;
    }

    size_t count = (size_t)pcm.len / frame_size;
    input = snapshot_buffer(&pcm);
    if (input == NULL) {
        goto done;
    }

    result = new_frames(self, resample_stream_ready(self->stream, count));
    if (result == NULL) {
        goto done;
    }

    int16_t *out = (int16_t *)PyBytes_AsString(result);
    const char *bytes = PyBytes_AsString(input);
    int status;
    Py_BEGIN_ALLOW_THREADS
    status = resample_stream_process(self->stream, bytes, count, out);
    Py_END_ALLOW_THREADS

    if (status < 0) {
        Py_CLEAR(result);
        PyErr_NoMemory();
    }

done:
    Py_XDECREF(input);
    PyBuffer_Release(&pcm);
    if (self != NULL) {
        self->busy = 0;
    }

    return result;
}

static PyObject *stream_flush(PyObject *module, PyObject *capsule)
{
    (void)module;

    Stream *self = get_stream(capsule);
    if (self == NULL) {
        return NULL;
    }

    self->busy = 1;
    PyObject *result = new_frames(self, resample_stream_rest(self->stream));
    if (result != NULL) {
        int16_t *out = (int16_t *)PyBytes_AsString(result);
        int status;
        Py_BEGIN_ALLOW_THREADS
        status = resample_stream_flush(self->stream, out);
        Py_END_ALLOW_THREADS

        if (status < 0) {
            Py_CLEAR(result);
            PyErr_NoMemory();
        }
    }

    self->busy = 0;
    return result;
}

static PyObject *stream_reset(PyObject *module, PyObject *capsule)
{
    (void)module;

    Stream *self = get_stream(capsule);
    if (self == NULL) {
        return NULL;
    }

    resample_stream_reset(self->stream);
    Py_RETURN_NONE;
}

static PyObject *stream_delay(PyObject *module, PyObject *capsule)
{
    (void)module;

    Stream *self = get_stream(capsule);
    if (self == NULL) {
        return NULL;
    }

    return PyLong_FromSize_t(resample_stream_delay(self->stream));
}

static PyMethodDef methods[] = {
    {"decode", (PyCFunction)(void (*)(void))decode, METH_VARARGS | METH_KEYWORDS, NULL},
    {"encode", (PyCFunction)(void (*)(void))encode, METH_VARARGS | METH_KEYWORDS, NULL},
    {"calculate_coefficients", calculate_coefficients, METH_VARARGS, NULL},
    {"float_to_pcm16", (PyCFunction)(void (*)(void))float_to_pcm16, METH_VARARGS | METH_KEYWORDS, NULL},
    {"wide_to_pcm16", (PyCFunction)(void (*)(void))wide_to_pcm16, METH_VARARGS | METH_KEYWORDS, NULL},
    {"resample", (PyCFunction)(void (*)(void))resample_pcm, METH_VARARGS | METH_KEYWORDS, NULL},
    {"resample_floats", (PyCFunction)(void (*)(void))resample_float_frames, METH_VARARGS | METH_KEYWORDS, NULL},
    {"mix_down", (PyCFunction)(void (*)(void))mix_down, METH_VARARGS | METH_KEYWORDS, NULL},
    {"decode_ima_adpcm", (PyCFunction)(void (*)(void))decode_ima_adpcm, METH_VARARGS | METH_KEYWORDS, NULL},
    {"decode_ima_adpcm_codes", (PyCFunction)(void (*)(void))decode_ima_adpcm_codes, METH_VARARGS | METH_KEYWORDS, NULL},
    {"encode_ima_adpcm", (PyCFunction)(void (*)(void))encode_ima_adpcm, METH_VARARGS | METH_KEYWORDS, NULL},
    {"pcm16_to_pcm8", pcm16_to_pcm8, METH_VARARGS, NULL},
    {"scale_pcm16", scale_pcm16, METH_VARARGS, NULL},
    {"limit_float32", limit_float32, METH_VARARGS, NULL},
    {"psg_noise", (PyCFunction)(void (*)(void))noise, METH_VARARGS | METH_KEYWORDS, NULL},
    {"resample_stream_new", (PyCFunction)(void (*)(void))stream_new, METH_VARARGS | METH_KEYWORDS, NULL},
    {"resample_stream_process", (PyCFunction)(void (*)(void))stream_process, METH_VARARGS | METH_KEYWORDS, NULL},
    {"resample_stream_flush", stream_flush, METH_O, NULL},
    {"resample_stream_reset", stream_reset, METH_O, NULL},
    {"resample_stream_delay", stream_delay, METH_O, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.codec._kernels",
    .m_doc = "Run native audio codecs and resampling.\n\n"
             "The Python codec package wraps these functions. Stateful resamplers reject concurrent or reentrant use.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__kernels(void)
{
    return PyModuleDef_Init(&module_definition);
}
