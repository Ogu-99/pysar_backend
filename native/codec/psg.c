#include "codec/psg.h"

#define NOISE_START    0x7FFF
#define NOISE_FEEDBACK 0x6000

void psg_noise(size_t count, int16_t *out)
{
    uint32_t state = NOISE_START;
    for (size_t i = 0; i < count; i++) {
        uint32_t carry = state & 1;
        state >>= 1;
        if (carry) {
            state ^= NOISE_FEEDBACK;
            out[i] = PSG_LOW;
        } else {
            out[i] = PSG_HIGH;
        }
    }
}
