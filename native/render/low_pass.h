#ifndef PYSAR_CORE_LOW_PASS_H
#define PYSAR_CORE_LOW_PASS_H

typedef struct {
    int on;
    int frequency;
    float a0;
    float b0;
} LowPass;


#define LOW_PASS_OFF 16000

int low_pass_frequency(float scale);
int low_pass_set(LowPass *filter, int frequency);

#endif
