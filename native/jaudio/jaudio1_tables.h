#ifndef PYSAR_CORE_JAUDIO1_TABLES_H
#define PYSAR_CORE_JAUDIO1_TABLES_H


#define JAUDIO1_KEYS           128
#define JAUDIO1_KEY_OF_ONE     60
#define JAUDIO1_SEMITONE_STEPS 64

#define JAUDIO1_SINE_STEPS 256

typedef struct {
    float keys[JAUDIO1_KEYS];
    float semitone_steps[JAUDIO1_SEMITONE_STEPS];
    float sine[JAUDIO1_SINE_STEPS + 1];
} Jaudio1Tables;


void jaudio1_tables_build(void);
const Jaudio1Tables *jaudio1_tables(void);
float jaudio1_key_pitch(int key);
float jaudio1_bend_pitch(float semitones);
float jaudio1_sine(float share);

#endif
