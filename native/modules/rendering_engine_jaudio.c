#include "modules/rendering_engine.h"

#include "jaudio/jaudio1_tables.h"
#include "jaudio/jaudio1_voice.h"
#include "jaudio/jaudio2_tables.h"
#include "jaudio/jaudio2_voice.h"

#include <stdlib.h>
#include <string.h>

#define POINT_VALUES         3
#define FIRST_TABLE_CAPACITY 16

#define NO_TABLE           (-1)
#define DIRECT_RELEASE_MAX 0xFFFF

static int make_room(Engine *self)
{
    if (self->table_count < self->table_capacity) {
        return 0;
    }

    Py_ssize_t capacity = self->table_capacity > 0 ? self->table_capacity * 2 : FIRST_TABLE_CAPACITY;
    OwnedTable **tables = realloc(self->tables, (size_t)capacity * sizeof(OwnedTable *));
    if (tables == NULL) {
        PyErr_NoMemory();
        return -1;
    }

    self->tables = tables;
    self->table_capacity = capacity;
    return 0;
}

PyObject *render_module_add_table(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    Py_buffer points;
    if (!PyArg_ParseTuple(args, "Oy*:add_table", &capsule, &points)) {
        return NULL;
    }

    PyObject *result = NULL;
    const Py_ssize_t point_size = POINT_VALUES * (Py_ssize_t)sizeof(int16_t);
    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        goto done;
    }

    if (points.len == 0 || points.len % point_size != 0 || points.len / point_size > UINT32_MAX) {
        PyErr_Format(PyExc_ValueError, "table byte count %zd must hold 1 through %u points of %zd bytes", points.len,
                     UINT32_MAX, point_size);
        goto done;
    }

    if (make_room(self) < 0) {
        goto done;
    }

    uint32_t count = (uint32_t)(points.len / point_size);
    OwnedTable *owned = malloc(sizeof(OwnedTable) + (size_t)count * sizeof(TablePoint));
    if (owned == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    owned->count = count;
    for (uint32_t i = 0; i < count; i++) {

        int16_t values[POINT_VALUES];
        memcpy(values, (const char *)points.buf + (size_t)i * (size_t)point_size, sizeof(values));
        owned->points[i].mode = values[0];
        owned->points[i].time = values[1];
        owned->points[i].value = values[2];
    }

    result = PyLong_FromSsize_t(self->table_count);
    if (result == NULL) {
        free(owned);
        goto done;
    }

    self->tables[self->table_count++] = owned;

done:
    PyBuffer_Release(&points);
    return render_module_leave(self, result);
}

static int parse_table(const Engine *self, int number, const TablePoint **points, uint32_t *count)
{
    if (number == NO_TABLE) {
        *points = NULL;
        *count = 0;
        return 0;
    }

    if (number < 0 || number >= self->table_count) {
        PyErr_Format(PyExc_ValueError, "table index %d is outside %zd tables (-1 means no table)", number,
                     self->table_count);
        return -1;
    }

    *points = self->tables[number]->points;
    *count = self->tables[number]->count;
    return 0;
}

static int parse_oscillator(const Engine *self, PyObject *oscillator, TableOscillatorData *data)
{
    double rate, scale, vertex;
    int attack, release;
    if (!PyTuple_Check(oscillator)) {
        PyErr_Format(PyExc_TypeError, "oscillator must be a tuple, got %R", oscillator);
        return -1;
    }

    if (!PyArg_ParseTuple(oscillator, "idiidd;oscillator must contain target/rate/attack/release/scale/vertex",
                          &data->target, &rate, &attack, &release, &scale, &vertex)) {
        return -1;
    }

    if (render_module_check_float(rate, "rate") < 0 || render_module_check_float(scale, "scale") < 0 ||
        render_module_check_float(vertex, "vertex") < 0 ||
        parse_table(self, attack, &data->attack, &data->attack_count) < 0 ||
        parse_table(self, release, &data->release, &data->release_count) < 0) {
        return -1;
    }

    data->rate = (float)rate;
    data->scale = (float)scale;
    data->vertex = (float)vertex;
    return 0;
}

PyObject *render_module_set_oscillators(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int voice;
    PyObject *oscillators;
    int direct_release = 0;
    if (!PyArg_ParseTuple(args, "OiO!|i:set_oscillators", &capsule, &voice, &PyTuple_Type, &oscillators,
                          &direct_release)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    if (!render_plays_jaudio(self->engine)) {
        PyErr_SetString(PyExc_ValueError, "oscillators require a JAudio engine");
        return render_module_leave(self, NULL);
    }

    Py_ssize_t count = PyTuple_Size(oscillators);
    if (count > JAUDIO_OSCILLATORS) {
        PyErr_Format(PyExc_ValueError, "note supports at most %d oscillators, got %zd", JAUDIO_OSCILLATORS, count);
        return render_module_leave(self, NULL);
    }

    if (direct_release < 0 || direct_release > DIRECT_RELEASE_MAX) {
        PyErr_Format(PyExc_ValueError, "direct_release must fit unsigned 16 bits, got %d", direct_release);
        return render_module_leave(self, NULL);
    }

    TableOscillatorData data[JAUDIO_OSCILLATORS];
    memset(data, 0, sizeof(data));
    for (Py_ssize_t i = 0; i < count; i++) {
        if (parse_oscillator(self, PyTuple_GetItem(oscillators, i), &data[i]) < 0) {
            return render_module_leave(self, NULL);
        }
    }

    int set = render_set_oscillators(self->engine, voice, data, (int)count, (uint16_t)direct_release);
    return render_module_leave(self, PyBool_FromLong(set == 0));
}

PyObject *render_module_set_track_oscillator(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int track, slot;
    PyObject *oscillator;
    if (!PyArg_ParseTuple(args, "OiiO:set_track_oscillator", &capsule, &track, &slot, &oscillator)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    TableOscillatorData data;
    memset(&data, 0, sizeof(data));
    if (self == NULL || parse_oscillator(self, oscillator, &data) < 0) {
        return render_module_leave(self, NULL);
    }

    if (render_set_track_oscillator(self->engine, track, slot, &data) < 0) {
        PyErr_Format(PyExc_ValueError, "oscillator slot %d is unavailable for JAudio1 track %d", slot, track);
        return render_module_leave(self, NULL);
    }

    return render_module_leave(self, Py_NewRef(Py_None));
}

PyObject *render_module_end_track(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int track;
    if (!PyArg_ParseTuple(args, "Oi:end_track", &capsule, &track)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    render_end_track(self->engine, track);
    return render_module_leave(self, Py_NewRef(Py_None));
}

PyObject *render_module_jaudio2_tables(PyObject *module, PyObject *unused)
{
    (void)module;
    (void)unused;

    render_build_tables();
    const Jaudio2Tables *tables = jaudio2_tables();
    return Py_BuildValue("(y#y#y#)", (const char *)tables->curves, (Py_ssize_t)sizeof(tables->curves),
                         (const char *)tables->resampling, (Py_ssize_t)sizeof(tables->resampling),
                         (const char *)tables->sine, (Py_ssize_t)sizeof(tables->sine));
}

PyObject *render_module_jaudio1_tables(PyObject *module, PyObject *unused)
{
    (void)module;
    (void)unused;

    render_build_tables();
    const Jaudio1Tables *tables = jaudio1_tables();
    return Py_BuildValue("(y#y#y#)", (const char *)tables->keys, (Py_ssize_t)sizeof(tables->keys),
                         (const char *)tables->semitone_steps, (Py_ssize_t)sizeof(tables->semitone_steps),
                         (const char *)tables->sine, (Py_ssize_t)sizeof(tables->sine));
}
