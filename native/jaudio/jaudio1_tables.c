#include "jaudio/jaudio1_tables.h"
#include <math.h>

static const float KEY_PITCHES[JAUDIO1_KEYS] = {
    0.031250000f, 0.033108000f, 0.035076998f, 0.037161998f, 0.039372000f, 0.041712999f, 0.044194000f,
    0.046822000f, 0.049605999f, 0.052556000f, 0.055681000f, 0.058991998f, 0.062500000f, 0.066215999f,
    0.070153996f, 0.074325000f, 0.078745000f, 0.083426997f, 0.088388000f, 0.093644000f, 0.099212997f,
    0.105112000f, 0.111362000f, 0.117984000f, 0.125000000f, 0.132433000f, 0.140307990f, 0.148651000f,
    0.157490000f, 0.166855000f, 0.176777000f, 0.187288000f, 0.198424990f, 0.210224000f, 0.222725000f,
    0.235969000f, 0.250000000f, 0.264865990f, 0.280615990f, 0.297302000f, 0.314980000f, 0.333710000f,
    0.353553000f, 0.374576990f, 0.396849990f, 0.420448000f, 0.445448990f, 0.471937000f, 0.500000000f,
    0.529731990f, 0.561231000f, 0.594604000f, 0.629961000f, 0.667420000f, 0.707107000f, 0.749153970f,
    0.793700990f, 0.840897000f, 0.890899000f, 0.943875000f, 1.000000000f, 1.059463000f, 1.122462000f,
    1.189207000f, 1.259921000f, 1.334840000f, 1.414214000f, 1.498307000f, 1.587401000f, 1.681793000f,
    1.781798000f, 1.887749000f, 2.000000000f, 2.118926000f, 2.244924000f, 2.378413900f, 2.519841900f,
    2.669680000f, 2.828428000f, 2.996614900f, 3.174803000f, 3.363585900f, 3.563596000f, 3.775497900f,
    4.000000000f, 4.237853000f, 4.489849000f, 4.756828800f, 5.039684800f, 5.339360000f, 5.656855000f,
    5.993228900f, 6.349606000f, 6.727172900f, 7.127192000f, 7.550995800f, 8.000000000f, 8.475705000f,
    8.979697000f, 9.513657600f, 10.07937000f, 10.67872000f, 11.31371000f, 11.98645900f, 12.69921100f,
    13.45434600f, 14.25438300f, 15.10199300f, 16.00000000f, 16.95141000f, 17.95939400f, 19.02731500f,
    20.15873900f, 21.35744000f, 22.62742000f, 23.97291800f, 25.39842200f, 26.90869100f, 28.50876600f,
    30.20398500f, 32.00000000f, 33.90282000f, 35.91878900f, 38.05463000f, 40.31747800f, 42.71488000f,
    45.25484000f, 47.94583500f,
};
static const float SEMITONE_STEP_PITCHES[JAUDIO1_SEMITONE_STEPS] = {
    1.0000000f, 1.0009100f, 1.0018210f, 1.0027330f, 1.0036449f, 1.0045590f, 1.0054730f, 1.0063879f,
    1.0073040f, 1.0082200f, 1.0091380f, 1.0100560f, 1.0109750f, 1.0118960f, 1.0128160f, 1.0137380f,
    1.0146610f, 1.0155840f, 1.0165080f, 1.0174330f, 1.0183589f, 1.0192860f, 1.0202140f, 1.0211420f,
    1.0220710f, 1.0230020f, 1.0239330f, 1.0248640f, 1.0257970f, 1.0267310f, 1.0276650f, 1.0286000f,
    1.0295360f, 1.0304730f, 1.0314110f, 1.0323499f, 1.0332890f, 1.0342300f, 1.0351710f, 1.0361130f,
    1.0370560f, 1.0380000f, 1.0389440f, 1.0398900f, 1.0408360f, 1.0417830f, 1.0427310f, 1.0436800f,
    1.0446300f, 1.0455810f, 1.0465320f, 1.0474850f, 1.0484380f, 1.0493920f, 1.0503470f, 1.0513030f,
    1.0522600f, 1.0532170f, 1.0541760f, 1.0551350f, 1.0560950f, 1.0570560f, 1.0580180f, 1.0589809f,
};

#define HALF_PI 1.5707964f

static Jaudio1Tables tables;

void jaudio1_tables_build(void)
{
    for (int key = 0; key < JAUDIO1_KEYS; key++) {
        tables.keys[key] = KEY_PITCHES[key];
    }

    for (int step = 0; step < JAUDIO1_SEMITONE_STEPS; step++) {
        tables.semitone_steps[step] = SEMITONE_STEP_PITCHES[step];
    }

    for (int step = 0; step <= JAUDIO1_SINE_STEPS; step++) {
        float angle = (float)step * HALF_PI / (float)JAUDIO1_SINE_STEPS;
        tables.sine[step] = (float)sin((double)angle);
    }
}

const Jaudio1Tables *jaudio1_tables(void)
{
    return &tables;
}

float jaudio1_key_pitch(int key)
{
    key = key < 0 ? 0 : key >= JAUDIO1_KEYS ? JAUDIO1_KEYS - 1 : key;
    return tables.keys[key];
}

float jaudio1_bend_pitch(float semitones)
{
    if (!(semitones > -(float)JAUDIO1_KEYS)) {
        semitones = -(float)JAUDIO1_KEYS;
    } else if (semitones > (float)JAUDIO1_KEYS) {
        semitones = (float)JAUDIO1_KEYS;
    }

    int whole = (int)semitones;
    float fraction = semitones - (float)whole;
    if (semitones < 0.0f && fraction != 0.0f) {
        fraction += 1.0f;
        whole -= 1;
    }

    if (fraction >= 1.0f) {
        fraction -= 1.0f;
        whole += 1;
    }

    int step = (int)(fraction * (float)JAUDIO1_SEMITONE_STEPS);
    step = step < 0 ? 0 : step >= JAUDIO1_SEMITONE_STEPS ? JAUDIO1_SEMITONE_STEPS - 1 : step;
    return jaudio1_key_pitch(whole + JAUDIO1_KEY_OF_ONE) * tables.semitone_steps[step];
}

float jaudio1_sine(float share)
{
    float scaled = (float)JAUDIO1_SINE_STEPS * share;
    int step = !(scaled > 0.0f) ? 0 : scaled >= (float)JAUDIO1_SINE_STEPS ? JAUDIO1_SINE_STEPS : (int)scaled;
    return tables.sine[step];
}
