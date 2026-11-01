#ifndef PYSAR_CORE_ENVELOPE_H
#define PYSAR_CORE_ENVELOPE_H

// The value of an envelope counts steps of 0.1 dB, 0 for full volume.
#define ENVELOPE_STEPS_PER_DECIBEL 10.0f

#define ENVELOPE_MAX 127
// Leaves a part of the envelope as it is. Used for notes that continue
#define ENVELOPE_KEEP (-1)

typedef enum {
    ENVELOPE_ATTACK,
    ENVELOPE_HOLD,
    ENVELOPE_DECAY,
    ENVELOPE_SUSTAIN,
    ENVELOPE_RELEASE
} EnvelopeStatus;

typedef struct {
    EnvelopeStatus status;
    float value;
    float attack_factor;
    // In milliseconds
    int hold;
    int hold_counter;
    // In steps of 0.1 dB per millisecond
    float decay_rate;
    float sustain_level;
    float release_rate;
} Envelope;


void envelope_build_tables(void);
void envelope_start(Envelope *envelope);
void envelope_set(Envelope *envelope, int attack, int hold, int decay, int sustain, int release);
float envelope_decibels(const Envelope *envelope);
void envelope_update(Envelope *envelope, int milliseconds);

#endif
