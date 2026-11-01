#ifndef PYSAR_CORE_AFC_H
#define PYSAR_CORE_AFC_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define AFC_SAMPLES_PER_FRAME 16

#define AFC_ADPCM4_FRAME_SIZE 9
#define AFC_ADPCM2_FRAME_SIZE 5
#define AFC_COEFFICIENT_PAIRS 16


typedef struct {
    int64_t hist1;
    int64_t hist2;
} AfcHistory;


size_t afc_frame_size(int bits);
size_t afc_encoded_size(size_t sample_count, int bits);
size_t afc_needed_size(size_t start_sample, size_t sample_count, int bits);
int afc_decode(const uint8_t *data, size_t data_size, int bits, size_t sample_count, size_t start_sample,
               AfcHistory *history, int16_t *out);


#define AFC_NO_PLAIN_FRAME SIZE_MAX

int afc_encode(const int16_t *samples, size_t sample_count, int bits, AfcHistory *history, bool closely,
               size_t plain_frame, uint8_t *out);

#endif
