#include "jaiseq/internal.h"
#include "modules/sequence_jaiseq_core.h"

static PyObject *ints(const int64_t *values, int64_t count)
{
    PyObject *list = PyList_New((Py_ssize_t)count);
    for (int64_t index = 0; list != NULL && index < count; index++) {
        PyObject *item = PyLong_FromLongLong((long long)values[index]);
        if (item == NULL || PyList_SetItem(list, (Py_ssize_t)index, item) < 0) {
            Py_CLEAR(list);
        }
    }

    return list;
}

static PyObject *floats(const double *values, int64_t count)
{
    PyObject *list = PyList_New((Py_ssize_t)count);
    for (int64_t index = 0; list != NULL && index < count; index++) {
        PyObject *item = PyFloat_FromDouble(values[index]);
        if (item == NULL || PyList_SetItem(list, (Py_ssize_t)index, item) < 0) {
            Py_CLEAR(list);
        }
    }

    return list;
}

static PyObject *voice_of(JaiCore *core, int64_t number)
{
    JaiVoice *voice = number ? jai_voice(core, number) : NULL;
    if (voice == NULL) {
        return Py_NewRef(Py_None);
    }

    return Py_BuildValue("(LLNdddddLNdNdL)", (long long)voice->number, (long long)voice->key,
                         PyBool_FromLong(voice->has_duration), voice->duration, voice->release,
                         voice->peak_release, voice->decay_start, voice->decay_end,
                         (long long)voice->priority, PyBool_FromLong(voice->released), voice->started,
                         PyBool_FromLong(voice->has_end), voice->ends_at, (long long)voice->order);
}

static int set_item(PyObject *dict, const char *name, PyObject *value)
{
    if (value == NULL) {
        return -1;
    }

    int status = PyDict_SetItemString(dict, name, value);
    Py_DECREF(value);
    return status;
}

static PyObject *maybe(int has, int64_t value)
{
    return has ? PyLong_FromLongLong((long long)value) : Py_NewRef(Py_None);
}

static PyObject *oscillator_of(JaiPlayerObject *player, const JaiOscillator *oscillator)
{
    PyObject *attack = jai_table_object(player, oscillator->attack);
    PyObject *release = attack == NULL ? NULL : jai_table_object(player, oscillator->release);
    if (release == NULL) {
        Py_XDECREF(attack);
        return NULL;
    }

    return Py_BuildValue("(LdNNddN)", (long long)oscillator->target, oscillator->rate, attack, release,
                         oscillator->width, oscillator->vertex,
                         PyBool_FromLong(oscillator->release_continues));
}

static int add_generation_1(JaiPlayerObject *player, PyObject *dict, JaiTrack *track)
{
    PyObject *oscillators = PyList_New(2);
    PyObject *reported = PyList_New(2);
    int failed = oscillators == NULL || reported == NULL;
    for (int index = 0; !failed && index < 2; index++) {
        PyObject *item = oscillator_of(player, &track->oscillators[index]);
        if (item == NULL || PyList_SetItem(oscillators, index, item) < 0) {
            failed = 1;
            break;
        }

        PyObject *last = track->has_reported_oscillator[index]
                             ? oscillator_of(player, &track->reported_oscillators[index])
                             : Py_NewRef(Py_None);
        failed = last == NULL || PyList_SetItem(reported, index, last) < 0;
    }

    const char *names[] = {"flags",     "tempo",          "time_relation", "pause_status", "final_transpose",
                           "last_note", "note_flags",     "note_ticks",    "enabled",      "raised",
                           "active",    "saved_position", "saved_wait",    "child_mutes",  "connection"};
    const int64_t values[] = {track->flags,        track->tempo,           track->time_relation,
                              track->pause_status, track->final_transpose, track->last_note,
                              track->note_flags,   track->note_ticks,      track->enabled,
                              track->raised,       track->active,          track->saved_position,
                              track->saved_wait,   track->child_mutes,     track->connection};
    for (size_t index = 0; !failed && index < sizeof(values) / sizeof(values[0]); index++) {
        failed = set_item(dict, names[index], PyLong_FromLongLong((long long)values[index])) < 0;
    }

    failed = failed || PyDict_SetItemString(dict, "oscillators", oscillators) < 0 ||
             PyDict_SetItemString(dict, "reported_oscillators", reported) < 0 ||
             set_item(dict, "tempo_set", PyBool_FromLong(track->tempo_set)) < 0 ||
             set_item(dict, "gate_mode", PyBool_FromLong(track->gate_mode)) < 0 ||
             set_item(dict, "note_played", PyBool_FromLong(track->note_played)) < 0 ||
             set_item(dict, "accumulator", PyFloat_FromDouble(track->accumulator)) < 0 ||
             set_item(dict, "tempo_factor", PyFloat_FromDouble(track->tempo_factor)) < 0 ||
             set_item(dict, "handlers", ints(track->handlers, JAI_INTERRUPTS_1)) < 0 ||
             set_item(dict, "routes", ints(track->routes, 2)) < 0 ||
             set_item(dict, "pan_types", ints(track->pan_types, 3)) < 0 ||
             set_item(dict, "parent_pan_types", ints(track->parent_pan_types, 3)) < 0;
    Py_XDECREF(oscillators);
    Py_XDECREF(reported);

    return failed ? -1 : 0;
}

static PyObject *track_of(JaiPlayerObject *player, int32_t slot)
{
    JaiCore *core = &player->core;
    JaiTrack *track = JAI_TRACK(core, slot);
    PyObject *dict = PyDict_New();
    if (dict == NULL) {
        return NULL;
    }

    const uint8_t *indexes = jai_path_of(core, track->path);
    PyObject *path = PyTuple_New(track->depth);
    for (int32_t index = 0; path != NULL && index < track->depth; index++) {
        PyObject *item = PyLong_FromLong(indexes[index]);
        if (item == NULL || PyTuple_SetItem(path, index, item) < 0) {
            Py_CLEAR(path);
        }
    }

    PyObject *slots = PyList_New(JAI_SLOTS);
    for (int index = 0; slots != NULL && index < JAI_SLOTS; index++) {
        PyObject *voice = voice_of(core, track->slots[index]);
        if (voice == NULL || PyList_SetItem(slots, index, voice) < 0) {
            Py_CLEAR(slots);
        }
    }

    PyObject *movers = PyList_New(JAI_MOVERS);
    for (int index = 0; movers != NULL && index < JAI_MOVERS; index++) {
        const JaiMover *mover = &track->movers[index];
        PyObject *item = Py_BuildValue("(ddL)", mover->value, mover->target, (long long)mover->ticks);
        if (item == NULL || PyList_SetItem(movers, index, item) < 0) {
            Py_CLEAR(movers);
        }
    }

    PyObject *timed = PyList_New(JAI_TIMED);
    for (int index = 0; timed != NULL && index < JAI_TIMED; index++) {
        const JaiTimed *param = &track->timed[index];
        PyObject *item = Py_BuildValue("(dddd)", param->value, param->target, param->duration, param->step);
        if (item == NULL || PyList_SetItem(timed, index, item) < 0) {
            Py_CLEAR(timed);
        }
    }

    int64_t envelopes[2] = {track->envelopes[0], track->envelopes[1]};
    PyObject *envelope_list = PyList_New(2);
    for (int index = 0; envelope_list != NULL && index < 2; index++) {
        PyObject *item = maybe(track->has_envelope[index], envelopes[index]);
        if (item == NULL || PyList_SetItem(envelope_list, index, item) < 0) {
            Py_CLEAR(envelope_list);
        }
    }

    int64_t parent = track->parent == JAI_NONE ? -1 : track->parent;
    int64_t children[JAI_CHILDREN];
    for (int index = 0; index < JAI_CHILDREN; index++) {
        children[index] = track->children[index];
    }

    int failed =
        path == NULL || slots == NULL || movers == NULL || timed == NULL || envelope_list == NULL ||
        set_item(dict, "slot", PyLong_FromLong(slot)) < 0 ||
        set_item(dict, "parent", PyLong_FromLongLong(parent)) < 0 ||
        PyDict_SetItemString(dict, "path", path) < 0 ||
        set_item(dict, "children", ints(children, JAI_CHILDREN)) < 0 ||
        PyDict_SetItemString(dict, "slots", slots) < 0 || PyDict_SetItemString(dict, "movers", movers) < 0 ||
        PyDict_SetItemString(dict, "timed", timed) < 0 ||
        PyDict_SetItemString(dict, "envelopes", envelope_list) < 0 ||
        set_item(dict, "is_open", PyBool_FromLong(track->is_open)) < 0 ||
        set_item(dict, "position", PyLong_FromLongLong((long long)track->position)) < 0 ||
        set_item(dict, "returns", ints(track->returns, JAI_STACK_DEPTH)) < 0 ||
        set_item(dict, "counts", ints(track->counts, JAI_STACK_DEPTH)) < 0 ||
        set_item(dict, "depth", PyLong_FromLong(track->stack_depth)) < 0 ||
        set_item(dict, "wait", PyLong_FromLongLong((long long)track->wait)) < 0 ||
        set_item(dict, "waits_for_note", PyBool_FromLong(track->waits_for_note)) < 0 ||
        set_item(dict, "interrupt_table", PyLong_FromLongLong((long long)track->interrupt_table)) < 0 ||
        set_item(dict, "interrupt_mask", PyLong_FromLongLong((long long)track->interrupt_mask)) < 0 ||
        set_item(dict, "interrupts", PyLong_FromLongLong((long long)track->interrupts)) < 0 ||
        set_item(dict, "interrupted_at", maybe(track->has_interrupted_at, track->interrupted_at)) < 0 ||
        set_item(dict, "timer_count", PyLong_FromLongLong((long long)track->timer_count)) < 0 ||
        set_item(dict, "timer", PyLong_FromLongLong((long long)track->timer)) < 0 ||
        set_item(dict, "timer_interval", PyLong_FromLongLong((long long)track->timer_interval)) < 0 ||
        set_item(dict, "registers", ints(track->registers, JAI_REGISTERS_1)) < 0 ||
        set_item(dict, "ports", ints(track->ports, JAI_PORTS)) < 0 ||
        set_item(dict, "imports", PyLong_FromLongLong((long long)track->imports)) < 0 ||
        set_item(dict, "exports", PyLong_FromLongLong((long long)track->exports)) < 0 ||
        set_item(dict, "movers_moving", PyBool_FromLong(track->movers_moving)) < 0 ||
        set_item(dict, "transpose", PyLong_FromLongLong((long long)track->transpose)) < 0 ||
        set_item(dict, "latest_key", PyLong_FromLongLong((long long)track->latest_key)) < 0 ||
        set_item(dict, "bend_sense", PyLong_FromLongLong((long long)track->bend_sense)) < 0 ||
        set_item(dict, "gate_rate", PyLong_FromLongLong((long long)track->gate_rate)) < 0 ||
        set_item(dict, "skip_samples", PyLong_FromLongLong((long long)track->skip_samples)) < 0 ||
        set_item(dict, "bank", PyLong_FromLongLong((long long)track->bank)) < 0 ||
        set_item(dict, "program", PyLong_FromLongLong((long long)track->program)) < 0 ||
        set_item(dict, "note_on_priority", PyLong_FromLongLong((long long)track->note_on_priority)) < 0 ||
        set_item(dict, "release_priority", PyLong_FromLongLong((long long)track->release_priority)) < 0 ||
        set_item(dict, "pan_power", PyFloat_FromDouble(track->pan_power)) < 0 ||
        set_item(dict, "direct_release", PyLong_FromLongLong((long long)track->direct_release)) < 0 ||
        set_item(dict, "vibrato_depth", PyFloat_FromDouble(track->vibrato_depth)) < 0 ||
        set_item(dict, "vibrato_rate", PyFloat_FromDouble(track->vibrato_rate)) < 0 ||
        set_item(dict, "tremolo_depth", PyFloat_FromDouble(track->tremolo_depth)) < 0 ||
        set_item(dict, "tremolo_rate", PyFloat_FromDouble(track->tremolo_rate)) < 0 ||
        set_item(dict, "vibrato_delay", PyLong_FromLongLong((long long)track->vibrato_delay)) < 0 ||
        set_item(dict, "tremolo_delay", PyLong_FromLongLong((long long)track->tremolo_delay)) < 0 ||
        set_item(dict, "adsr",
                 track->has_adsr
                     ? Py_BuildValue("(LLLL)", (long long)track->adsr[0], (long long)track->adsr[1],
                                     (long long)track->adsr[2], (long long)track->adsr[3])
                     : Py_NewRef(Py_None)) < 0 ||
        set_item(dict, "envelope_scales", floats(track->envelope_scales, 2)) < 0 ||
        set_item(dict, "mix", ints(track->mix, JAI_MIX_LINES)) < 0 ||
        set_item(dict, "fir", ints(track->fir, JAI_FILTER_TAPS)) < 0 ||
        set_item(dict, "iir", ints(track->iir, JAI_FILTER_TAPS)) < 0 ||
        set_item(dict, "filter_mode", PyLong_FromLongLong((long long)track->filter_mode)) < 0 ||
        set_item(dict, "iir_cutoff", PyLong_FromLongLong((long long)track->iir_cutoff)) < 0 ||
        set_item(dict, "muted", PyBool_FromLong(track->muted)) < 0 ||
        set_item(dict, "timebase", PyLong_FromLongLong((long long)track->timebase)) < 0 ||
        set_item(dict, "ticks_per_subframe", PyFloat_FromDouble(track->ticks_per_subframe)) < 0 ||
        set_item(dict, "tied", PyBool_FromLong(track->tied)) < 0 ||
        set_item(dict, "gate_release", maybe(track->has_gate_release, track->gate_release)) < 0 ||
        set_item(dict, "key_sweep", PyLong_FromLongLong((long long)track->key_sweep)) < 0;
    Py_XDECREF(path);
    Py_XDECREF(slots);
    Py_XDECREF(movers);
    Py_XDECREF(timed);
    Py_XDECREF(envelope_list);
    if (!failed && core->generation == JAI_GENERATION_1) {
        failed = add_generation_1(player, dict, track) < 0;
    }

    if (failed) {
        Py_DECREF(dict);
        return NULL;
    }

    return dict;
}

static int add_track(JaiPlayerObject *player, PyObject *list, PyObject *seen, int32_t slot)
{
    PyObject *key = PyLong_FromLong(slot);
    int known = key == NULL ? -1 : PySet_Contains(seen, key);
    int status = known < 0 ? -1 : 0;
    if (known == 0) {
        PyObject *track = track_of(player, slot);
        status = track == NULL || PySet_Add(seen, key) < 0 || PyList_Append(list, track) < 0 ? -1 : 0;
        Py_XDECREF(track);
    }

    Py_XDECREF(key);
    return status;
}

PyObject *jai_tracks(JaiPlayerObject *player)
{
    JaiCore *core = &player->core;
    PyObject *list = PyList_New(0);
    PyObject *seen = PySet_New(NULL);
    int failed = list == NULL || seen == NULL;
    size_t count = core->open_tracks.count;
    for (size_t place = 0; !failed && place < count; place++) {
        failed = add_track(player, list, seen, JAI_AT(core->open_tracks, int32_t, place)) < 0;
    }

    for (size_t place = 0; !failed && place <= count; place++) {
        int32_t slot =
            place < count ? JAI_TRACK(core, JAI_AT(core->open_tracks, int32_t, place))->parent : core->root;
        while (!failed && slot != JAI_NONE) {
            failed = add_track(player, list, seen, slot) < 0;
            slot = JAI_TRACK(core, slot)->parent;
        }
    }

    Py_XDECREF(seen);
    PyObject *result = failed ? NULL : Py_BuildValue("(Onl)", list, (Py_ssize_t)count, (long)core->root);
    Py_XDECREF(list);
    return result;
}

static PyObject *path_tuple(JaiCore *core, int32_t path)
{
    JaiPath *entry = JAI_PATH(core, path);
    const uint8_t *indexes = jai_path_of(core, path);
    PyObject *tuple = PyTuple_New(entry->depth);
    for (int32_t index = 0; tuple != NULL && index < entry->depth; index++) {
        PyObject *item = PyLong_FromLong(indexes[index]);
        if (item == NULL || PyTuple_SetItem(tuple, index, item) < 0) {
            Py_CLEAR(tuple);
        }
    }

    return tuple;
}

PyObject *jai_take_traced(JaiPlayerObject *player)
{
    JaiCore *core = &player->core;
    size_t count = core->traced.count;
    PyObject *list = PyList_New((Py_ssize_t)count);
    for (size_t index = 0; list != NULL && index < count; index++) {
        const JaiTraced *traced = &JAI_AT(core->traced, JaiTraced, index);
        PyObject *number = jai_track_number(core, traced->track);
        PyObject *path = number == NULL ? NULL : path_tuple(core, traced->track);
        PyObject *item = path == NULL ? NULL
                                      : Py_BuildValue("(NNLLnn)", number, path, (long long)traced->position,
                                                      (long long)traced->after, (Py_ssize_t)traced->first,
                                                      (Py_ssize_t)traced->last);
        if (item == NULL) {
            if (path == NULL) {
                Py_XDECREF(number);
            }

            Py_CLEAR(list);
        } else if (PyList_SetItem(list, (Py_ssize_t)index, item) < 0) {
            Py_CLEAR(list);
        }
    }

    if (list != NULL) {
        core->traced.count = 0;
    }

    return list;
}
