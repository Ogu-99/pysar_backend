#ifndef PYSAR_CORE_BIQUAD_H
#define PYSAR_CORE_BIQUAD_H

enum {
    BIQUAD_NONE,
    BIQUAD_LPF,
    BIQUAD_HPF,
    BIQUAD_BPF512,
    BIQUAD_BPF1024,
    BIQUAD_BPF2048,
    BIQUAD_TYPES
};

typedef struct {
    int type;
    float value;
    int on;
    float b0, b1, b2, a1, a2;
} Biquad;

int biquad_set(Biquad *filter, int type, float value);

#endif
