#include "render/ratios.h"

#include <math.h>

#define PI 3.14159265358979323846

#define DB_MAX            6.0f
#define DB_STEPS          965
#define DB_ZERO_INDEX     904
#define DB_STEPS_PER_UNIT 10.0f
#define DB_STEPS_PER_TEN  200.0

#define PITCH_STEPS_PER_OCTAVE (PITCH_STEPS_PER_SEMITONE * SEMITONES_PER_OCTAVE)

#define PAN_STEPS          256
#define PAN_TABLES         3
#define PAN_SQRT           0
#define PAN_SINCOS         1
#define PAN_LINEAR         2
#define PAN_CURVES_A_TABLE 3
#define PAN_CURVES         (PAN_TABLES * PAN_CURVES_A_TABLE)
#define PAN_CENTER_FULL    1
#define PAN_CENTER_CLAMPED 2

#define PAN_GAIN_MAX 2.0f

static float decibel_ratios[DB_STEPS];
static float note_ratios[SEMITONES_PER_OCTAVE];
static float fine_ratios[PITCH_STEPS_PER_SEMITONE];
static float pan_gains[PAN_TABLES][PAN_STEPS + 1];

void ratios_build_tables(void)
{
    decibel_ratios[0] = 0;
    for (int i = 1; i < DB_STEPS; i++) {
        decibel_ratios[i] = (float)pow(10.0, (i - DB_ZERO_INDEX) / DB_STEPS_PER_TEN);
    }

    for (int i = 0; i < SEMITONES_PER_OCTAVE; i++) {
        note_ratios[i] = (float)pow(2.0, i / (double)SEMITONES_PER_OCTAVE);
    }

    for (int i = 0; i < PITCH_STEPS_PER_SEMITONE; i++) {
        fine_ratios[i] = (float)pow(2.0, i / (double)PITCH_STEPS_PER_OCTAVE);
    }

    for (int i = 0; i <= PAN_STEPS; i++) {
        double t = (double)i / PAN_STEPS;
        pan_gains[PAN_SQRT][i] = (float)sqrt(1 - t);
        pan_gains[PAN_SINCOS][i] = (float)cos(t * PI / 2);
        pan_gains[PAN_LINEAR][i] = (float)(1 - t);
    }
}

float ratios_decibel(float decibels)
{
    if (decibels < DB_MIN) {
        decibels = DB_MIN;
    } else if (decibels > DB_MAX) {
        decibels = DB_MAX;
    }

    return decibel_ratios[(int)(decibels * DB_STEPS_PER_UNIT) + DB_ZERO_INDEX];
}

float ratios_pitch(int pitch)
{
    float octave = 1.0f;
    while (pitch < 0) {
        pitch += PITCH_STEPS_PER_OCTAVE;
        octave *= 0.5f;
    }

    while (pitch >= PITCH_STEPS_PER_OCTAVE) {
        pitch -= PITCH_STEPS_PER_OCTAVE;
        octave *= 2.0f;
    }

    float ratio = octave;
    int note = pitch / PITCH_STEPS_PER_SEMITONE;
    int fine = pitch % PITCH_STEPS_PER_SEMITONE;
    if (note != 0) {
        ratio *= note_ratios[note];
    }

    if (fine != 0) {
        ratio *= fine_ratios[fine];
    }

    return ratio;
}

float ratios_pan(float pan, int curve)
{
    if (curve < 0 || curve >= PAN_CURVES) {
        curve = 0;
    }

    const float *gains = pan_gains[curve / PAN_CURVES_A_TABLE];
    int center_full = curve % PAN_CURVES_A_TABLE >= PAN_CENTER_FULL;
    int clamped = curve % PAN_CURVES_A_TABLE == PAN_CENTER_CLAMPED;

    if (!(pan > -1.0f)) {
        pan = -1.0f;
    } else if (pan > 1.0f) {
        pan = 1.0f;
    }

    float x = (pan + 1.0f) / 2.0f;
    float gain = gains[(int)(x * PAN_STEPS + 0.5f)];
    if (center_full) {
        gain /= gains[PAN_STEPS / 2];
    }

    float limit = clamped ? 1.0f : PAN_GAIN_MAX;
    return gain < 0 ? 0 : gain > limit ? limit : gain;
}

uint16_t ratios_dsp_value(float value, float scale)
{
    float scaled = value * scale;
    if (!(scaled > 0.0f)) {
        return 0;
    }

    return scaled >= DSP_VOLUME_MAX ? DSP_VOLUME_MAX : (uint16_t)scaled;
}
