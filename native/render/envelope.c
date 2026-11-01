#include "render/envelope.h"
#include <math.h>

#define LN10 2.30258509299404568402

#define ATTACK_STEPS    256
#define ATTACK_ROOT     5.0
#define FASTEST_ATTACKS 109

#define SUSTAIN_SCALE   400.0
#define LOWEST_SUSTAINS 2
#define SUSTAIN_0_LEVEL (-723.0f)
#define SUSTAIN_1_LEVEL (-722.0f)

#define LINEAR_FALL_BELOW 50

#define IMMEDIATE_FALL 65535.0f


#define ENVELOPE_START (-904.0f)

#define ATTACK_DONE (-1.0f / 32.0f)


static const int fastest_attack_steps[] = {0,  1,   5,   14,  26,  38,  51,  63,  73, 84,
                                           92, 100, 109, 116, 123, 127, 132, 137, 143};

static float attack_factors[ENVELOPE_MAX + 1];
static float sustain_levels[ENVELOPE_MAX + 1];

void envelope_build_tables(void)
{
    for (int attack = 0; attack <= ENVELOPE_MAX; attack++) {
        int steps = attack < FASTEST_ATTACKS ? ATTACK_STEPS - 1 - attack
                                             : fastest_attack_steps[ENVELOPE_MAX - attack];
        attack_factors[attack] = (float)pow((double)steps / ATTACK_STEPS, 1 / ATTACK_ROOT);
    }

    sustain_levels[0] = SUSTAIN_0_LEVEL;
    sustain_levels[1] = SUSTAIN_1_LEVEL;
    for (int sustain = LOWEST_SUSTAINS; sustain <= ENVELOPE_MAX; sustain++) {
        double share = sustain / (double)ENVELOPE_MAX;
        sustain_levels[sustain] = (float)floor(SUSTAIN_SCALE * log(share) / LN10 + 0.5);
    }
}

static float fall_rate(int value)
{
    if (value == ENVELOPE_MAX) {
        return IMMEDIATE_FALL;
    }

    if (value == ENVELOPE_MAX - 1) {
        return 120.0f / 5.0f;
    }

    if (value < LINEAR_FALL_BELOW) {
        return (float)(value * 2 + 1) / 128.0f / 5.0f;
    }

    return 60.0f / (float)(ENVELOPE_MAX - 1 - value) / 5.0f;
}

void envelope_set(Envelope *envelope, int attack, int hold, int decay, int sustain, int release)
{
    if (attack != ENVELOPE_KEEP) {
        envelope->attack_factor = attack_factors[attack & ENVELOPE_MAX];
    }

    if (hold != ENVELOPE_KEEP) {
        int steps = (hold & ENVELOPE_MAX) + 1;
        envelope->hold = steps * steps / 4;
    }

    if (decay != ENVELOPE_KEEP) {
        envelope->decay_rate = fall_rate(decay & ENVELOPE_MAX);
    }

    if (sustain != ENVELOPE_KEEP) {
        envelope->sustain_level = sustain_levels[sustain & ENVELOPE_MAX];
    }

    if (release != ENVELOPE_KEEP) {
        envelope->release_rate = fall_rate(release & ENVELOPE_MAX);
    }
}

void envelope_start(Envelope *envelope)
{
    envelope->status = ENVELOPE_ATTACK;
    envelope->value = ENVELOPE_START;
    envelope->hold_counter = 0;
    envelope_set(envelope, ENVELOPE_MAX, 0, ENVELOPE_MAX, ENVELOPE_MAX, ENVELOPE_MAX);
}

float envelope_decibels(const Envelope *envelope)
{
    if (envelope->status == ENVELOPE_ATTACK && envelope->attack_factor == 0.0f) {
        return 0.0f;
    }

    return envelope->value / ENVELOPE_STEPS_PER_DECIBEL;
}

static void envelope_decay(Envelope *envelope, int milliseconds)
{
    envelope->value -= envelope->decay_rate * (float)milliseconds;
    if (envelope->value < envelope->sustain_level) {
        envelope->value = envelope->sustain_level;
        envelope->status = ENVELOPE_SUSTAIN;
    }
}

void envelope_update(Envelope *envelope, int milliseconds)
{
    switch (envelope->status) {
        case ENVELOPE_ATTACK:
            for (int i = 0; i < milliseconds; i++) {
                envelope->value *= envelope->attack_factor;
                if (envelope->value > ATTACK_DONE) {
                    envelope->value = 0.0f;
                    envelope->status = ENVELOPE_HOLD;
                    envelope->hold_counter = envelope->hold;
                    break;
                }
            }

            break;

        case ENVELOPE_HOLD:
            if (milliseconds < envelope->hold_counter) {
                envelope->hold_counter -= milliseconds;
                break;
            }

            envelope->status = ENVELOPE_DECAY;
            envelope_decay(envelope, milliseconds - envelope->hold_counter);
            envelope->hold_counter = 0;
            break;

        case ENVELOPE_DECAY:
            envelope_decay(envelope, milliseconds);
            break;

        case ENVELOPE_SUSTAIN:
            break;

        case ENVELOPE_RELEASE:
            envelope->value -= envelope->release_rate * (float)milliseconds;
            break;
    }
}
