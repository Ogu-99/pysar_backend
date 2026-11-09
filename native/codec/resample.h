#ifndef PYSAR_CORE_RESAMPLE_H
#define PYSAR_CORE_RESAMPLE_H

#include <stddef.h>
#include <stdint.h>

size_t resample_count(size_t count, double from_rate, double to_rate);

int resample(const int16_t *samples, size_t count, double from_rate, double to_rate, size_t loop_start, size_t loop_end,
             int16_t *out);

int resample_floats(const float *frames, size_t count, size_t channel_count, double from_rate, double to_rate,
                    size_t loop_start, size_t loop_end, float *out);

typedef struct ResampleStream ResampleStream;

ResampleStream *resample_stream_new(double from_rate, double to_rate, size_t channel_count);

void resample_stream_free(ResampleStream *stream);
void resample_stream_reset(ResampleStream *stream);
size_t resample_stream_delay(const ResampleStream *stream);
size_t resample_stream_ready(const ResampleStream *stream, size_t count);
int resample_stream_process(ResampleStream *stream, const void *frames, size_t count, int16_t *out);
size_t resample_stream_rest(const ResampleStream *stream);
int resample_stream_flush(ResampleStream *stream, int16_t *out);

#endif
