#include "modules/rendering_engine.h"
#include <float.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#define ENVELOPE_PARTS      5
#define FIRST_WAVE_CAPACITY 16

#define DIRECT_RELEASE_MAX 0xFFFF
#define JAUDIO_KEY_MAX     0xFF
#define MOST_INPUT_GAIN    4.0
#define MOST_OUTPUT_GAIN   16.0

#define CAPSULE_NAME "pysar_core.rendering._engine.Engine"

//
// Arguments
//

Engine *render_module_enter(PyObject *capsule)
{
    Engine *self = PyCapsule_GetPointer(capsule, CAPSULE_NAME);
    if (self == NULL) {
        return NULL;
    }

    if (self->busy) {
        PyErr_SetString(PyExc_RuntimeError, "The engine is already in use");
        return NULL;
    }

    // Nested numeric conversions can call Python before rendering releases the GIL.
    self->busy = 1;
    return self;
}

PyObject *render_module_leave(Engine *self, PyObject *result)
{
    if (self != NULL) {
        self->busy = 0;
    }

    return result;
}

int render_module_check_float(double value, const char *what)
{
    if (!(fabs(value) <= (double)FLT_MAX)) {
        PyErr_Format(PyExc_ValueError, "The %s has to fit a 32-bit float", what);
        return -1;
    }

    return 0;
}

static int check_track(const Engine *self, int track)
{
    if (track < 0 || track >= render_track_count(self->engine)) {
        PyErr_Format(PyExc_ValueError, "There is no track %d", track);
        return -1;
    }

    return 0;
}

static int check_key(const Engine *self, int key, const char *what)
{
    int most = render_plays_jaudio(self->engine) ? JAUDIO_KEY_MAX : RENDER_KEY_MAX;
    if (key < 0 || key > most) {
        PyErr_Format(PyExc_ValueError, "The %s %d isn't a key from 0 to %d", what, key, most);
        return -1;
    }

    return 0;
}

static int parse_envelope(PyObject *envelope, RenderNote *note)
{
    int parts[ENVELOPE_PARTS];
    if (!PyArg_ParseTuple(envelope, "iiiii;The envelope has to be a tuple of 5 integers", &parts[0],
                          &parts[1], &parts[2], &parts[3], &parts[4])) {
        return -1;
    }

    for (int i = 0; i < ENVELOPE_PARTS; i++) {
        if (parts[i] < RENDER_KEEP || parts[i] > RENDER_ENVELOPE_MAX) {
            PyErr_Format(PyExc_ValueError, "Envelope values go from 0 to %d, or -1 to keep, not %d",
                         RENDER_ENVELOPE_MAX, parts[i]);
            return -1;
        }
    }

    note->attack = parts[0];
    note->hold = parts[1];
    note->decay = parts[2];
    note->sustain = parts[3];
    note->release = parts[4];
    return 0;
}

static int parse_sweep(PyObject *sweep, RenderNote *note)
{
    double pitch;
    int length;
    int automatic;
    if (!PyArg_ParseTuple(sweep,
                          "dip;The sweep has to be a tuple of its pitch, length and whether it's automatic",
                          &pitch, &length, &automatic)) {
        return -1;
    }

    if (render_module_check_float(pitch, "sweep pitch") < 0) {
        return -1;
    }

    if (length < 0) {
        PyErr_Format(PyExc_ValueError, "The sweep length %d is negative", length);
        return -1;
    }

    note->sweep_pitch = (float)pitch;
    note->sweep_length = length;
    note->sweep_auto = automatic;
    return 0;
}

static int parse_waves(Engine *self, PyObject *waves, RenderNote *note)
{
    int handles[RENDER_WAVE_CHANNELS];
    if (!PyArg_ParseTuple(waves, "i|i;The waves have to be a tuple of one or two wave numbers", &handles[0],
                          &handles[1])) {
        return -1;
    }

    int count = (int)PyTuple_Size(waves);
    note->channels = count;
    for (int channel = 0; channel < count; channel++) {
        if (handles[channel] < 0 || handles[channel] >= self->wave_count) {
            PyErr_Format(PyExc_ValueError, "There is no wave %d", handles[channel]);
            return -1;
        }

        note->waves[channel] = &self->waves[handles[channel]]->wave;
    }

    return 0;
}

//
// Functions
//

static void free_engine(PyObject *capsule)
{
    Engine *self = PyCapsule_GetPointer(capsule, CAPSULE_NAME);
    render_free(self->engine);
    for (Py_ssize_t i = 0; i < self->wave_count; i++) {
        free(self->waves[i]);
    }

    for (Py_ssize_t i = 0; i < self->table_count; i++) {
        free(self->tables[i]);
    }

    free(self->waves);
    free(self->tables);
    free(self);
}

static int check_system(const RenderSystem *system)
{
    if (render_module_check_float(system->sample_rate, "sample rate") < 0) {
        return -1;
    }

    if (!(system->sample_rate > 0)) {
        PyErr_SetString(PyExc_ValueError, "The sample rate has to be above 0");
        return -1;
    }

    if (system->frame_samples < 1 || system->frame_samples > RENDER_MAX_FRAME_SAMPLES) {
        PyErr_Format(PyExc_ValueError, "A frame has 1 to %d samples, not %d", RENDER_MAX_FRAME_SAMPLES,
                     system->frame_samples);
        return -1;
    }

    if (system->update_milliseconds < 1) {
        PyErr_SetString(PyExc_ValueError, "A frame has to move the voices on by 1 millisecond or more");
        return -1;
    }

    if (system->tracks < 0 || system->tracks > RENDER_MAX_TRACKS) {
        PyErr_Format(PyExc_ValueError, "An engine has up to %d tracks, not %d", RENDER_MAX_TRACKS,
                     system->tracks);
        return -1;
    }

    if (system->stop_release < 0 || system->stop_release > DIRECT_RELEASE_MAX) {
        PyErr_Format(PyExc_ValueError, "A direct release has 16 bits, not %d", system->stop_release);
        return -1;
    }

    return 0;
}

#define WII_SAMPLE_RATE         32000.0
#define WII_FRAME_SAMPLES       96
#define WII_UPDATE_MILLISECONDS 3

static PyObject *new_engine(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"volume",
                               "pan_mode",
                               "pan_curve",
                               "sample_rate",
                               "frame_samples",
                               "update_milliseconds",
                               "ramps_envelope",
                               "stops_when_envelope_silent",
                               "smooth_lfo",
                               "filters_follow_pitch",
                               "biquad_needs_value",
                               "known_resampling_filters",
                               "sinc_resampling",
                               "jaudio2_voices",
                               "jaudio1_voices",
                               "input_gain",
                               "output_gain",
                               "tracks",
                               "stop_release",
                               NULL};

    double volume = 1.0;
    double input_gain = 1.0;
    double output_gain = 1.0;
    int pan_mode = 0;
    int pan_curve = 0;
    RenderSystem system = {
        .sample_rate = WII_SAMPLE_RATE,
        .frame_samples = WII_FRAME_SAMPLES,
        .update_milliseconds = WII_UPDATE_MILLISECONDS,
        .ramps_envelope = 1,
        .tracks = RENDER_TRACKS,
    };
    if (!PyArg_ParseTupleAndKeywords(
            args, kwargs, "|diidiipppppppppddii:new", keywords, &volume, &pan_mode, &pan_curve,
            &system.sample_rate, &system.frame_samples, &system.update_milliseconds, &system.ramps_envelope,
            &system.stops_when_envelope_silent, &system.smooth_lfo, &system.filters_follow_pitch,
            &system.biquad_needs_value, &system.known_resampling_filters, &system.sinc_resampling,
            &system.jaudio, &system.jaudio1, &input_gain, &output_gain, &system.tracks,
            &system.stop_release) ||
        render_module_check_float(volume, "volume") < 0 || check_system(&system) < 0) {
        return NULL;
    }

    double most_output = system.jaudio1 ? MOST_OUTPUT_GAIN : MOST_OUTPUT_GAIN / 4;
    // The stored floats must stay below the fixed-point mixer's exclusive limits
    if (!(input_gain >= 0 && input_gain < MOST_INPUT_GAIN && output_gain >= 0 && output_gain < most_output &&
          (float)input_gain < MOST_INPUT_GAIN && (float)output_gain < most_output)) {
        PyErr_SetString(PyExc_ValueError, "The gains of the mixer are too large for its levels");
        return NULL;
    }

    system.jaudio = system.jaudio || system.jaudio1;
    system.input_gain = (float)input_gain;
    system.output_gain = (float)output_gain;

    Engine *self = calloc(1, sizeof(Engine));
    if (self == NULL) {
        return PyErr_NoMemory();
    }

    self->engine = render_new(&system);
    if (self->engine == NULL) {
        free(self);
        return PyErr_NoMemory();
    }

    render_set_sound(self->engine, (float)volume, pan_mode, pan_curve);
    PyObject *capsule = PyCapsule_New(self, CAPSULE_NAME, free_engine);
    if (capsule == NULL) {
        render_free(self->engine);
        free(self);
    }

    return capsule;
}

static size_t sample_count(const Py_buffer *samples)
{
    return (size_t)samples->len / sizeof(int16_t);
}

static int check_wave(const Py_buffer *samples, long long sample_rate)
{
    if (samples->len % (Py_ssize_t)sizeof(int16_t) != 0) {
        PyErr_SetString(PyExc_ValueError, "The samples have to be a whole number of 16-bit samples");
        return -1;
    }

    if (sample_count(samples) > UINT32_MAX) {
        PyErr_SetString(PyExc_ValueError, "The wave is too long");
        return -1;
    }

    if (sample_rate <= 0 || sample_rate > UINT32_MAX) {
        PyErr_Format(PyExc_ValueError, "The sample rate %lld isn't valid", sample_rate);
        return -1;
    }

    return 0;
}

static int parse_loop(PyObject *loop_start, const Py_buffer *samples, long long *loop)
{
    if (loop_start == Py_None) {
        return 0;
    }

    *loop = PyLong_AsLongLong(loop_start);
    if (*loop == -1 && PyErr_Occurred()) {
        return -1;
    }

    if (*loop < 0 || (unsigned long long)*loop >= sample_count(samples)) {
        PyErr_Format(PyExc_ValueError, "The loop start %lld isn't a sample of the wave", *loop);
        return -1;
    }

    return 0;
}

static int make_room(Engine *self)
{
    if (self->wave_count < self->wave_capacity) {
        return 0;
    }

    Py_ssize_t capacity = self->wave_capacity > 0 ? self->wave_capacity * 2 : FIRST_WAVE_CAPACITY;
    OwnedWave **waves = realloc(self->waves, (size_t)capacity * sizeof(OwnedWave *));
    if (waves == NULL) {
        PyErr_NoMemory();
        return -1;
    }

    self->waves = waves;
    self->wave_capacity = capacity;
    return 0;
}

static OwnedWave *new_wave(const Py_buffer *samples, long long loop, uint32_t sample_rate)
{
    size_t length = sample_count(samples);
    OwnedWave *owned = malloc(sizeof(OwnedWave) + length * sizeof(int16_t));
    if (owned == NULL) {
        return NULL;
    }

    if (length > 0) {
        memcpy(owned->samples, samples->buf, length * sizeof(int16_t));
    }

    owned->wave.samples = owned->samples;
    owned->wave.length = (uint32_t)length;
    owned->wave.loops = loop >= 0;
    owned->wave.loop_start = loop >= 0 ? (uint32_t)loop : 0;
    owned->wave.sample_rate = sample_rate;
    return owned;
}

static PyObject *add_wave(PyObject *module, PyObject *args, PyObject *kwargs)
{
    (void)module;
    static char *keywords[] = {"engine", "samples", "sample_rate", "loop_start", NULL};

    PyObject *capsule;
    Py_buffer samples;
    long long sample_rate;
    PyObject *loop_start = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "Oy*L|O:add_wave", keywords, &capsule, &samples,
                                     &sample_rate, &loop_start)) {
        return NULL;
    }

    PyObject *result = NULL;
    long long loop = -1;
    Engine *self = render_module_enter(capsule);
    if (self == NULL || check_wave(&samples, sample_rate) < 0 ||
        parse_loop(loop_start, &samples, &loop) < 0 || make_room(self) < 0) {
        goto done;
    }

    OwnedWave *owned = new_wave(&samples, loop, (uint32_t)sample_rate);
    if (owned == NULL) {
        PyErr_NoMemory();
        goto done;
    }

    result = PyLong_FromSsize_t(self->wave_count);
    if (result == NULL) {
        free(owned);
        goto done;
    }

    self->waves[self->wave_count++] = owned;

done:
    PyBuffer_Release(&samples);
    return render_module_leave(self, result);
}

static PyObject *note_on(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int voice;
    RenderNote note = {0};
    PyObject *waves;
    double tune;
    double volume;
    double pan;
    PyObject *envelope;
    PyObject *sweep;
    int interpolation = RENDER_POLYPHASE;
    if (!PyArg_ParseTuple(args, "OiiO!iidddO!O!|i:note_on", &capsule, &voice, &note.track, &PyTuple_Type,
                          &waves, &note.key, &note.original_key, &tune, &volume, &pan, &PyTuple_Type,
                          &envelope, &PyTuple_Type, &sweep, &interpolation)) {
        return NULL;
    }

    if (interpolation < RENDER_POLYPHASE || interpolation > RENDER_NO_INTERPOLATION) {
        PyErr_Format(PyExc_ValueError, "There is no interpolation %d", interpolation);
        return NULL;
    }

    note.interpolation = (RenderInterpolation)interpolation;

    Engine *self = render_module_enter(capsule);
    if (self == NULL || check_track(self, note.track) < 0 || check_key(self, note.key, "key") < 0 ||
        check_key(self, note.original_key, "original key") < 0 ||
        render_module_check_float(tune, "tune") < 0 || render_module_check_float(volume, "volume") < 0 ||
        render_module_check_float(pan, "pan") < 0 || parse_waves(self, waves, &note) < 0 ||
        parse_envelope(envelope, &note) < 0 || parse_sweep(sweep, &note) < 0) {
        return render_module_leave(self, NULL);
    }

    note.tune = (float)tune;
    note.volume = (float)volume;
    note.pan = (float)pan;
    return render_module_leave(self, PyBool_FromLong(render_note_on(self->engine, voice, &note) == 0));
}

static PyObject *continue_note(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int voice;
    RenderNote note = {0};
    double volume;
    PyObject *envelope;
    PyObject *sweep;
    if (!PyArg_ParseTuple(args, "OiidO!O!:continue_note", &capsule, &voice, &note.key, &volume, &PyTuple_Type,
                          &envelope, &PyTuple_Type, &sweep)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL || check_key(self, note.key, "key") < 0 ||
        render_module_check_float(volume, "volume") < 0 || parse_envelope(envelope, &note) < 0 ||
        parse_sweep(sweep, &note) < 0) {
        return render_module_leave(self, NULL);
    }

    note.volume = (float)volume;
    render_note_continue(self->engine, voice, &note);
    return render_module_leave(self, Py_NewRef(Py_None));
}

static PyObject *release(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int voice;
    int envelope_release = RENDER_KEEP;
    if (!PyArg_ParseTuple(args, "Oi|i:release", &capsule, &voice, &envelope_release)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    int most = render_plays_jaudio(self->engine) ? DIRECT_RELEASE_MAX : RENDER_ENVELOPE_MAX;
    if (envelope_release < RENDER_KEEP || envelope_release > most) {
        PyErr_Format(PyExc_ValueError, "A release goes from 0 to %d, or -1 to keep, not %d", most,
                     envelope_release);
        return render_module_leave(self, NULL);
    }

    render_release(self->engine, voice, envelope_release);
    return render_module_leave(self, Py_NewRef(Py_None));
}

static PyObject *stop(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int voice;
    if (!PyArg_ParseTuple(args, "Oi:stop", &capsule, &voice)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    render_stop(self->engine, voice);
    return render_module_leave(self, Py_NewRef(Py_None));
}

static PyObject *set_track(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int track;
    int parameter;
    int value;
    int lfo = 0;
    if (!PyArg_ParseTuple(args, "Oiii|i:set_track", &capsule, &track, &parameter, &value, &lfo)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL || check_track(self, track) < 0) {
        return render_module_leave(self, NULL);
    }

    if (parameter < 0 || parameter >= RENDER_TRACK_PARAMETERS) {
        PyErr_Format(PyExc_ValueError, "There is no track parameter %d", parameter);
        return render_module_leave(self, NULL);
    }

    // The mix lines of JaiSeq's tracks are numbered like LFOs
    int lfos = parameter == RENDER_JAI_MIX ? RENDER_JAI_MIX_LINES : RENDER_LFOS;
    if (lfo < 0 || lfo >= lfos) {
        PyErr_Format(PyExc_ValueError, "There is no %s %d", lfos == RENDER_LFOS ? "LFO" : "mix line", lfo);
        return render_module_leave(self, NULL);
    }

    render_set_track(self->engine, track, (RenderTrackParameter)parameter, lfo, value);
    return render_module_leave(self, Py_NewRef(Py_None));
}

static PyObject *set_main_volume(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    int value;
    if (!PyArg_ParseTuple(args, "Oi:set_main_volume", &capsule, &value)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    render_set_main_volume(self->engine, value);
    return render_module_leave(self, Py_NewRef(Py_None));
}

static PyObject *tick(PyObject *module, PyObject *capsule)
{
    (void)module;

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    render_tick(self->engine);
    return render_module_leave(self, Py_NewRef(Py_None));
}

static PyObject *ticks_sweep(PyObject *module, PyObject *capsule)
{
    (void)module;

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    return render_module_leave(self, PyBool_FromLong(render_ticks_sweep(self->engine)));
}

static PyObject *sounding(PyObject *module, PyObject *capsule)
{
    (void)module;

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    return render_module_leave(self, PyLong_FromLong(render_sounding(self->engine)));
}

// Return a list of the voices of notes that stopped sounding.
static PyObject *voice_list(const int *ended, uint32_t count)
{
    PyObject *voices = PyList_New((Py_ssize_t)count);
    for (uint32_t i = 0; voices != NULL && i < count; i++) {
        PyObject *voice = PyLong_FromLong(ended[i]);
        if (voice == NULL) {
            Py_CLEAR(voices);
            break;
        }

        PyList_SetItem(voices, (Py_ssize_t)i, voice); // steals the reference
    }

    return voices;
}

static PyObject *render(PyObject *module, PyObject *args)
{
    (void)module;

    PyObject *capsule;
    Py_ssize_t frames;
    int until_silent = 0;
    if (!PyArg_ParseTuple(args, "On|p:render", &capsule, &frames, &until_silent)) {
        return NULL;
    }

    Engine *self = render_module_enter(capsule);
    if (self == NULL) {
        return NULL;
    }

    const Py_ssize_t samples = render_frame_samples(self->engine);
    const Py_ssize_t frame_size = RENDER_OUTPUT_CHANNELS * samples * (Py_ssize_t)sizeof(float);
    if (frames < 0 || frames > UINT32_MAX || frames > PY_SSIZE_T_MAX / frame_size) {
        PyErr_Format(PyExc_ValueError, "Can't render %zd frames", frames);
        return render_module_leave(self, NULL);
    }

    PyObject *audio = PyBytes_FromStringAndSize(NULL, frames * frame_size);
    if (audio == NULL) {
        return render_module_leave(self, NULL);
    }

    float *out = (float *)PyBytes_AsString(audio);
    int ended[RENDER_MAX_VOICES];
    uint32_t ended_count;
    uint32_t rendered;

    Py_BEGIN_ALLOW_THREADS
    rendered = render_frames(self->engine, out, (uint32_t)frames, until_silent, ended, &ended_count);
    Py_END_ALLOW_THREADS

    // Bytes objects can't shrink in the limited API so a shorter result is a copy
    if (rendered < frames) {
        PyObject *shorter = PyBytes_FromStringAndSize((const char *)out, rendered * frame_size);
        Py_DECREF(audio);
        if (shorter == NULL) {
            return render_module_leave(self, NULL);
        }

        audio = shorter;
    }

    PyObject *voices = voice_list(ended, ended_count);
    if (voices == NULL) {
        Py_DECREF(audio);
        return render_module_leave(self, NULL);
    }

    return render_module_leave(self, Py_BuildValue("(NN)", audio, voices));
}

typedef struct {
    float *samples;
    double start;
    double end;
} MixPart;

static PyObject *mix_float(PyObject *module, PyObject *args)
{
    (void)module;
    PyObject *parts;
    Py_ssize_t samples;
    if (!PyArg_ParseTuple(args, "On:mix_float", &parts, &samples)) {
        return NULL;
    }
    if (samples < 0 || samples > PY_SSIZE_T_MAX / (2 * (Py_ssize_t)sizeof(float))) {
        PyErr_SetString(PyExc_ValueError, "Invalid stereo sample count");
        return NULL;
    }
    Py_ssize_t count = PySequence_Size(parts);
    if (count < 0) {
        return NULL;
    }
    if (count > 1024) {
        PyErr_SetString(PyExc_ValueError, "Too many mixer inputs");
        return NULL;
    }
    Py_ssize_t size = samples * 2 * (Py_ssize_t)sizeof(float);
    MixPart *inputs = calloc((size_t)(count ? count : 1), sizeof(MixPart));
    if (inputs == NULL) {
        return PyErr_NoMemory();
    }
    PyObject *result = NULL;
    for (Py_ssize_t i = 0; i < count; i++) {
        PyObject *item = PySequence_GetItem(parts, i);
        if (item == NULL) {
            goto done;
        }
        if (!PyTuple_Check(item)) {
            Py_DECREF(item);
            PyErr_SetString(PyExc_TypeError, "A mixer input has to be a tuple of samples and two gains");
            goto done;
        }
        Py_buffer buffer;
        int ok = PyArg_ParseTuple(item, "y*dd", &buffer, &inputs[i].start, &inputs[i].end);
        Py_DECREF(item);
        if (!ok) {
            goto done;
        }
        if (buffer.len != size || !isfinite(inputs[i].start) || !isfinite(inputs[i].end) ||
            inputs[i].start < 0 || inputs[i].end < 0) {
            PyBuffer_Release(&buffer);
            PyErr_SetString(PyExc_ValueError,
                            "Mixer inputs need equal stereo lengths and finite nonnegative gains");
            goto done;
        }
        inputs[i].samples = malloc((size_t)(size ? size : 1));
        if (inputs[i].samples == NULL) {
            PyBuffer_Release(&buffer);
            PyErr_NoMemory();
            goto done;
        }

        memcpy(inputs[i].samples, buffer.buf, (size_t)size);
        PyBuffer_Release(&buffer);
    }
    result = PyBytes_FromStringAndSize(NULL, size);
    if (result != NULL) {
        float *out = (float *)PyBytes_AsString(result);
        memset(out, 0, (size_t)size);
        Py_BEGIN_ALLOW_THREADS
        for (Py_ssize_t i = 0; i < count; i++) {
            const MixPart *part = &inputs[i];
            for (Py_ssize_t j = 0; j < samples; j++) {
                double gain = part->start + (part->end - part->start) * (double)j / (double)samples;
                out[j * 2] += (float)(part->samples[j * 2] * gain);
                out[j * 2 + 1] += (float)(part->samples[j * 2 + 1] * gain);
            }
        }
        Py_END_ALLOW_THREADS
    }
done:
    for (Py_ssize_t i = 0; i < count; i++) {
        free(inputs[i].samples);
    }
    free(inputs);
    return result;
}

//
// Module
//

static PyMethodDef methods[] = {
    {"new", (PyCFunction)(void (*)(void))new_engine, METH_VARARGS | METH_KEYWORDS, NULL},
    {"add_wave", (PyCFunction)(void (*)(void))add_wave, METH_VARARGS | METH_KEYWORDS, NULL},
    {"note_on", note_on, METH_VARARGS, NULL},
    {"continue_note", continue_note, METH_VARARGS, NULL},
    {"release", release, METH_VARARGS, NULL},
    {"stop", stop, METH_VARARGS, NULL},
    {"set_track", set_track, METH_VARARGS, NULL},
    {"add_table", render_module_add_table, METH_VARARGS, NULL},
    {"set_oscillators", render_module_set_oscillators, METH_VARARGS, NULL},
    {"set_main_volume", set_main_volume, METH_VARARGS, NULL},
    {"tick", tick, METH_O, NULL},
    {"ticks_sweep", ticks_sweep, METH_O, NULL},
    {"sounding", sounding, METH_O, NULL},
    {"set_track_oscillator", render_module_set_track_oscillator, METH_VARARGS, NULL},
    {"end_track", render_module_end_track, METH_VARARGS, NULL},
    {"jaudio2_tables", render_module_jaudio2_tables, METH_NOARGS, NULL},
    {"jaudio1_tables", render_module_jaudio1_tables, METH_NOARGS, NULL},
    {"render", render, METH_VARARGS, NULL},
    {"mix_float", mix_float, METH_VARARGS, NULL},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_definition = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "pysar_core.rendering._engine",
    .m_size = 0,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__engine(void)
{
    return PyModuleDef_Init(&module_definition);
}
