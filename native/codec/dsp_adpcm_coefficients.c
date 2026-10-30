#include "codec/dsp_adpcm.h"

#include "common/integers.h"

#include <float.h>
#include <math.h>
#include <stdbool.h>
#include <stdlib.h>

#define COEFFICIENT_ONE (1 << DSP_ADPCM_COEFFICIENT_BITS)
#define PREDICTORS      DSP_ADPCM_PREDICTORS

#define BLOCK_SAMPLES 0x3800
#define HISTORY_SIZE  (2 * DSP_ADPCM_SAMPLES_PER_FRAME)

typedef double Vector[3];
typedef double Matrix[3][3];

#define SILENCE 10.0


#define SINGULAR        DBL_EPSILON
#define CONDITION_LIMIT 1.0e-10

#define SMALLEST_START 1.0e10

#define REFLECTION_LIMIT 0.9999999999

#define FARTHEST 1.0e30

#define SPLITS       3
#define SPLIT_OFFSET (-0.01)

static void inner_product(const int64_t history[HISTORY_SIZE], Vector vector)
{
    for (int i = 0; i < 3; i++) {
        double total = 0.0;
        for (int x = DSP_ADPCM_SAMPLES_PER_FRAME; x < HISTORY_SIZE; x++) {
            total -= (double)(history[x - i] * history[x]);
        }

        vector[i] = total;
    }
}

static void outer_product(const int64_t history[HISTORY_SIZE], Matrix matrix)
{
    for (int x = 1; x < 3; x++) {
        for (int y = 1; y < 3; y++) {
            double total = 0.0;
            for (int z = DSP_ADPCM_SAMPLES_PER_FRAME; z < HISTORY_SIZE; z++) {
                total += (double)(history[z - x] * history[z - y]);
            }

            matrix[x][y] = total;
        }
    }
}

static bool row_scales(Matrix matrix, double reciprocals[3])
{
    for (int x = 1; x < 3; x++) {
        double largest = fmax(fabs(matrix[x][1]), fabs(matrix[x][2]));
        if (largest < SINGULAR) {
            return false;
        }

        reciprocals[x] = 1.0 / largest;
    }

    return true;
}

static bool decompose(Matrix matrix, double reciprocals[3], int pivots[3])
{
    int pivot = 0;
    for (int i = 1; i < 3; i++) {
        for (int x = 1; x < i; x++) {
            double value = matrix[x][i];
            for (int y = 1; y < x; y++) {
                value -= matrix[x][y] * matrix[y][i];
            }

            matrix[x][i] = value;
        }

        double largest = 0.0;
        for (int x = i; x < 3; x++) {
            double value = matrix[x][i];
            for (int y = 1; y < i; y++) {
                value -= matrix[x][y] * matrix[y][i];
            }

            matrix[x][i] = value;

            double scaled = fabs(value) * reciprocals[x];
            if (scaled >= largest) {
                largest = scaled;
                pivot = x;
            }
        }

        if (pivot != i) {
            for (int y = 0; y < 3; y++) {
                double swapped = matrix[pivot][y];
                matrix[pivot][y] = matrix[i][y];
                matrix[i][y] = swapped;
            }

            reciprocals[pivot] = reciprocals[i];
        }

        pivots[i] = pivot;
        if (matrix[i][i] == 0.0) {
            return false;
        }

        if (i != 2) {
            double reciprocal = 1.0 / matrix[i][i];
            for (int x = i + 1; x < 3; x++) {
                matrix[x][i] *= reciprocal;
            }
        }
    }

    return true;
}

static bool analyze_ranges(Matrix matrix, int pivots[3])
{
    double reciprocals[3] = {0.0, 0.0, 0.0};
    if (!row_scales(matrix, reciprocals) || !decompose(matrix, reciprocals, pivots)) {
        return false;
    }

    double smallest = SMALLEST_START;
    double largest = 0.0;
    for (int i = 1; i < 3; i++) {
        double value = fabs(matrix[i][i]);
        if (value < smallest) {
            smallest = value;
        }

        if (value > largest) {
            largest = value;
        }
    }

    return !(smallest / largest < CONDITION_LIMIT);
}

static void bidirectional_filter(Matrix matrix, const int pivots[3], Vector vector)
{
    int first = 0;
    for (int i = 1; i < 3; i++) {
        int index = pivots[i];
        double value = vector[index];
        vector[index] = vector[i];
        if (first != 0) {
            for (int y = first; y < i; y++) {
                value -= vector[y] * matrix[i][y];
            }
        } else if (value != 0.0) {
            first = i;
        }

        vector[i] = value;
    }

    for (int i = 2; i > 0; i--) {
        double value = vector[i];
        for (int y = i + 1; y < 3; y++) {
            value -= vector[y] * matrix[i][y];
        }

        vector[i] = value / matrix[i][i];
    }

    vector[0] = 1.0;
}

static bool quadratic_merge(Vector vector)
{
    double v2 = vector[2];
    double denominator = 1.0 - v2 * v2;
    if (denominator == 0.0) {
        return false;
    }

    vector[0] = (vector[0] - v2 * v2) / denominator;
    vector[1] = (vector[1] - vector[1] * v2) / denominator;
    return fabs(vector[1]) <= 1.0;
}

static void finish_record(const Vector vector, Vector record)
{
    double reflection[3] = {vector[0], vector[1], vector[2]};
    for (int i = 1; i < 3; i++) {
        if (reflection[i] >= 1.0) {
            reflection[i] = REFLECTION_LIMIT;
        } else if (reflection[i] <= -1.0) {
            reflection[i] = -REFLECTION_LIMIT;
        }
    }

    record[0] = 1.0;
    record[1] = reflection[2] * reflection[1] + reflection[1];
    record[2] = reflection[2];
}

static void matrix_filter(const Vector record, Vector result)
{
    Matrix matrix = {{0.0}};
    matrix[2][0] = 1.0;
    for (int i = 1; i < 3; i++) {
        matrix[2][i] = -record[i];
    }

    for (int i = 2; i > 0; i--) {
        double denominator = 1.0 - matrix[i][i] * matrix[i][i];
        for (int y = 1; y <= i; y++) {
            matrix[i - 1][y] = (matrix[i][i] * matrix[i][y] + matrix[i][y]) / denominator;
        }
    }

    result[0] = 1.0;
    for (int i = 1; i < 3; i++) {
        double total = 0.0;
        for (int y = 1; y <= i; y++) {
            total += matrix[i][y] * result[i - y];
        }

        result[i] = total;
    }
}

static void merge_finish_record(const Vector source, Vector record)
{
    Vector result = {1.0, 0.0, 0.0};
    Vector reflection = {0.0, 0.0, 0.0};
    double value = source[0];

    for (int i = 1; i < 3; i++) {
        double total = 0.0;
        for (int y = 1; y < i; y++) {
            total += result[y] * source[i - y];
        }

        result[i] = value > 0.0 ? -(total + source[i]) / value : 0.0;
        reflection[i] = result[i];

        for (int y = 1; y < i; y++) {
            result[y] += result[i] * result[i - y];
        }

        value *= 1.0 - result[i] * result[i];
    }

    finish_record(reflection, record);
}

static double contrast_vectors(const Vector predictor, const Vector record)
{
    double value = (record[2] * record[1] + -record[1]) / (1.0 - record[2] * record[2]);
    double value1 = predictor[0] * predictor[0] + predictor[1] * predictor[1] + predictor[2] * predictor[2];
    double value2 = predictor[0] * predictor[1] + predictor[1] * predictor[2];
    double value3 = predictor[0] * predictor[2];
    return value1 + 2.0 * value * value2 + 2.0 * (-record[1] * value + -record[2]) * value3;
}

static void filter_records(Vector best[PREDICTORS], int count, const Vector *records, size_t record_count)
{
    for (int pass = 0; pass < 2; pass++) {
        Vector totals[PREDICTORS] = {{0.0}};
        size_t members[PREDICTORS] = {0};

        for (size_t r = 0; r < record_count; r++) {
            int closest = 0;
            double smallest = FARTHEST;
            for (int i = 0; i < count; i++) {
                double distance = contrast_vectors(best[i], records[r]);
                if (distance < smallest) {
                    smallest = distance;
                    closest = i;
                }
            }

            members[closest]++;
            Vector filtered;
            matrix_filter(records[r], filtered);
            for (int y = 0; y < 3; y++) {
                totals[closest][y] += filtered[y];
            }
        }

        for (int i = 0; i < count; i++) {
            if (members[i] > 0) {
                for (int y = 0; y < 3; y++) {
                    totals[i][y] /= (double)members[i];
                }
            }
        }

        for (int i = 0; i < count; i++) {
            merge_finish_record(totals[i], best[i]);
        }
    }
}

static size_t frame_predictors(const int16_t *samples, size_t sample_count, Vector *records)
{
    size_t record_count = 0;
    int64_t history[HISTORY_SIZE] = {0};

    for (size_t block = 0; block < sample_count; block += BLOCK_SAMPLES) {
        size_t block_samples = min_size(sample_count - block, BLOCK_SAMPLES);

        for (size_t start = 0; start < block_samples; start += DSP_ADPCM_SAMPLES_PER_FRAME) {
            for (int i = 0; i < DSP_ADPCM_SAMPLES_PER_FRAME; i++) {
                history[i] = history[DSP_ADPCM_SAMPLES_PER_FRAME + i];

                size_t index = start + (size_t)i;
                history[DSP_ADPCM_SAMPLES_PER_FRAME + i] = index < block_samples ? samples[block + index] : 0;
            }

            Vector vector;
            inner_product(history, vector);
            if (fabs(vector[0]) <= SILENCE) {
                continue;
            }

            Matrix matrix = {{0.0}};
            outer_product(history, matrix);

            int pivots[3] = {0, 0, 0};
            if (!analyze_ranges(matrix, pivots)) {
                continue;
            }

            bidirectional_filter(matrix, pivots, vector);
            if (quadratic_merge(vector)) {
                finish_record(vector, records[record_count++]);
            }
        }
    }

    return record_count;
}

static void cluster_records(const Vector *records, size_t record_count, Vector best[PREDICTORS])
{
    Vector average = {1.0, 0.0, 0.0};
    for (size_t r = 0; r < record_count; r++) {
        Vector filtered;
        matrix_filter(records[r], filtered);
        average[1] += filtered[1];
        average[2] += filtered[2];
    }

    average[1] /= (double)record_count;
    average[2] /= (double)record_count;
    merge_finish_record(average, best[0]);

    int count = 1;
    for (int split = 1; split <= SPLITS; split++) {
        for (int i = 0; i < count; i++) {
            best[count + i][0] = 0.0 + best[i][0];
            best[count + i][1] = SPLIT_OFFSET + best[i][1];
            best[count + i][2] = 0.0 + best[i][2];
        }

        count = 1 << split;
        filter_records(best, count, records, record_count);
    }
}

static int64_t to_coefficient(double value)
{
    if (isnan(value)) {
        return 0;
    }

    if (value > 0.0) {
        return value > INT16_MAX ? INT16_MAX : (int64_t)round(value);
    }

    return value < INT16_MIN ? INT16_MIN : (int64_t)round(value);
}

int dsp_adpcm_calculate_coefficients(const int16_t *samples, size_t sample_count,
                                     int64_t coefficients[DSP_ADPCM_COEFFICIENT_COUNT])
{
    size_t frames = (sample_count + DSP_ADPCM_SAMPLES_PER_FRAME - 1) / DSP_ADPCM_SAMPLES_PER_FRAME;
    Vector *records = malloc((frames > 0 ? frames : 1) * sizeof(Vector));
    if (records == NULL) {
        return -1;
    }

    Vector best[PREDICTORS] = {{0.0}};
    size_t record_count = frame_predictors(samples, sample_count, records);
    if (record_count > 0) {
        cluster_records(records, record_count, best);
    }

    for (int i = 0; i < PREDICTORS; i++) {
        coefficients[2 * i] = record_count > 0 ? to_coefficient(-best[i][1] * COEFFICIENT_ONE) : 0;
        coefficients[2 * i + 1] = record_count > 0 ? to_coefficient(-best[i][2] * COEFFICIENT_ONE) : 0;
    }

    free(records);
    return 0;
}
