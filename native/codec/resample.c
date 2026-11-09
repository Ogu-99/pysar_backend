#include "codec/resample.h"
#include "common/filter_math.h"
#include <math.h>
#include <stdlib.h>
#include <string.h>

#define ZERO_CROSSINGS 32
#define PASSBAND       0.98

#define STEPS_PER_SAMPLE 512
#define TABLE_MARGIN     2

typedef struct {
    double half_width;
    double cutoff;
    double *table;
    size_t table_size;
} Filter;

static int filter_init(Filter *filter, double from_rate, double to_rate)
{
    double ratio = to_rate < from_rate ? to_rate / from_rate : 1.0;
    filter->cutoff = ratio * PASSBAND;
    filter->half_width = ZERO_CROSSINGS / ratio;

    double steps = ceil(filter->half_width * STEPS_PER_SAMPLE);
    if (!(steps < (double)(SIZE_MAX / sizeof(double) - TABLE_MARGIN))) {
        return -1;
    }

    filter->table_size = (size_t)steps + TABLE_MARGIN;
    filter->table = malloc(filter->table_size * sizeof(double));
    if (filter->table == NULL) {
        return -1;
    }

    for (size_t step = 0; step < filter->table_size; step++) {
        double distance = (double)step / STEPS_PER_SAMPLE;
        double window = blackman_window(distance, 2 * filter->half_width);
        filter->table[step] = filter->cutoff * normalized_sinc(filter->cutoff * distance) * window;
    }

    return 0;
}

// The filter at a distance from a new sample, in samples of the input.
static double filter_at(const Filter *filter, double distance)
{
    double position = fabs(distance) * STEPS_PER_SAMPLE;
    size_t step = (size_t)position;
    if (step + 1 >= filter->table_size) {
        return 0;
    }

    double fraction = position - (double)step;
    return filter->table[step] + (filter->table[step + 1] - filter->table[step]) * fraction;
}

// The sample at an index of the input, going round the loop, or silence.
static double sample_at(const int16_t *samples, size_t count, int64_t index, size_t loop_start, size_t loop_end)
{
    if (index < 0) {
        return 0;
    }

    size_t at = (size_t)index;
    if (loop_end > loop_start && at >= loop_end) {
        at = loop_start + (at - loop_start) % (loop_end - loop_start);
    }

    return at < count ? samples[at] : 0;
}

static int16_t round_to_16_bit(double value)
{
    double rounded = nearbyint(value);
    if (rounded >= INT16_MAX) {
        return INT16_MAX;
    }

    return rounded <= INT16_MIN ? INT16_MIN : (int16_t)rounded;
}

size_t resample_count(size_t count, double from_rate, double to_rate)
{
    return (size_t)llround((double)count * to_rate / from_rate);
}

int resample(const int16_t *samples, size_t count, double from_rate, double to_rate, size_t loop_start, size_t loop_end,
             int16_t *out)
{
    Filter filter;
    if (filter_init(&filter, from_rate, to_rate) < 0) {
        return -1;
    }

    size_t new_count = resample_count(count, from_rate, to_rate);
    int64_t reach = (int64_t)ceil(filter.half_width);
    for (size_t i = 0; i < new_count; i++) {
        double place = (double)i * from_rate / to_rate;
        int64_t middle = (int64_t)floor(place);
        double sum = 0;
        double weights = 0;
        for (int64_t index = middle - reach + 1; index <= middle + reach; index++) {
            double weight = filter_at(&filter, place - (double)index);
            sum += weight * sample_at(samples, count, index, loop_start, loop_end);
            weights += weight;
        }

        // Dividing by the weights keeps every sample at the volume of the input, whatever its place
        out[i] = round_to_16_bit(weights != 0 ? sum / weights : 0);
    }

    free(filter.table);
    return 0;
}

// The frame at an index of the input, going round the loop, or -1 for silence.
static int64_t frame_at(int64_t index, size_t count, size_t loop_start, size_t loop_end)
{
    if (index < 0) {
        return -1;
    }

    size_t at = (size_t)index;
    if (loop_end > loop_start && at >= loop_end) {
        at = loop_start + (at - loop_start) % (loop_end - loop_start);
    }

    return at < count ? (int64_t)at : -1;
}

static void add_frames(const float *frames, size_t channel_count, const double *weights, size_t taps, double *sums)
{
    size_t channel = 0;
    for (; channel + 1 < channel_count; channel += 2) {
        double first = 0;
        double second = 0;
        for (size_t tap = 0; tap < taps; tap++) {
            const float *frame = frames + tap * channel_count + channel;
            first += weights[tap] * frame[0];
            second += weights[tap] * frame[1];
        }

        sums[channel] = first;
        sums[channel + 1] = second;
    }

    if (channel < channel_count) {
        double sum = 0;
        for (size_t tap = 0; tap < taps; tap++) {
            sum += weights[tap] * frames[tap * channel_count + channel];
        }

        sums[channel] = sum;
    }
}

static void add_edge_frames(const float *frames, size_t count, size_t channel_count, int64_t first,
                            const double *weights, size_t taps, size_t loop_start, size_t loop_end, double *sums)
{
    for (size_t channel = 0; channel < channel_count; channel++) {
        sums[channel] = 0;
    }

    for (size_t tap = 0; tap < taps; tap++) {
        int64_t at = frame_at(first + (int64_t)tap, count, loop_start, loop_end);
        if (at < 0) {
            continue;
        }

        const float *frame = frames + (size_t)at * channel_count;
        for (size_t channel = 0; channel < channel_count; channel++) {
            sums[channel] += weights[tap] * frame[channel];
        }
    }
}

int resample_floats(const float *frames, size_t count, size_t channel_count, double from_rate, double to_rate,
                    size_t loop_start, size_t loop_end, float *out)
{
    Filter filter;
    if (filter_init(&filter, from_rate, to_rate) < 0) {
        return -1;
    }

    int64_t reach = (int64_t)ceil(filter.half_width);
    size_t taps = 2 * (size_t)reach;
    double *weights = malloc(taps * sizeof(double));
    double *sums = malloc(channel_count * sizeof(double));
    if (weights == NULL || sums == NULL) {
        free(weights);
        free(sums);
        free(filter.table);
        return -1;
    }

    // Frames before this are read in place. Later ones go round the loop or are silence.
    size_t direct = loop_end > loop_start && loop_end < count ? loop_end : count;
    size_t new_count = resample_count(count, from_rate, to_rate);
    for (size_t i = 0; i < new_count; i++) {
        double place = (double)i * from_rate / to_rate;
        int64_t first = (int64_t)floor(place) - reach + 1;
        double weight_sum = 0;
        for (size_t tap = 0; tap < taps; tap++) {
            weights[tap] = filter_at(&filter, place - (double)(first + (int64_t)tap));
            weight_sum += weights[tap];
        }

        if (first >= 0 && (size_t)first + taps <= direct) {
            add_frames(frames + (size_t)first * channel_count, channel_count, weights, taps, sums);
        } else {
            add_edge_frames(frames, count, channel_count, first, weights, taps, loop_start, loop_end, sums);
        }

        float *new_frame = out + i * channel_count;
        for (size_t channel = 0; channel < channel_count; channel++) {
            new_frame[channel] = (float)(weight_sum != 0 ? sums[channel] / weight_sum : 0);
        }
    }

    free(sums);
    free(weights);
    free(filter.table);
    return 0;
}

#define MAX_STREAM_FRAMES ((int64_t)1 << 53)

struct ResampleStream {
    Filter filter;
    double from_rate;
    double to_rate;
    size_t channel_count;
    int64_t reach;
    double *frames;
    size_t frame_count;
    size_t frame_capacity;
    int64_t first_frame;
    int64_t next;
    double *weights;
};

static double place_of(const ResampleStream *stream, int64_t frame)
{
    return (double)frame * stream->from_rate / stream->to_rate;
}

static int64_t received(const ResampleStream *stream)
{
    return stream->first_frame + (int64_t)stream->frame_count;
}

static int64_t first_incomplete(const ResampleStream *stream, int64_t end)
{
    double limit = (double)(end - stream->reach);
    if (!(limit > 0)) {
        return 0;
    }

    double estimate = ceil(limit * stream->to_rate / stream->from_rate);
    if (!(estimate < (double)MAX_STREAM_FRAMES)) {
        return -1;
    }

    int64_t frame = (int64_t)estimate;
    while (frame > 0 && place_of(stream, frame - 1) >= limit) {
        frame--;
    }

    while (place_of(stream, frame) < limit) {
        frame++;
    }

    return frame;
}

static int reserve_frames(ResampleStream *stream, size_t count)
{
    size_t frame_size = stream->channel_count * sizeof(double);
    size_t max_frames = SIZE_MAX / frame_size;
    if (count > max_frames - stream->frame_count) {
        return -1;
    }

    size_t needed = stream->frame_count + count;
    if (needed <= stream->frame_capacity) {
        return 0;
    }

    size_t capacity = stream->frame_capacity < max_frames / 2 ? 2 * stream->frame_capacity : max_frames;
    if (capacity < needed) {
        capacity = needed;
    }

    double *frames = realloc(stream->frames, capacity * frame_size);
    if (frames == NULL) {
        return -1;
    }

    stream->frames = frames;
    stream->frame_capacity = capacity;
    return 0;
}

static void append_frames(ResampleStream *stream, const unsigned char *bytes, size_t count)
{
    double *frames = stream->frames + stream->frame_count * stream->channel_count;
    size_t sample_count = count * stream->channel_count;
    for (size_t i = 0; i < sample_count; i++) {
        int16_t sample;
        memcpy(&sample, bytes + i * sizeof(int16_t), sizeof(int16_t));
        frames[i] = sample;
    }

    stream->frame_count += count;
}

static void append_silence(ResampleStream *stream, size_t count)
{
    double *frames = stream->frames + stream->frame_count * stream->channel_count;
    size_t sample_count = count * stream->channel_count;
    for (size_t i = 0; i < sample_count; i++) {
        frames[i] = 0;
    }

    stream->frame_count += count;
}

static int16_t weighted(double sum, double weight_sum)
{
    return round_to_16_bit(weight_sum != 0 ? sum / weight_sum : 0);
}

static int16_t *sum_channels(const double *frames, size_t channel_count, const double *weights, size_t taps,
                             double weight_sum, int16_t *out)
{
    size_t channel = 0;
    for (; channel + 1 < channel_count; channel += 2) {
        double first = 0;
        double second = 0;
        for (size_t tap = 0; tap < taps; tap++) {
            const double *frame = frames + tap * channel_count + channel;
            first += weights[tap] * frame[0];
            second += weights[tap] * frame[1];
        }

        *out++ = weighted(first, weight_sum);
        *out++ = weighted(second, weight_sum);
    }

    if (channel < channel_count) {
        double sum = 0;
        for (size_t tap = 0; tap < taps; tap++) {
            sum += weights[tap] * frames[tap * channel_count + channel];
        }

        *out++ = weighted(sum, weight_sum);
    }

    return out;
}

static void resample_frames(ResampleStream *stream, int64_t end, int16_t *out)
{
    const Filter *filter = &stream->filter;
    double *weights = stream->weights;
    size_t channel_count = stream->channel_count;
    size_t taps = 2 * (size_t)stream->reach;

    for (int64_t frame = stream->next; frame < end; frame++) {
        double place = place_of(stream, frame);
        int64_t start = (int64_t)floor(place) - stream->reach + 1;
        double index = (double)start;
        double weight_sum = 0;
        for (size_t tap = 0; tap < taps; tap++) {
            weights[tap] = filter_at(filter, place - index);
            weight_sum += weights[tap];
            index += 1;
        }

        const double *frames = stream->frames + (size_t)(start - stream->first_frame) * channel_count;
        out = sum_channels(frames, channel_count, weights, taps, weight_sum, out);
    }

    stream->next = end;
}

static void drop_used_frames(ResampleStream *stream)
{
    int64_t needed = (int64_t)floor(place_of(stream, stream->next)) - stream->reach + 1;
    if (needed <= stream->first_frame) {
        return;
    }

    size_t used = (size_t)(needed - stream->first_frame);
    if (used > stream->frame_count) {
        used = stream->frame_count;
    }

    size_t kept = stream->frame_count - used;
    size_t channel_count = stream->channel_count;
    memmove(stream->frames, stream->frames + used * channel_count, kept * channel_count * sizeof(double));
    stream->frame_count = kept;
    stream->first_frame += (int64_t)used;
}

ResampleStream *resample_stream_new(double from_rate, double to_rate, size_t channel_count)
{
    if (channel_count > SIZE_MAX / sizeof(double)) {
        return NULL;
    }

    ResampleStream *stream = calloc(1, sizeof(ResampleStream));
    if (stream == NULL) {
        return NULL;
    }

    stream->from_rate = from_rate;
    stream->to_rate = to_rate;
    stream->channel_count = channel_count;
    if (from_rate != to_rate) {
        if (filter_init(&stream->filter, from_rate, to_rate) < 0) {
            free(stream);
            return NULL;
        }

        stream->reach = (int64_t)ceil(stream->filter.half_width);
        stream->weights = malloc(2 * (size_t)stream->reach * sizeof(double));

        if (stream->weights == NULL || reserve_frames(stream, 2 * (size_t)stream->reach) < 0) {
            resample_stream_free(stream);
            return NULL;
        }
    }

    resample_stream_reset(stream);
    return stream;
}

void resample_stream_free(ResampleStream *stream)
{
    if (stream != NULL) {
        free(stream->filter.table);
        free(stream->weights);
        free(stream->frames);
        free(stream);
    }
}

void resample_stream_reset(ResampleStream *stream)
{
    size_t silence = stream->reach > 0 ? (size_t)stream->reach - 1 : 0;
    stream->frame_count = 0;
    if (silence > 0) {
        append_silence(stream, silence);
    }

    stream->first_frame = -(int64_t)silence;
    stream->next = 0;
}

size_t resample_stream_delay(const ResampleStream *stream)
{
    return (size_t)stream->reach;
}

size_t resample_stream_ready(const ResampleStream *stream, size_t count)
{
    if (stream->reach == 0) {
        return count;
    }

    int64_t end = received(stream);
    if (count >= (size_t)(MAX_STREAM_FRAMES - end)) {
        return SIZE_MAX;
    }

    int64_t first = first_incomplete(stream, end + (int64_t)count);
    return first < 0 ? SIZE_MAX : (size_t)(first - stream->next);
}

int resample_stream_process(ResampleStream *stream, const void *frames, size_t count, int16_t *out)
{
    if (stream->reach == 0) {
        if (count > 0) {
            memcpy(out, frames, count * stream->channel_count * sizeof(int16_t));
        }

        return 0;
    }

    size_t ready = resample_stream_ready(stream, count);
    if (ready == SIZE_MAX || reserve_frames(stream, count) < 0) {
        return -1;
    }

    append_frames(stream, frames, count);
    resample_frames(stream, stream->next + (int64_t)ready, out);
    drop_used_frames(stream);
    return 0;
}

size_t resample_stream_rest(const ResampleStream *stream)
{
    if (stream->reach == 0) {
        return 0;
    }

    size_t count = (size_t)received(stream);
    if (!((double)count * stream->to_rate / stream->from_rate < (double)MAX_STREAM_FRAMES)) {
        return SIZE_MAX;
    }

    size_t total = resample_count(count, stream->from_rate, stream->to_rate);
    size_t next = (size_t)stream->next;
    return total > next ? total - next : 0;
}

int resample_stream_flush(ResampleStream *stream, int16_t *out)
{
    size_t rest = resample_stream_rest(stream);
    if (rest == SIZE_MAX) {
        return -1;
    }

    if (rest > 0) {
        int64_t end = stream->next + (int64_t)rest;
        int64_t reached = (int64_t)floor(place_of(stream, end - 1)) + stream->reach + 1;
        int64_t count = received(stream);
        if (reached > count) {
            size_t silence = (size_t)(reached - count);
            if (reserve_frames(stream, silence) < 0) {
                return -1;
            }

            append_silence(stream, silence);
        }

        resample_frames(stream, end, out);
    }

    resample_stream_reset(stream);
    return 0;
}
