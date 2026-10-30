#ifndef PYSAR_CORE_IMA_ADPCM_H
#define PYSAR_CORE_IMA_ADPCM_H

#include <stddef.h>
#include <stdint.h>

#define IMA_ADPCM_HEADER_SIZE 4


#define IMA_ADPCM_MAX_INDEX        88
#define IMA_ADPCM_MAX_HEADER_INDEX 127


typedef struct {
    int32_t sample;
    int32_t index;
} ImaAdpcmState;


size_t ima_adpcm_needed_size(size_t start_sample, size_t sample_count);
void ima_adpcm_read_header(const uint8_t *header, ImaAdpcmState *state);


int ima_adpcm_decode(const uint8_t *codes, size_t codes_size, size_t sample_count, size_t start_sample,
                     ImaAdpcmState *state, int16_t *out);


size_t ima_adpcm_blocks_size(size_t sample_count, size_t block_samples);
int ima_adpcm_encode_blocks(const int16_t *samples, size_t sample_count, size_t block_samples, int closely,
                            uint8_t *out);

#endif
