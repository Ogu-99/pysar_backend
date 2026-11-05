#include <stdio.h>
#include <string.h>

#include "jaiseq/internal.h"
#include "modules/sequence_jaiseq_core.h"

JaiPython jai_python;

static const char *const NAMES[NAME_COUNT] = {
    "tick",
    "time",
    "track",
    "voice",
    "key",
    "velocity",
    "length",
    "program",
    "initial_pan",
    "priority",
    "attack",
    "decay",
    "sustain",
    "release",
    "hold",
    "sweep",
    "continues",
    "bank",
    "immediate",
    "at",
    "parameter",
    "value",
    "lfo",
    "slot",
    "target",
    "rate",
    "width",
    "vertex",
    "release_continues",
    "command",
    "reason",
    "semitones",
    "in_milliseconds",
    "in_subframes",
    "duration",
    "peak_release",
    "message",
    "voice_info",
    "state",
};

static PyObject *class_of(PyObject *namespace_, const char *name)
{
    PyObject *item = PyDict_GetItemString(namespace_, name);
    if (item == NULL) {
        PyErr_Format(PyExc_KeyError, "setup() is missing class '%s'", name);
        return NULL;
    }

    if (!PyType_Check(item)) {
        PyErr_Format(PyExc_TypeError, "setup() entry '%s' must be a class, got %R", name, item);
        return NULL;
    }

    return Py_NewRef(item);
}

static int members_of(PyObject *namespace_, const char *name, PyObject **members, Py_ssize_t count)
{
    PyObject *sequence = PyDict_GetItemString(namespace_, name);
    if (sequence == NULL || !PyTuple_Check(sequence) || PyTuple_Size(sequence) != count) {
        if (sequence == NULL) {
            PyErr_Format(PyExc_ValueError, "setup() is missing tuple '%s' with %zd entries", name, count);
        } else {
            PyErr_Format(PyExc_ValueError, "setup() entry '%s' must be a tuple with %zd entries, got %R", name, count,
                         sequence);
        }
        return -1;
    }

    for (Py_ssize_t index = 0; index < count; index++) {
        members[index] = Py_NewRef(PyTuple_GetItem(sequence, index));
    }

    return 0;
}

static void release_python(JaiPython *python)
{
    Py_XDECREF(python->note_on);
    Py_XDECREF(python->note_off);
    Py_XDECREF(python->track_change);
    Py_XDECREF(python->oscillator_change);
    Py_XDECREF(python->player_change);
    Py_XDECREF(python->track_start);
    Py_XDECREF(python->track_end);
    Py_XDECREF(python->end);
    Py_XDECREF(python->sweep);
    Py_XDECREF(python->player_warning);
    Py_XDECREF(python->empty);
    for (int index = 0; index < JAI_P_COUNT; index++) {
        Py_XDECREF(python->track_parameters[index]);
    }

    for (int index = 0; index < 2; index++) {
        Py_XDECREF(python->player_parameters[index]);
    }

    for (int index = 0; index < 4; index++) {
        Py_XDECREF(python->end_reasons[index]);
    }

    for (int index = 0; index < NAME_COUNT; index++) {
        Py_XDECREF(python->names[index]);
    }
}

int jai_setup_python(PyObject *namespace_)
{
    JaiPython ready = {0};
    PyObject **classes[] = {&ready.note_on,       &ready.note_off,      &ready.track_change, &ready.oscillator_change,
                            &ready.player_change, &ready.track_start,   &ready.track_end,    &ready.end,
                            &ready.sweep,         &ready.player_warning};
    const char *class_names[] = {"NoteOn",   "NoteOff", "TrackChange", "OscillatorChange", "PlayerChange", "TrackStart",
                                 "TrackEnd", "End",     "Sweep",       "PlayerWarning"};
    for (size_t index = 0; index < sizeof(classes) / sizeof(classes[0]); index++) {
        *classes[index] = class_of(namespace_, class_names[index]);
        if (*classes[index] == NULL) {
            goto failed;
        }
    }

    if (members_of(namespace_, "track_parameters", ready.track_parameters, JAI_P_COUNT) < 0 ||
        members_of(namespace_, "player_parameters", ready.player_parameters, 2) < 0 ||
        members_of(namespace_, "end_reasons", ready.end_reasons, 4) < 0) {
        goto failed;
    }

    ready.empty = PyTuple_New(0);
    if (ready.empty == NULL) {
        goto failed;
    }

    for (int index = 0; index < NAME_COUNT; index++) {
        ready.names[index] = PyUnicode_InternFromString(NAMES[index]);
        if (ready.names[index] == NULL) {
            goto failed;
        }
    }

    JaiPython previous = jai_python;
    jai_python = ready;
    release_python(&previous);
    return 0;

failed:
    release_python(&ready);
    return -1;
}

static PyObject *instance_of(PyObject *cls)
{
    newfunc make = (newfunc)PyType_GetSlot((PyTypeObject *)cls, Py_tp_new);
    PyObject *object = make == NULL ? NULL : make((PyTypeObject *)cls, jai_python.empty, NULL);
    if (object != NULL && PyObject_GC_IsTracked(object)) {
        PyObject_GC_UnTrack(object);
    }

    return object;
}

static int set_slot(PyObject *object, int name, PyObject *value)
{
    if (value == NULL) {
        return -1;
    }

    int status = PyObject_GenericSetAttr(object, jai_python.names[name], value);
    Py_DECREF(value);
    return status;
}

static PyObject *integer(int64_t value)
{
    return PyLong_FromLongLong((long long)value);
}

static PyObject *maybe(int has, int64_t value)
{
    return has ? integer(value) : Py_NewRef(Py_None);
}

PyObject *jai_track_number(JaiCore *core, int32_t path)
{
    if (path == JAI_NONE) {
        return Py_NewRef(Py_None);
    }

    JaiPath *entry = JAI_PATH(core, path);
    if (entry->number_object == NULL) {
        PyObject *number;
        if (entry->depth <= JAI_NUMBER_DEPTH) {
            number = PyLong_FromUnsignedLongLong((unsigned long long)entry->number);
        } else {
            JaiBytes text = {0};
            const uint8_t *indexes = jai_path_of(core, path);
            int failed = jai_bytes_append(&text, "1", 1) < 0;
            for (int32_t index = 0; index < entry->depth && !failed; index++) {
                char digit = "0123456789ABCDEF"[indexes[index] & 0x0F];
                failed = jai_bytes_append(&text, &digit, 1) < 0;
            }

            failed = failed || jai_bytes_append(&text, "", 1) < 0;
            number = failed ? PyErr_NoMemory() : PyLong_FromString((const char *)text.data, NULL, 16);
            jai_bytes_free(&text);
        }

        if (number == NULL) {
            return NULL;
        }

        entry = JAI_PATH(core, path);
        entry->number_object = number;
    }

    return Py_NewRef((PyObject *)entry->number_object);
}

static int set_common(JaiCore *core, PyObject *object, const JaiEvent *event, int with_track)
{
    if (set_slot(object, NAME_TICK, integer(event->tick)) < 0 ||
        set_slot(object, NAME_TIME, PyFloat_FromDouble(event->time)) < 0) {
        return -1;
    }

    return with_track ? set_slot(object, NAME_TRACK, jai_track_number(core, event->track)) : 0;
}

static PyObject *sweep_of(const JaiNote *note)
{
    PyObject *sweep = instance_of(jai_python.sweep);
    if (sweep == NULL) {
        return NULL;
    }

    if (set_slot(sweep, NAME_SEMITONES, integer(note->sweep_semitones)) < 0 ||
        set_slot(sweep, NAME_LENGTH, integer(note->sweep_length)) < 0 ||
        set_slot(sweep, NAME_IN_MILLISECONDS, Py_NewRef(Py_False)) < 0 ||
        set_slot(sweep, NAME_IN_SUBFRAMES, Py_NewRef(Py_True)) < 0) {
        Py_DECREF(sweep);
        return NULL;
    }

    return sweep;
}

static PyObject *note_on_of(JaiCore *core, const JaiEvent *event)
{
    const JaiNote *note = &event->u.note;
    PyObject *object = instance_of(jai_python.note_on);
    if (object == NULL) {
        return NULL;
    }

    uint8_t has = note->has;
    int failed = set_common(core, object, event, 1) < 0 || set_slot(object, NAME_VOICE, integer(note->voice)) < 0 ||
                 set_slot(object, NAME_KEY, integer(note->key)) < 0 ||
                 set_slot(object, NAME_VELOCITY, integer(note->velocity)) < 0 ||
                 set_slot(object, NAME_LENGTH, maybe(has & JAI_HAS_LENGTH, note->length)) < 0 ||
                 set_slot(object, NAME_PROGRAM, integer(note->program)) < 0 ||
                 set_slot(object, NAME_INITIAL_PAN, integer(0)) < 0 ||
                 set_slot(object, NAME_PRIORITY, integer(note->priority)) < 0 ||
                 set_slot(object, NAME_ATTACK, maybe(has & JAI_HAS_ATTACK, note->attack)) < 0 ||
                 set_slot(object, NAME_DECAY, maybe(has & JAI_HAS_DECAY, note->decay)) < 0 ||
                 set_slot(object, NAME_SUSTAIN, maybe(has & JAI_HAS_SUSTAIN, note->sustain)) < 0 ||
                 set_slot(object, NAME_RELEASE, maybe(has & JAI_HAS_RELEASE, note->release)) < 0 ||
                 set_slot(object, NAME_HOLD, maybe(has & JAI_HAS_HOLD, note->hold)) < 0 ||
                 set_slot(object, NAME_SWEEP, (has & JAI_HAS_SWEEP) ? sweep_of(note) : Py_NewRef(Py_None)) < 0 ||
                 set_slot(object, NAME_CONTINUES, PyBool_FromLong(note->continues)) < 0 ||
                 set_slot(object, NAME_BANK, integer(note->bank)) < 0;
    if (failed) {
        Py_DECREF(object);
        return NULL;
    }

    return object;
}

static PyObject *event_of(JaiPlayerObject *player, JaiEvent *event)
{
    JaiCore *core = &player->core;
    if (event->kind == JAI_EVENT_NOTE_ON) {
        if (event->object != NULL) {
            PyObject *made = event->object;
            event->object = NULL;
            return made;
        }

        return note_on_of(core, event);
    }

    PyObject *classes[] = {NULL,
                           jai_python.note_off,
                           jai_python.track_change,
                           jai_python.oscillator_change,
                           jai_python.player_change,
                           jai_python.track_start,
                           jai_python.track_end,
                           jai_python.end};
    PyObject *object = instance_of(classes[event->kind]);
    if (object == NULL) {
        return NULL;
    }

    int with_track = event->kind != JAI_EVENT_PLAYER_CHANGE && event->kind != JAI_EVENT_END;
    int failed = set_common(core, object, event, with_track) < 0;
    switch (event->kind) {
        case JAI_EVENT_NOTE_OFF:
            failed = failed || set_slot(object, NAME_VOICE, integer(event->u.off.voice)) < 0 ||
                     set_slot(object, NAME_IMMEDIATE, PyBool_FromLong(event->u.off.immediate)) < 0 ||
                     set_slot(object, NAME_RELEASE, maybe(event->u.off.has_release, event->u.off.release)) < 0 ||
                     set_slot(object, NAME_AT,
                              event->u.off.has_at ? PyFloat_FromDouble(event->u.off.at) : Py_NewRef(Py_None)) < 0;
            break;
        case JAI_EVENT_TRACK_CHANGE:
            failed = failed ||
                     set_slot(object, NAME_PARAMETER,
                              Py_NewRef(jai_python.track_parameters[event->u.change.parameter])) < 0 ||
                     set_slot(object, NAME_VALUE, PyLong_FromDouble(event->u.change.value)) < 0 ||
                     set_slot(object, NAME_LFO, integer(event->u.change.lfo)) < 0;
            break;
        case JAI_EVENT_OSCILLATOR_CHANGE: {
            const JaiOscillator *oscillator = &event->u.oscillator.oscillator;
            failed = failed || set_slot(object, NAME_SLOT, integer(event->u.oscillator.slot)) < 0 ||
                     set_slot(object, NAME_TARGET, integer(oscillator->target)) < 0 ||
                     set_slot(object, NAME_RATE, PyFloat_FromDouble(oscillator->rate)) < 0 ||
                     set_slot(object, NAME_ATTACK, jai_table_object(player, oscillator->attack)) < 0 ||
                     set_slot(object, NAME_RELEASE, jai_table_object(player, oscillator->release)) < 0 ||
                     set_slot(object, NAME_WIDTH, PyFloat_FromDouble(oscillator->width)) < 0 ||
                     set_slot(object, NAME_VERTEX, PyFloat_FromDouble(oscillator->vertex)) < 0 ||
                     set_slot(object, NAME_RELEASE_CONTINUES, PyBool_FromLong(oscillator->release_continues)) < 0;
            break;
        }
        case JAI_EVENT_PLAYER_CHANGE:
            failed = failed ||
                     set_slot(object, NAME_PARAMETER,
                              Py_NewRef(jai_python.player_parameters[event->u.player.parameter])) < 0 ||
                     set_slot(object, NAME_VALUE, integer(event->u.player.value)) < 0;
            break;
        case JAI_EVENT_TRACK_START:
            failed =
                failed || set_slot(object, NAME_COMMAND,
                                   PyObject_CallFunction(player->command_at, "L", (long long)event->u.position)) < 0;
            break;
        case JAI_EVENT_END:
            failed =
                failed || set_slot(object, NAME_REASON, Py_NewRef(jai_python.end_reasons[event->u.reason - 1])) < 0;
            break;
        default:
            break;
    }

    if (failed) {
        Py_DECREF(object);
        return NULL;
    }

    return object;
}

PyObject *jai_table_object(JaiPlayerObject *player, JaiTable table)
{
    if (table.content < 0) {
        return Py_NewRef(Py_None);
    }

    JaiCore *core = &player->core;
    if (player->tables == NULL) {
        player->tables = PyDict_New();
        if (player->tables == NULL) {
            return NULL;
        }
    }

    PyObject *key = integer(table.content);
    if (key == NULL) {
        return NULL;
    }

    PyObject *found = PyDict_GetItem(player->tables, key);
    if (found != NULL) {
        Py_DECREF(key);
        return Py_NewRef(found);
    }

    const uint64_t *place = &JAI_AT(core->table_points, uint64_t, 2 * (size_t)table.content);
    const int64_t *points = (const int64_t *)(core->table_bytes.data + place[0]);
    Py_ssize_t count = (Py_ssize_t)place[1];
    PyObject *tuple = PyTuple_New(count);
    for (Py_ssize_t index = 0; tuple != NULL && index < count; index++) {
        PyObject *point = Py_BuildValue("(LLL)", (long long)points[3 * index], (long long)points[3 * index + 1],
                                        (long long)points[3 * index + 2]);
        if (point == NULL || PyTuple_SetItem(tuple, index, point) < 0) {
            Py_CLEAR(tuple);
        }
    }

    if (tuple != NULL && PyDict_SetItem(player->tables, key, tuple) < 0) {
        Py_CLEAR(tuple);
    }

    Py_DECREF(key);
    return tuple;
}

PyObject *jai_take_events(JaiPlayerObject *player)
{
    JaiCore *core = &player->core;
    size_t count = core->events.count;
    PyObject *list = PyList_New((Py_ssize_t)count);
    for (size_t index = 0; list != NULL && index < count; index++) {
        PyObject *event = event_of(player, &JAI_AT(core->events, JaiEvent, index));
        if (event == NULL || PyList_SetItem(list, (Py_ssize_t)index, event) < 0) {
            Py_CLEAR(list);
        }
    }

    if (list == NULL) {
        return NULL;
    }

    for (size_t index = 0; index < count; index++) {
        JaiEvent *event = &JAI_AT(core->events, JaiEvent, index);
        Py_CLEAR(*(PyObject **)&event->object);
    }

    core->events.count = 0;
    core->step_start = 0;
    return list;
}

PyObject *jai_take_warnings(JaiPlayerObject *player)
{
    JaiCore *core = &player->core;
    size_t count = core->warnings.count;
    PyObject *list = PyList_New((Py_ssize_t)count);
    for (size_t index = 0; list != NULL && index < count; index++) {
        JaiWarning *warning = &JAI_AT(core->warnings, JaiWarning, index);
        PyObject *made = instance_of(jai_python.player_warning);
        int failed = made == NULL || set_slot(made, NAME_TICK, integer(warning->tick)) < 0 ||
                     set_slot(made, NAME_TRACK, jai_track_number(core, warning->track)) < 0 ||
                     set_slot(made, NAME_MESSAGE, PyUnicode_FromString(warning->message)) < 0;
        if (failed) {
            Py_XDECREF(made);
            Py_CLEAR(list);
        } else if (PyList_SetItem(list, (Py_ssize_t)index, made) < 0) {
            Py_CLEAR(list);
        }
    }

    if (list != NULL) {
        core->warnings.count = 0;
    }

    return list;
}

PyObject *jai_take_silences(JaiPlayerObject *player)
{
    JaiCore *core = &player->core;
    size_t count = core->silences.count;
    PyObject *list = PyList_New((Py_ssize_t)count);
    for (size_t index = 0; list != NULL && index < count; index++) {
        const double *silence = &JAI_AT(core->silences, double, 2 * index);
        PyObject *pair = Py_BuildValue("(dd)", silence[0], silence[1]);
        if (pair == NULL || PyList_SetItem(list, (Py_ssize_t)index, pair) < 0) {
            Py_CLEAR(list);
        }
    }

    if (list != NULL) {
        core->silences.count = 0;
    }

    return list;
}

void jai_release_objects(JaiCore *core)
{
    for (size_t index = 0; index < core->events.count; index++) {
        Py_CLEAR(*(PyObject **)&JAI_AT(core->events, JaiEvent, index).object);
    }

    for (size_t id = 0; id < core->paths.count; id++) {
        Py_CLEAR(*(PyObject **)&JAI_PATH(core, id)->number_object);
    }

    Py_CLEAR(*(PyObject **)&core->voice_model);
    Py_CLEAR(*(PyObject **)&core->data_object);
}

void jai_hold_objects(JaiCore *core)
{
    for (size_t index = 0; index < core->events.count; index++) {
        Py_XINCREF((PyObject *)JAI_AT(core->events, JaiEvent, index).object);
    }

    for (size_t id = 0; id < core->paths.count; id++) {
        Py_XINCREF((PyObject *)JAI_PATH(core, id)->number_object);
    }

    Py_XINCREF((PyObject *)core->voice_model);
    Py_XINCREF((PyObject *)core->data_object);
}

void jai_gil_drop(JaiCore *core)
{
    if (core->may_release && core->gil == NULL) {
        core->gil = PyEval_SaveThread();
    }
}

void jai_gil_take(JaiCore *core)
{
    if (core->gil != NULL) {
        PyEval_RestoreThread((PyThreadState *)core->gil);
        core->gil = NULL;
    }
}

static int failed_in_python(JaiCore *core)
{
    core->failure = JAI_FAILURE_PYTHON;
    return JAI_FAILED;
}

static int number_attribute(PyObject *object, int name, double *value)
{
    PyObject *item = PyObject_GetAttr(object, jai_python.names[name]);
    if (item == NULL) {
        return -1;
    }

    *value = PyFloat_AsDouble(item);
    Py_DECREF(item);
    return *value == -1.0 && PyErr_Occurred() ? -1 : 0;
}

static int decay_of(PyObject *info, JaiVoice *voice)
{
    PyObject *decay = PyObject_GetAttrString(info, "decay");
    if (decay == NULL) {
        return -1;
    }

    PyObject *start = PySequence_GetItem(decay, 0);
    PyObject *end = start == NULL ? NULL : PySequence_GetItem(decay, 1);
    Py_DECREF(decay);
    int status = -1;
    if (end != NULL) {
        voice->decay_start = PyFloat_AsDouble(start);
        if (!PyErr_Occurred()) {
            voice->decay_end = PyFloat_AsDouble(end);
            status = PyErr_Occurred() ? -1 : 0;
        }
    }

    Py_XDECREF(start);
    Py_XDECREF(end);
    return status;
}

int jai_python_voice_info(JaiCore *core, JaiEvent *event, JaiVoice *voice, int *plays)
{
    memset(voice, 0, sizeof(*voice));
    *plays = 1;
    event->object = NULL;
    if (core->no_instruments) {
        return JAI_OK;
    }

    jai_gil_take(core);
    PyObject *note = note_on_of(core, event);
    if (note == NULL) {
        return failed_in_python(core);
    }

    event->object = note;
    PyObject *info =
        PyObject_CallMethodObjArgs((PyObject *)core->voice_model, jai_python.names[NAME_VOICE_INFO], note, NULL);
    if (info == NULL) {
        Py_CLEAR(*(PyObject **)&event->object);
        return failed_in_python(core);
    }

    if (info == Py_None) {
        Py_DECREF(info);
        *plays = 0;
        return JAI_OK;
    }

    PyObject *duration = PyObject_GetAttr(info, jai_python.names[NAME_DURATION]);
    int status = duration == NULL ? -1 : 0;
    if (status == 0 && duration != Py_None) {
        voice->has_duration = 1;
        voice->duration = PyFloat_AsDouble(duration);
        status = PyErr_Occurred() ? -1 : 0;
    }

    Py_XDECREF(duration);
    if (status == 0) {
        status = number_attribute(info, NAME_RELEASE, &voice->release) < 0 ||
                         number_attribute(info, NAME_PEAK_RELEASE, &voice->peak_release) < 0 ||
                         decay_of(info, voice) < 0
                     ? -1
                     : 0;
    }

    Py_DECREF(info);
    if (status < 0) {
        Py_CLEAR(*(PyObject **)&event->object);
        return failed_in_python(core);
    }

    return JAI_OK;
}

void jai_python_release(JaiCore *core, void *object)
{
    if (object != NULL) {
        jai_gil_take(core);
        Py_DECREF((PyObject *)object);
    }
}

int jai_round(JaiCore *core, double value, double *rounded)
{
    if (!isfinite(value)) {
        return jai_python_round_error(core, value);
    }

    *rounded = nearbyint(value);
    return JAI_OK;
}

int jai_python_round_error(JaiCore *core, double value)
{
    jai_gil_take(core);
    PyObject *number = PyFloat_FromDouble(value);
    PyObject *result = number == NULL ? NULL : PyObject_CallMethod(number, "__round__", NULL);
    Py_XDECREF(number);
    Py_XDECREF(result);
    if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_OverflowError, "cannot convert float infinity to integer");
    }

    return failed_in_python(core);
}

int jai_python_zero_division(JaiCore *core)
{
    jai_gil_take(core);
    PyObject *number = PyFloat_FromDouble(1.0);
    PyObject *zero = PyLong_FromLong(0);
    PyObject *result = number == NULL || zero == NULL ? NULL : PyNumber_TrueDivide(number, zero);
    Py_XDECREF(number);
    Py_XDECREF(zero);
    Py_XDECREF(result);
    if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_ZeroDivisionError, "division by zero");
    }

    return failed_in_python(core);
}

int jai_python_index_error(JaiCore *core)
{
    jai_gil_take(core);
    PyObject *list = PyList_New(0);
    PyObject *item = list == NULL ? NULL : PySequence_GetItem(list, 0);
    Py_XDECREF(list);
    Py_XDECREF(item);
    if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_IndexError, "list index out of range");
    }

    return failed_in_python(core);
}

int jai_python_min_error(JaiCore *core)
{
    jai_gil_take(core);
    PyObject *builtins = PyEval_GetBuiltins();
    PyObject *min = builtins == NULL ? NULL : PyDict_GetItemString(builtins, "min");
    PyObject *list = PyList_New(0);
    PyObject *result = min == NULL || list == NULL ? NULL : PyObject_CallFunctionObjArgs(min, list, NULL);
    Py_XDECREF(list);
    Py_XDECREF(result);
    if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_ValueError, "min() iterable argument is empty");
    }

    return failed_in_python(core);
}

int jai_python_runtime_error(JaiCore *core, const char *message)
{
    jai_gil_take(core);
    PyErr_SetString(PyExc_RuntimeError, message);
    return failed_in_python(core);
}
