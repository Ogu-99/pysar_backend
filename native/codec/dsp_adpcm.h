#ifndef PYSAR_CORE_DSP_ADPCM_H
#define PYSAR_CORE_DSP_ADPCM_H

#include <stddef.h>
#include <stdint.h>

#define DSP_ADPCM_SAMPLES_PER_FRAME 14
#define DSP_ADPCM_FRAME_SIZE        8


#define DSP_ADPCM_PREDICTORS        8
#define DSP_ADPCM_COEFFICIENT_COUNT (2 * DSP_ADPCM_PREDICTORS)
#define DSP_ADPCM_COEFFICIENT_BITS  11


typedef struct {
    int64_t hist1;
    int64_t hist2;
} DspAdpcmHistory;


size_t dsp_adpcm_encoded_size(size_t sample_count);
size_t dsp_adpcm_needed_size(size_t start_sample, size_t sample_count);

int dsp_adpcm_decode(const uint8_t *data, size_t data_size,
                     const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT], size_t sample_count,
                     size_t start_sample, DspAdpcmHistory *history, int16_t *out);

void dsp_adpcm_encode(const int16_t *samples, size_t sample_count,
                      const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT], DspAdpcmHistory *history,
                      uint8_t *out);

void dsp_adpcm_encode_closely(const int16_t *samples, size_t sample_count,
                              const int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT],
                              DspAdpcmHistory *history, uint8_t *out);

int dsp_adpcm_calculate_coefficients(const int16_t *samples, size_t sample_count,
                                     int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT]);

#endif
