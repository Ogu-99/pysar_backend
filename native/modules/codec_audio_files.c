#define Py_LIMITED_API 0x030B0000
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "third_party/dr_libs/dr_flac.h"
#include "third_party/dr_libs/dr_mp3.h"
#define STB_VORBIS_HEADER_ONLY
#include "third_party/stb_vorbis/stb_vorbis.c"

// Frames decoded per call into the growing output.
#define CHUNK_FRAMES 4096
// FLAC APPLICATION blocks of this ID hold RIFF chunks, like flac --keep-foreign-metadata stores them.
#define RIFF_APPLICATION_ID 0x72696666u

typedef struct {
    int16_t *samples;
    size_t count;
    size_t capacity;
} Samples;

// Make room for more samples. Returns 0 when out of memory.
static int reserve(Samples *samples, size_t more)
{
    if (more > SIZE_MAX / sizeof(int16_t) - samples->count) {
        return 0;
    }
    size_t needed = samples->count + more;
    if (needed <= samples->capacity) {
        return 1;
    }
    size_t capacity = samples->capacity ? samples->capacity : more;
    while (capacity < needed) {
        capacity = capacity > SIZE_MAX / 2 / sizeof(int16_t) ? needed : capacity * 2;
    }
    int16_t *grown = realloc(samples->samples, capacity * sizeof(int16_t));
    if (grown == NULL) {
        return 0;
    }
    samples->samples = grown;
    samples->capacity = capacity;
    return 1;
}

static PyObject *samples_bytes(const Samples *samples)
{
    if (samples->count > (size_t)PY_SSIZE_T_MAX / sizeof(int16_t)) {
        return PyErr_NoMemory();
    }
    return PyBytes_FromStringAndSize((const char *)samples->samples, (Py_ssize_t)(samples->count * sizeof(int16_t)));
}

// Copy the input under the GIL because Python can change a bytearray while decoding runs without it.
static unsigned char *copied(const Py_buffer *data)
{
    unsigned char *copy = malloc(data->len ? (size_t)data->len : 1);
    if (copy == NULL) {
        PyErr_NoMemory();
        return NULL;
    }
    memcpy(copy, data->buf, (size_t)data->len);
    return copy;
}

typedef struct {
    PyObject *comments;
    PyObject *riff_chunks;
    int failed;
} FlacTags;

static int append_bytes(PyObject *list, const void *data, size_t size)
{
    if (size > PY_SSIZE_T_MAX) {
        PyErr_NoMemory();
        return -1;
    }
    PyObject *item = PyBytes_FromStringAndSize(data, (Py_ssize_t)size);
    if (item == NULL) {
        return -1;
    }
    int code = PyList_Append(list, item);
    Py_DECREF(item);
    return code;
}

// Runs while drflac_open_memory_with_metadata() reads the headers, with the GIL held.
static void read_flac_metadata(void *user_data, drflac_metadata *metadata)
{
    FlacTags *tags = user_data;
    if (tags->failed) {
        return;
    }
    if (metadata->type == DRFLAC_METADATA_BLOCK_TYPE_VORBIS_COMMENT) {
        drflac_vorbis_comment_iterator comments;
        drflac_init_vorbis_comment_iterator(&comments, metadata->data.vorbis_comment.commentCount,
                                            metadata->data.vorbis_comment.pComments);
        drflac_uint32 length;
        const char *comment;
        while ((comment = drflac_next_vorbis_comment(&comments, &length)) != NULL) {
            if (append_bytes(tags->comments, comment, length) < 0) {
                tags->failed = 1;
                return;
            }
        }
    } else if (metadata->type == DRFLAC_METADATA_BLOCK_TYPE_APPLICATION &&
               metadata->data.application.id == RIFF_APPLICATION_ID) {
        if (append_bytes(tags->riff_chunks, metadata->data.application.pData, metadata->data.application.dataSize) <
            0) {
            tags->failed = 1;
        }
    }
}

static PyObject *decode_flac(PyObject *module, PyObject *args)
{
    (void)module;
    Py_buffer data;
    if (!PyArg_ParseTuple(args, "y*:decode_flac", &data)) {
        return NULL;
    }
    PyObject *result = NULL;
    drflac *flac = NULL;
    Samples samples = {0};
    FlacTags tags = {PyList_New(0), PyList_New(0), 0};
    unsigned char *copy = copied(&data);
    if (copy == NULL || tags.comments == NULL || tags.riff_chunks == NULL) {
        goto done;
    }
    flac = drflac_open_memory_with_metadata(copy, (size_t)data.len, read_flac_metadata, &tags, NULL);
    if (tags.failed) {
        goto done;
    }
    if (flac == NULL) {
        PyErr_SetString(PyExc_ValueError, "FLAC stream info is missing or damaged");
        goto done;
    }
    unsigned int channels = flac->channels;
    drflac_uint64 total = flac->totalPCMFrameCount;
    int out_of_memory = 0;
    Py_BEGIN_ALLOW_THREADS
    for (;;) {
        if (!reserve(&samples, (size_t)CHUNK_FRAMES * channels)) {
            out_of_memory = 1;
            break;
        }
        drflac_uint64 read = drflac_read_pcm_frames_s16(flac, CHUNK_FRAMES, samples.samples + samples.count);
        if (read == 0) {
            break;
        }
        samples.count += (size_t)read * channels;
    }
    Py_END_ALLOW_THREADS
    if (out_of_memory) {
        PyErr_NoMemory();
        goto done;
    }
    drflac_uint64 frames = samples.count / channels;
    if (frames == 0 || (total != 0 && frames != total)) {
        PyErr_Format(PyExc_ValueError, "FLAC data ends after %llu of %llu samples", (unsigned long long)frames,
                     (unsigned long long)total);
        goto done;
    }
    PyObject *pcm = samples_bytes(&samples);
    if (pcm != NULL) {
        result = Py_BuildValue("(NIIOO)", pcm, flac->sampleRate, channels, tags.comments, tags.riff_chunks);
    }
done:
    drflac_close(flac);
    free(samples.samples);
    free(copy);
    Py_XDECREF(tags.comments);
    Py_XDECREF(tags.riff_chunks);
    PyBuffer_Release(&data);
    return result;
}

static PyObject *vorbis_comments(stb_vorbis *vorbis)
{
    stb_vorbis_comment comments = stb_vorbis_get_comment(vorbis);
    PyObject *list = PyList_New(0);
    for (int i = 0; list != NULL && i < comments.comment_list_length; i++) {
        const char *comment = comments.comment_list[i];
        if (append_bytes(list, comment, strlen(comment)) < 0) {
            Py_CLEAR(list);
        }
    }
    return list;
}

static PyObject *decode_vorbis(PyObject *module, PyObject *args)
{
    (void)module;
    Py_buffer data;
    if (!PyArg_ParseTuple(args, "y*:decode_vorbis", &data)) {
        return NULL;
    }
    PyObject *result = NULL;
    PyObject *comments = NULL;
    stb_vorbis *vorbis = NULL;
    Samples samples = {0};
    unsigned char *copy = NULL;
    if (data.len > INT_MAX) {
        PyErr_Format(PyExc_ValueError, "Ogg Vorbis data must be at most %d bytes, got %zd", INT_MAX, data.len);
        goto done;
    }
    copy = copied(&data);
    if (copy == NULL) {
        goto done;
    }
    int error = 0;
    vorbis = stb_vorbis_open_memory(copy, (int)data.len, &error, NULL);
    if (vorbis == NULL) {
        PyErr_Format(PyExc_ValueError, "Ogg Vorbis headers are missing or damaged (stb_vorbis error %d)", error);
        goto done;
    }
    stb_vorbis_info info = stb_vorbis_get_info(vorbis);
    comments = vorbis_comments(vorbis);
    if (comments == NULL) {
        goto done;
    }
    int channels = info.channels;
    unsigned int total;
    int out_of_memory = 0;
    Py_BEGIN_ALLOW_THREADS
    total = stb_vorbis_stream_length_in_samples(vorbis);
    for (;;) {
        if (!reserve(&samples, (size_t)CHUNK_FRAMES * (size_t)channels)) {
            out_of_memory = 1;
            break;
        }
        int read = stb_vorbis_get_samples_short_interleaved(vorbis, channels, samples.samples + samples.count,
                                                            CHUNK_FRAMES * channels);
        if (read <= 0) {
            break;
        }
        samples.count += (size_t)read * (size_t)channels;
    }
    Py_END_ALLOW_THREADS
    if (out_of_memory) {
        PyErr_NoMemory();
        goto done;
    }
    size_t frames = samples.count / (size_t)channels;
    if (frames == 0 || (total != 0 && frames != total)) {
        PyErr_Format(PyExc_ValueError, "Ogg Vorbis data ends after %zu of %u samples", frames, total);
        goto done;
    }
    PyObject *pcm = samples_bytes(&samples);
    if (pcm != NULL) {
        result = Py_BuildValue("(NIiO)", pcm, info.sample_rate, channels, comments);
    }
done:
    if (vorbis != NULL) {
        stb_vorbis_close(vorbis);
    }
    Py_XDECREF(comments);
    free(samples.samples);
    free(copy);
    PyBuffer_Release(&data);
    return result;
}

static PyObject *decode_mp3(PyObject *module, PyObject *args)
{
    (void)module;
    Py_buffer data;
    if (!PyArg_ParseTuple(args, "y*:decode_mp3", &data)) {
        return NULL;
    }
    PyObject *result = NULL;
    Samples samples = {0};
    drmp3 mp3;
    int opened = 0;
    unsigned char *copy = copied(&data);
    if (copy == NULL) {
        goto done;
    }
    opened = drmp3_init_memory(&mp3, copy, (size_t)data.len, NULL);
    if (!opened) {
        PyErr_SetString(PyExc_ValueError, "MP3 data has no frames");
        goto done;
    }
    unsigned int channels = mp3.channels;
    int out_of_memory = 0;
    Py_BEGIN_ALLOW_THREADS
    for (;;) {
        if (!reserve(&samples, (size_t)CHUNK_FRAMES * channels)) {
            out_of_memory = 1;
            break;
        }
        drmp3_uint64 read = drmp3_read_pcm_frames_s16(&mp3, CHUNK_FRAMES, samples.samples + samples.count);
        if (read == 0) {
            break;
        }
        samples.count += (size_t)read * channels;
    }
    Py_END_ALLOW_THREADS
    if (out_of_memory) {
        PyErr_NoMemory();
        goto done;
    }
    if (samples.count == 0) {
        PyErr_SetString(PyExc_ValueError, "MP3 data has no audio in its frames");
        goto done;
    }
    PyObject *pcm = samples_bytes(&samples);
    if (pcm != NULL) {
        result = Py_BuildValue("(NII)", pcm, mp3.sampleRate, channels);
    }
done:
    if (opened) {
        drmp3_uninit(&mp3);
    }
    free(samples.samples);
    free(copy);
    PyBuffer_Release(&data);
    return result;
}

static PyMethodDef methods[] = {
    {"decode_flac", decode_flac, METH_VARARGS, NULL},
    {"decode_vorbis", decode_vorbis, METH_VARARGS, NULL},
    {"decode_mp3", decode_mp3, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.codec._audio_files",
    .m_doc = "Decode whole FLAC, Ogg Vorbis and MP3 files to interleaved signed 16-bit samples.\n\n"
             "dr_flac, stb_vorbis and dr_mp3 decode them. Calls hold no shared state and can run concurrently.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__audio_files(void)
{
    return PyModuleDef_Init(&module_definition);
}
