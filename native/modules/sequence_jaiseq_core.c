#include <math.h>
#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"
#include "modules/sequence_jaiseq_core.h"

#define CAPSULE "pysar_core.sequence.jaiseq._core.player"

static JaiPlayerObject *player_of(PyObject *capsule)
{
    JaiPlayerObject *player = PyCapsule_GetPointer(capsule, CAPSULE);
    if (player == NULL) {
        return NULL;
    }

    if (player->busy) {
        PyErr_SetString(PyExc_RuntimeError, "native JaiSeq player is already running in another call");
        return NULL;
    }

    return player;
}

static JaiPlayerObject *enter(PyObject *capsule)
{
    JaiPlayerObject *player = player_of(capsule);
    if (player == NULL) {
        return NULL;
    }

    player->busy = 1;
    player->core.failure = 0;
    return player;
}

static PyObject *leave(JaiPlayerObject *player, int status, PyObject *result)
{
    if (status < 0) {
        Py_XDECREF(result);
        if (player->core.failure == JAI_FAILURE_MEMORY && !PyErr_Occurred()) {
            PyErr_NoMemory();
        }

        if (!PyErr_Occurred()) {
            PyErr_SetString(PyExc_SystemError, "native JaiSeq call returned failure without setting an exception");
        }

        result = NULL;
    }

    player->busy = 0;
    return result;
}

static PyObject *run(PyObject *capsule, int (*play)(JaiCore *, int64_t, int64_t), int64_t first, int64_t second)
{
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    if (jai_read_random(player) < 0) {
        return leave(player, -1, NULL);
    }

    // Native ticks may release the GIL until a Python callback is needed.
    player->core.may_release = 1;
    int status = play(&player->core, first, second);
    jai_gil_take(&player->core);
    player->core.may_release = 0;
    PyObject *error_type, *error_value, *error_traceback;
    PyErr_Fetch(&error_type, &error_value, &error_traceback);
    if (jai_write_random(player) < 0) {
        status = -1;
    }

    if (error_type != NULL) {
        PyErr_Restore(error_type, error_value, error_traceback);
    }

    return leave(player, status, status < 0 ? NULL : jai_take_events(player));
}

static int step_once(JaiCore *core, int64_t first, int64_t second)
{
    (void)first;
    (void)second;
    return jai_step(core);
}

static PyObject *step(PyObject *module, PyObject *capsule)
{
    (void)module;
    return run(capsule, step_once, 0, 0);
}

static PyObject *perform(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule;
    long long loops, max_ticks;
    if (!PyArg_ParseTuple(args, "OLL:perform", &capsule, &loops, &max_ticks)) {
        return NULL;
    }

    return run(capsule, jai_perform, loops, max_ticks);
}

static PyObject *idle_ticks(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule, *most;
    if (!PyArg_ParseTuple(args, "OO:idle_ticks", &capsule, &most)) {
        return NULL;
    }

    long long limit = 0;
    if (most != Py_None) {
        limit = PyLong_AsLongLong(most);
        if (limit == -1 && PyErr_Occurred()) {
            return NULL;
        }
    }

    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    int failed;
    int64_t idle = jai_idle_ticks(&player->core, most != Py_None, limit, &failed);
    return leave(player, failed ? -1 : 0, failed ? NULL : PyLong_FromLongLong((long long)idle));
}

static PyObject *skip(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule;
    long long ticks;
    if (!PyArg_ParseTuple(args, "OL:skip", &capsule, &ticks)) {
        return NULL;
    }

    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    int status = jai_skip(&player->core, ticks);
    return leave(player, status, status < 0 ? NULL : Py_NewRef(Py_None));
}

static PyObject *end_voice(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule, *at;
    long long number;
    if (!PyArg_ParseTuple(args, "OLO:end_voice", &capsule, &number, &at)) {
        return NULL;
    }

    double time = at == Py_None ? 0.0 : PyFloat_AsDouble(at);
    if (at != Py_None && time == -1.0 && PyErr_Occurred()) {
        return NULL;
    }

    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    int status = jai_end_voice(&player->core, number, at != Py_None, time);
    return leave(player, status, status < 0 ? NULL : Py_NewRef(Py_None));
}

static PyObject *tuple_of(const int64_t *values, size_t count)
{
    PyObject *tuple = PyTuple_New((Py_ssize_t)count);
    for (size_t index = 0; tuple != NULL && index < count; index++) {
        PyObject *item = PyLong_FromLongLong((long long)values[index]);
        if (item == NULL || PyTuple_SetItem(tuple, (Py_ssize_t)index, item) < 0) {
            Py_CLEAR(tuple);
        }
    }

    return tuple;
}

static PyObject *state(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    JaiCore *core = &player->core;
    JaiArray flow, content;
    jai_array_init(&flow, sizeof(int64_t));
    jai_array_init(&content, sizeof(int64_t));
    int status = core->generation == JAI_GENERATION_1 ? jai1_loop_state(core, &flow, &content, NULL, NULL)
                                                      : jai_loop_state(core, &flow, &content, NULL, NULL);
    PyObject *result = NULL;
    if (status == JAI_OK) {
        PyObject *flows = tuple_of((const int64_t *)flow.data, flow.count);
        PyObject *contents = tuple_of((const int64_t *)content.data, content.count);
        if (flows != NULL && contents != NULL) {
            result = Py_BuildValue("(LLOOL)", (long long)core->tempo, (long long)core->timebase, flows, contents,
                                   (long long)core->random_flow);
        }

        Py_XDECREF(flows);
        Py_XDECREF(contents);
        status = result == NULL ? -1 : 0;
    }

    jai_array_free(&flow);
    jai_array_free(&content);
    return leave(player, status, result);
}

static PyObject *position(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    JaiCore *core = &player->core;
    PyObject *result = Py_BuildValue("(LdNLLL)", (long long)core->tick, core->time, PyBool_FromLong(core->ended),
                                     (long long)core->tempo, (long long)core->timebase, (long long)core->loop_version);
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *loop(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    const JaiLoop *found = &player->core.finder.loop;
    if (!found->found) {
        return leave(player, 0, Py_NewRef(Py_None));
    }

    PyObject *result =
        Py_BuildValue("(LdLdNN)", (long long)found->start_tick, found->start_time, (long long)found->end_tick,
                      found->end_time, PyBool_FromLong(found->exact), PyBool_FromLong(found->random));
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *adopt(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule;
    long long start_tick, end_tick;
    double start_time, end_time;
    int exact, random;
    if (!PyArg_ParseTuple(args, "OLdLdpp:adopt", &capsule, &start_tick, &start_time, &end_tick, &end_time, &exact,
                          &random)) {
        return NULL;
    }

    if (start_tick < 0 || end_tick < start_tick || !isfinite(start_time) || !isfinite(end_time) || start_time < 0.0 ||
        end_time < start_time) {
        PyObject *bounds = Py_BuildValue("(LdLd)", start_tick, start_time, end_tick, end_time);
        if (bounds != NULL) {
            PyErr_Format(PyExc_ValueError, "loop bounds must be finite and satisfy 0 <= start <= end, got %R", bounds);
            Py_DECREF(bounds);
        }
        return NULL;
    }

    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    JaiLoop found = {1, start_tick, start_time, end_tick, end_time, (uint8_t)exact, (uint8_t)random};
    jai_finder_found(&player->core, &found);
    PyObject *result = PyLong_FromLongLong((long long)player->core.loop_version);
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *provisional(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    return leave(player, 0, PyBool_FromLong(player->core.finder.provisional));
}

static PyObject *take_warnings(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    PyObject *result = jai_take_warnings(player);
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *take_silences(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    PyObject *result = jai_take_silences(player);
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *sounding_until(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    double until;
    if (player == NULL) {
        return NULL;
    }

    if (!jai_sounding_until(&player->core, &until)) {
        return leave(player, 0, Py_NewRef(Py_None));
    }

    PyObject *result = PyFloat_FromDouble(until);
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *unheld_until(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    PyObject *result = PyFloat_FromDouble(jai_unheld_until(&player->core));
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *held_voices(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    JaiCore *core = &player->core;
    PyObject *numbers = PyList_New(0);
    JaiIntMap *sounding = &core->sounding;
    for (size_t slot = 0; numbers != NULL && slot < sounding->capacity; slot++) {
        if (sounding->used[slot] && !JAI_VOICE(core, sounding->values[slot])->has_end) {
            PyObject *number = PyLong_FromLongLong((long long)sounding->keys[slot]);
            if (number == NULL || PyList_Append(numbers, number) < 0) {
                Py_CLEAR(numbers);
            }

            Py_XDECREF(number);
        }
    }

    if (numbers != NULL && PyList_Sort(numbers) < 0) {
        Py_CLEAR(numbers);
    }

    return leave(player, numbers == NULL ? -1 : 0, numbers);
}

static PyObject *clock_of(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    JaiCore *core = &player->core;
    PyObject *result =
        Py_BuildValue("(LdN)", (long long)core->subframe, (double)core->accumulator, PyBool_FromLong(core->clock_free));
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *tracks(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    PyObject *result = jai_tracks(player);
    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *trace(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule;
    int on;
    if (!PyArg_ParseTuple(args, "Op:trace", &capsule, &on)) {
        return NULL;
    }

    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    player->core.tracing = (uint8_t)(on != 0);
    player->core.traced.count = 0;
    return leave(player, 0, Py_NewRef(Py_None));
}

static PyObject *take_traced(PyObject *module, PyObject *capsule)
{
    (void)module;
    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    PyObject *result = jai_take_traced(player);
    return leave(player, result == NULL ? -1 : 0, result);
}

static void free_player(PyObject *capsule)
{
    JaiPlayerObject *player = PyCapsule_GetPointer(capsule, CAPSULE);
    if (player == NULL) {
        PyErr_Clear();
        return;
    }

    jai_release_objects(&player->core);
    jai_core_free(&player->core);
    Py_CLEAR(player->command_at);
    Py_CLEAR(player->random);
    Py_CLEAR(player->tables);
    PyMem_Free(player);
}

static PyObject *capsule_of(JaiPlayerObject *player)
{
    PyObject *capsule = PyCapsule_New(player, CAPSULE, free_player);
    if (capsule == NULL) {
        jai_release_objects(&player->core);
        jai_core_free(&player->core);
        Py_CLEAR(player->command_at);
        Py_CLEAR(player->random);
        Py_CLEAR(player->tables);
        PyMem_Free(player);
    }

    return capsule;
}

static PyObject *player(PyObject *module, PyObject *settings)
{
    (void)module;
    if (!PyDict_Check(settings)) {
        PyErr_Format(PyExc_TypeError, "player() settings must be a dict, got %R", settings);
        return NULL;
    }

    if (jai_python.empty == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "player classes are not initialized. Call setup() before player()");
        return NULL;
    }

    JaiPlayerObject *made = PyMem_Calloc(1, sizeof(JaiPlayerObject));
    if (made == NULL) {
        return PyErr_NoMemory();
    }

    jai_core_init(&made->core, 0);
    PyObject *capsule = capsule_of(made);
    if (capsule != NULL) {
        // Numeric conversions can mutate settings through caller-defined Python methods.
        PyObject *snapshot = PyDict_Copy(settings);
        if (snapshot == NULL || jai_read_settings(made, snapshot) < 0) {
            Py_CLEAR(capsule);
        }

        Py_XDECREF(snapshot);
    }

    return capsule;
}

static PyObject *copy(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *capsule, *random;
    if (!PyArg_ParseTuple(args, "OO:copy", &capsule, &random)) {
        return NULL;
    }

    JaiPlayerObject *player = enter(capsule);
    if (player == NULL) {
        return NULL;
    }

    JaiPlayerObject *made = PyMem_Calloc(1, sizeof(JaiPlayerObject));
    if (made == NULL) {
        return leave(player, -1, PyErr_NoMemory());
    }

    int status = jai_core_copy(&made->core, &player->core);
    jai_hold_objects(&made->core);
    made->command_at = Py_NewRef(player->command_at);
    made->random = random == Py_None ? NULL : Py_NewRef(random);
    PyObject *result = capsule_of(made);
    if (status < 0) {
        Py_CLEAR(result);
        player->core.failure = JAI_FAILURE_MEMORY;
    }

    return leave(player, result == NULL ? -1 : 0, result);
}

static PyObject *setup(PyObject *module, PyObject *namespace_)
{
    (void)module;
    if (!PyDict_Check(namespace_)) {
        PyErr_Format(PyExc_TypeError, "setup() namespace must be a dict, got %R", namespace_);
        return NULL;
    }

    PyObject *snapshot = PyDict_Copy(namespace_);
    if (snapshot == NULL) {
        return NULL;
    }

    int status = jai_setup_python(snapshot);
    Py_DECREF(snapshot);
    return status < 0 ? NULL : Py_NewRef(Py_None);
}

static PyMethodDef methods[] = {
    {"setup", setup, METH_O, NULL},
    {"player", player, METH_O, NULL},
    {"copy", copy, METH_VARARGS, NULL},
    {"step", step, METH_O, NULL},
    {"perform", perform, METH_VARARGS, NULL},
    {"idle_ticks", idle_ticks, METH_VARARGS, NULL},
    {"skip", skip, METH_VARARGS, NULL},
    {"end_voice", end_voice, METH_VARARGS, NULL},
    {"state", state, METH_O, NULL},
    {"position", position, METH_O, NULL},
    {"loop", loop, METH_O, NULL},
    {"adopt", adopt, METH_VARARGS, NULL},
    {"provisional", provisional, METH_O, NULL},
    {"take_warnings", take_warnings, METH_O, NULL},
    {"take_silences", take_silences, METH_O, NULL},
    {"sounding_until", sounding_until, METH_O, NULL},
    {"unheld_until", unheld_until, METH_O, NULL},
    {"held_voices", held_voices, METH_O, NULL},
    {"trace", trace, METH_VARARGS, NULL},
    {"take_traced", take_traced, METH_O, NULL},
    {"tracks", tracks, METH_O, NULL},
    {"clock", clock_of, METH_O, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.sequence.jaiseq._core",
    .m_doc = "Run JaiSeq playback with native state.\n\n"
             "The Python native adapter supplies event classes through setup() before creating players.\n"
             "Each player rejects overlapping calls. Event classes are shared across the process.",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__core(void)
{
    return PyModuleDef_Init(&module_definition);
}
