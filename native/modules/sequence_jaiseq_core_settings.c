#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"
#include "modules/sequence_jaiseq_core.h"

#define RANDOM_MASK 0xFFFFFFFFu

static PyObject *setting(PyObject *settings, const char *name)
{
    PyObject *value = PyDict_GetItemString(settings, name);
    if (value == NULL) {
        PyErr_Format(PyExc_KeyError, "missing player setting '%s'", name);
    }

    return value;
}

static int integer_setting(PyObject *settings, const char *name, int64_t *value)
{
    PyObject *item = setting(settings, name);
    if (item == NULL) {
        return -1;
    }

    *value = (int64_t)PyLong_AsLongLong(item);
    return *value == -1 && PyErr_Occurred() ? -1 : 0;
}

static int read_dialect(JaiDialect *dialect, PyObject *settings)
{
    PyObject *header = setting(settings, "dialect");
    PyObject *info = setting(settings, "dialect_info");
    if (header == NULL || info == NULL) {
        return -1;
    }

    if (!PyTuple_Check(header)) {
        PyErr_Format(PyExc_TypeError, "dialect must be a tuple, got %R", header);
        return -1;
    }

    int values[10];
    if (!PyArg_ParseTuple(header, "iiiiiiiiii", &values[0], &values[1], &values[2], &values[3], &values[4], &values[5],
                          &values[6], &values[7], &values[8], &values[9])) {
        return -1;
    }

    for (int index = 0; index < 6; index += 2) {
        if (values[index] < 0 || values[index] > values[index + 1] || values[index + 1] > 256) {
            PyErr_Format(PyExc_ValueError,
                         "dialect range %d must satisfy 0 <= start <= stop <= 256, got start=%d stop=%d", index / 2,
                         values[index], values[index + 1]);
            return -1;
        }
    }

    if (values[6] < 0 || values[6] > 255) {
        PyErr_Format(PyExc_ValueError, "dialect first_opcode must be 0..255, got %d", values[6]);
        return -1;
    }

    if (values[7] < 0 || values[7] > 256) {
        PyErr_Format(PyExc_ValueError, "dialect extended_count must be 0..256, got %d", values[7]);
        return -1;
    }

    if (values[8] < 0 || values[8] > 9) {
        PyErr_Format(PyExc_ValueError, "dialect variable_length_bytes must be 0..9, got %d", values[8]);
        return -1;
    }

    if (values[9] < 0) {
        PyErr_Format(PyExc_ValueError, "dialect printf_buffer must be nonnegative, got %d", values[9]);
        return -1;
    }

    dialect->notes_start = values[0];
    dialect->notes_stop = values[1];
    dialect->note_offs_start = values[2];
    dialect->note_offs_stop = values[3];
    dialect->prefixes_start = values[4];
    dialect->prefixes_stop = values[5];
    dialect->first_opcode = values[6];
    dialect->extended_count = values[7];
    dialect->variable_length_bytes = values[8];
    dialect->printf_buffer = values[9];
    char *bytes;
    Py_ssize_t size;
    if (PyBytes_AsStringAndSize(info, &bytes, &size) < 0) {
        return -1;
    }

    if (size != 256 * (2 + JAI_MAX_OPERANDS)) {
        PyErr_Format(PyExc_ValueError, "dialect_info must contain %d bytes for 256 opcodes, got %zd",
                     256 * (2 + JAI_MAX_OPERANDS), size);
        return -1;
    }

    for (int opcode = 0; opcode < 256; opcode++) {
        const uint8_t *entry = (const uint8_t *)bytes + opcode * (2 + JAI_MAX_OPERANDS);
        if (entry[0] > JAI_LAYOUT_CUSTOM || entry[1] > JAI_MAX_OPERANDS) {
            PyErr_Format(PyExc_ValueError,
                         "dialect opcode %d exceeds layout %d or operand count %d: layout=%d count=%d", opcode,
                         JAI_LAYOUT_CUSTOM, JAI_MAX_OPERANDS, entry[0], entry[1]);
            return -1;
        }

        for (int index = 0; index < entry[1]; index++) {
            if (entry[index + 2] > JAI_REGISTER) {
                PyErr_Format(PyExc_ValueError, "dialect opcode %d operand %d kind must be 0..%d, got %d", opcode, index,
                             JAI_REGISTER, entry[index + 2]);
                return -1;
            }
        }

        JaiInfo *item = &dialect->info[opcode];
        item->layout = entry[0];
        item->count = entry[1];
        memcpy(item->kinds, entry + 2, JAI_MAX_OPERANDS);
    }

    return 0;
}

static int read_paths(JaiCore *core, PyObject *settings)
{
    PyObject *muted = setting(settings, "muted");
    if (muted == NULL) {
        return -1;
    }

    Py_ssize_t count = PySequence_Size(muted);
    for (Py_ssize_t index = 0; index < count; index++) {
        PyObject *path = PySequence_GetItem(muted, index);
        if (path == NULL) {
            return -1;
        }

        char *bytes;
        Py_ssize_t size;
        int status = PyBytes_AsStringAndSize(path, &bytes, &size);
        uint64_t *entry = status < 0 ? NULL : jai_array_push(&core->muted_paths);
        if (entry != NULL) {
            entry[0] = core->muted_bytes.size;
            entry[1] = (uint64_t)size;
            status = jai_bytes_append(&core->muted_bytes, bytes, (size_t)size);
        }

        Py_DECREF(path);
        if (status < 0 || entry == NULL) {
            if (!PyErr_Occurred()) {
                PyErr_NoMemory();
            }

            return -1;
        }
    }

    return count < 0 ? -1 : 0;
}

static int read_pair(PyObject *pair, long long *key, long long *value)
{
    if (!PyTuple_Check(pair)) {
        PyErr_Format(PyExc_TypeError, "expected a key/value tuple, got %R", pair);
        return -1;
    }

    return PyArg_ParseTuple(pair, "LL", key, value) ? 0 : -1;
}

static int read_pairs(PyObject *settings, const char *name, int64_t *keys, int64_t *values, int64_t most,
                      int64_t *count)
{
    PyObject *pairs = setting(settings, name);
    if (pairs == NULL) {
        return -1;
    }

    Py_ssize_t size = PySequence_Size(pairs);
    if (size < 0 || size > most) {
        if (!PyErr_Occurred()) {
            PyErr_Format(PyExc_ValueError, "setting '%s' accepts at most %lld entries, got %zd", name, (long long)most,
                         size);
        }

        return -1;
    }

    for (Py_ssize_t index = 0; index < size; index++) {
        PyObject *pair = PySequence_GetItem(pairs, index);
        long long key, value;
        int status = pair == NULL ? -1 : read_pair(pair, &key, &value);
        Py_XDECREF(pair);
        if (status < 0) {
            return -1;
        }

        keys[index] = key;
        values[index] = value;
    }

    *count = size;
    return 0;
}

static int read_request(JaiCore *core, PyObject *settings);
static int read_starts(JaiCore *core, PyObject *settings);

int jai_read_settings(JaiPlayerObject *player, PyObject *settings)
{
    JaiCore *core = &player->core;
    int64_t generation;
    if (integer_setting(settings, "generation", &generation) < 0) {
        return -1;
    }

    if (generation != JAI_GENERATION_1 && generation != JAI_GENERATION_2) {
        PyErr_Format(PyExc_ValueError, "generation must be 1 or 2, got %lld", (long long)generation);
        return -1;
    }

    jai_core_init(core, (int)generation);
    PyObject *data = setting(settings, "data");
    if (data == NULL || !PyBytes_Check(data)) {
        if (!PyErr_Occurred()) {
            PyErr_Format(PyExc_TypeError, "player data must be bytes, got %R", data);
        }

        return -1;
    }

    core->data_object = Py_NewRef(data);
    core->data = (const uint8_t *)PyBytes_AsString(data);
    core->size = (int64_t)PyBytes_Size(data);
    PyObject *voices = setting(settings, "voices");
    PyObject *command_at = setting(settings, "command_at");
    PyObject *random = setting(settings, "random");
    PyObject *subframe = setting(settings, "subframe_seconds");
    if (voices == NULL || command_at == NULL || random == NULL || subframe == NULL) {
        return -1;
    }

    core->voice_model = Py_NewRef(voices);
    player->command_at = Py_NewRef(command_at);
    player->random = random == Py_None ? NULL : Py_NewRef(random);
    core->subframe_seconds = PyFloat_AsDouble(subframe);
    if (core->subframe_seconds == -1.0 && PyErr_Occurred()) {
        return -1;
    }

    if (!isfinite(core->subframe_seconds) || core->subframe_seconds <= 0.0) {
        PyErr_Format(PyExc_ValueError, "subframe_seconds must be finite and positive, got %R", subframe);
        return -1;
    }

    int64_t no_instruments, ends_reported, start;
    if (read_dialect(&core->dialect, settings) < 0 || read_paths(core, settings) < 0 ||
        integer_setting(settings, "no_instruments", &no_instruments) < 0 ||
        integer_setting(settings, "ends_reported", &ends_reported) < 0 ||
        integer_setting(settings, "voice_limit", &core->voice_limit) < 0 ||
        integer_setting(settings, "start", &start) < 0 ||
        read_pairs(settings, "ports", core->port_numbers, core->port_values, JAI_PORTS, &core->port_count) < 0) {
        return -1;
    }

    core->no_instruments = no_instruments != 0;
    core->ends_reported = ends_reported != 0;
    core->start_position = start;
    PyObject *answers = setting(settings, "sync_answers");
    if (answers == NULL) {
        return -1;
    }

    if (answers != Py_None) {
        core->has_sync = 1;
        Py_ssize_t count = PySequence_Size(answers);
        for (Py_ssize_t index = 0; index < count; index++) {
            PyObject *pair = PySequence_GetItem(answers, index);
            long long key, value;
            int status = pair == NULL ? -1 : read_pair(pair, &key, &value);
            Py_XDECREF(pair);
            if (status < 0) {
                return -1;
            }

            if (jai_int_map_set(&core->sync_answers, key, value) < 0) {
                PyErr_NoMemory();
                return -1;
            }
        }

        if (count < 0) {
            return -1;
        }
    }

    if (generation == JAI_GENERATION_1) {
        core->clock_free = 1;
        if (jai1_init_tables(core) < 0 || read_request(core, settings) < 0 || read_starts(core, settings) < 0) {
            if (!PyErr_Occurred()) {
                PyErr_NoMemory();
            }

            return -1;
        }
    }

    return 0;
}

static int read_request(JaiCore *core, PyObject *settings)
{
    PyObject *request = setting(settings, "request");
    core->request_path_id = -1;
    if (request == NULL || request == Py_None) {
        return request == NULL ? -1 : 0;
    }

    if (!PyTuple_Check(request)) {
        PyErr_Format(PyExc_TypeError, "player request must be a tuple, got %R", request);
        return -1;
    }

    PyObject *path, *ports, *done;
    if (!PyArg_ParseTuple(request, "SOO", &path, &ports, &done)) {
        return -1;
    }

    char *indexes;
    Py_ssize_t depth;
    if (PyBytes_AsStringAndSize(path, &indexes, &depth) < 0) {
        return -1;
    }

    if (depth > INT32_MAX) {
        PyErr_Format(PyExc_OverflowError, "request path exceeds %d track indexes, got %zd", INT32_MAX, depth);
        return -1;
    }

    if (jai_bytes_append(&core->request_path, indexes, (size_t)depth) < 0) {
        return -1;
    }

    int reachable = 1;
    for (Py_ssize_t index = 0; index < depth; index++) {
        reachable = reachable && (uint8_t)indexes[index] < JAI_CHILDREN;
    }

    if (reachable) {
        core->request_path_id = jai_path_id(core, (const uint8_t *)indexes, (int32_t)depth);
        if (core->request_path_id < 0) {
            return -1;
        }
    }

    core->has_request = 1;
    Py_ssize_t count = PySequence_Size(ports);
    if (count < 0 || count > 64) {
        if (!PyErr_Occurred()) {
            PyErr_Format(PyExc_ValueError, "request accepts at most 64 ports, got %zd", count);
        }

        return -1;
    }

    for (Py_ssize_t index = 0; index < count; index++) {
        PyObject *pair = PySequence_GetItem(ports, index);
        long long port, value;
        int status = pair == NULL ? -1 : read_pair(pair, &port, &value);
        Py_XDECREF(pair);
        if (status < 0) {
            return -1;
        }

        core->request_port_numbers[index] = port;
        core->request_port_values[index] = value;
    }

    core->request_port_count = count;
    if (done != Py_None) {
        long long port, value;
        if (read_pair(done, &port, &value) < 0) {
            return -1;
        }

        core->has_request_done = 1;
        core->request_done_port = port;
        core->request_done_value = value;
    }

    return 0;
}

static int read_starts(JaiCore *core, PyObject *settings)
{
    PyObject *starts = setting(settings, "starts");
    PyObject *commands = setting(settings, "starts_commands");
    char *places, *flags;
    Py_ssize_t size, count;
    if (starts == NULL || commands == NULL || PyBytes_AsStringAndSize(starts, &places, &size) < 0 ||
        PyBytes_AsStringAndSize(commands, &flags, &count) < 0) {
        return -1;
    }

    if (size % (Py_ssize_t)sizeof(int64_t) != 0 || size / (Py_ssize_t)sizeof(int64_t) != count) {
        PyErr_Format(PyExc_ValueError, "starts requires %zd bytes for %zd item kinds, got %zd",
                     count * (Py_ssize_t)sizeof(int64_t), count, size);
        return -1;
    }

    core->start_count = count;
    if (count) {
        core->starts = malloc((size_t)size);
        core->starts_commands = malloc((size_t)count);
        if (core->starts == NULL || core->starts_commands == NULL) {
            PyErr_NoMemory();
            return -1;
        }

        memcpy(core->starts, places, (size_t)size);
        memcpy(core->starts_commands, flags, (size_t)count);
    }

    return 0;
}

static int read_signed(PyObject *object, const char *name, int64_t *value)
{
    PyObject *item = PyObject_GetAttrString(object, name);
    if (item == NULL) {
        return -1;
    }

    *value = (int64_t)PyLong_AsLongLong(item);
    Py_DECREF(item);
    return *value == -1 && PyErr_Occurred() ? -1 : 0;
}

static int write_signed(PyObject *object, const char *name, int64_t value)
{
    PyObject *item = PyLong_FromLongLong((long long)value);
    int status = item == NULL ? -1 : PyObject_SetAttrString(object, name, item);
    Py_XDECREF(item);
    return status;
}

int jai_read_random(JaiPlayerObject *player)
{
    if (player->random == NULL) {
        return 0;
    }

    if (player->core.generation == JAI_GENERATION_1) {
        return read_signed(player->random, "v0", &player->core.random_v0) < 0 ||
                       read_signed(player->random, "v1", &player->core.random_v1) < 0
                   ? -1
                   : 0;
    }

    PyObject *state = PyObject_GetAttr(player->random, jai_python.names[NAME_STATE]);
    if (state == NULL) {
        return -1;
    }

    unsigned long long value = PyLong_AsUnsignedLongLongMask(state);
    Py_DECREF(state);
    if (PyErr_Occurred()) {
        return -1;
    }

    player->core.random_state = (uint32_t)(value & RANDOM_MASK);
    return 0;
}

int jai_write_random(JaiPlayerObject *player)
{
    if (player->random == NULL) {
        return 0;
    }

    if (player->core.generation == JAI_GENERATION_1) {
        return write_signed(player->random, "v0", player->core.random_v0) < 0 ||
                       write_signed(player->random, "v1", player->core.random_v1) < 0
                   ? -1
                   : 0;
    }

    PyObject *state = PyLong_FromUnsignedLong(player->core.random_state);
    int status = state == NULL ? -1 : PyObject_SetAttr(player->random, jai_python.names[NAME_STATE], state);
    Py_XDECREF(state);
    return status;
}
