#include <stdlib.h>
#include <string.h>

#include "jaiseq/internal.h"
#include "jaiseq/jaudio1.h"

#define LONG_LOOP_SECONDS 60.0
#define LONG_LOOP_ROUNDS  4
#define RESTRIKE_SECONDS  10.0

#define LCM_CAP ((int64_t)1 << 62)

typedef struct {
    int64_t tick;
    double time;
    int64_t random_flow;
} First;

int jai_finder_init(JaiFinder *finder)
{
    memset(finder, 0, sizeof(*finder));
    jai_array_init(&finder->seen, sizeof(JaiSeen));
    jai_array_init(&finder->firsts, sizeof(First));
    jai_array_init(&finder->marked, sizeof(int32_t));
    jai_array_init(&finder->notes, sizeof(JaiHeardNote));
    jai_array_init(&finder->heard_paths, sizeof(int32_t));
    return 0;
}

void jai_finder_free(JaiFinder *finder)
{
    jai_key_map_free(&finder->seen_map);
    jai_array_free(&finder->seen);
    jai_bytes_free(&finder->contents);
    jai_key_map_free(&finder->places);
    jai_key_map_free(&finder->states);
    jai_array_free(&finder->firsts);
    jai_array_free(&finder->marked);
    jai_int_map_free(&finder->notes_map);
    jai_array_free(&finder->notes);
    jai_int_map_free(&finder->starts);
    jai_array_free(&finder->heard_paths);
}

int jai_finder_copy(JaiFinder *to, const JaiFinder *from)
{
    jai_finder_init(to);
    to->loop = from->loop;
    to->provisional = from->provisional;
    to->has_last_tick = from->has_last_tick;
    to->last_tick = from->last_tick;
    to->last_time = from->last_time;
    int failed =
        jai_key_map_copy(&to->seen_map, &from->seen_map) < 0 || jai_array_copy(&to->seen, &from->seen) < 0 ||
        jai_bytes_copy(&to->contents, &from->contents) < 0 ||
        jai_key_map_copy(&to->places, &from->places) < 0 ||
        jai_key_map_copy(&to->states, &from->states) < 0 || jai_array_copy(&to->firsts, &from->firsts) < 0 ||
        jai_array_copy(&to->marked, &from->marked) < 0 ||
        jai_int_map_copy(&to->notes_map, &from->notes_map) < 0 ||
        jai_array_copy(&to->notes, &from->notes) < 0 || jai_int_map_copy(&to->starts, &from->starts) < 0 ||
        jai_array_copy(&to->heard_paths, &from->heard_paths) < 0;
    return failed ? -1 : 0;
}

void jai_finder_found(JaiCore *core, const JaiLoop *loop)
{
    JaiFinder *finder = &core->finder;
    finder->provisional = 0;
    finder->loop = *loop;
    finder->loop.found = 1;
    core->loop_version++;
    jai_key_map_clear(&finder->seen_map);
    finder->seen.count = 0;
    finder->contents.size = 0;
    jai_key_map_clear(&finder->places);
    jai_key_map_clear(&finder->states);
    finder->firsts.count = 0;
    for (size_t index = 0; index < finder->marked.count; index++) {
        JaiPath *path = JAI_PATH(core, JAI_AT(finder->marked, int32_t, index));
        path->has_pass = path->has_last_state = path->has_round_repeat = 0;
    }

    finder->marked.count = 0;
    finder->has_last_tick = 0;
    for (size_t index = 0; index < finder->heard_paths.count; index++) {
        JAI_PATH(core, JAI_AT(finder->heard_paths, int32_t, index))->heard = -1;
    }

    finder->heard_paths.count = 0;
    jai_int_map_clear(&finder->notes_map);
    finder->notes.count = 0;
    jai_int_map_clear(&finder->starts);
}

static int mark(JaiCore *core, int32_t path)
{
    int32_t *item = jai_array_push(&core->finder.marked);
    if (item == NULL) {
        return jai_out_of_memory(core);
    }

    *item = path;
    return JAI_OK;
}

static int same_sound(const JaiNote *one, const JaiNote *other)
{
    uint8_t parts = JAI_HAS_ATTACK | JAI_HAS_HOLD | JAI_HAS_DECAY | JAI_HAS_SUSTAIN | JAI_HAS_RELEASE;
    if (one->key != other->key || one->velocity != other->velocity ||
        (one->has & parts) != (other->has & parts)) {
        return 0;
    }

    return (!(one->has & JAI_HAS_ATTACK) || one->attack == other->attack) &&
           (!(one->has & JAI_HAS_HOLD) || one->hold == other->hold) &&
           (!(one->has & JAI_HAS_DECAY) || one->decay == other->decay) &&
           (!(one->has & JAI_HAS_SUSTAIN) || one->sustain == other->sustain) &&
           (!(one->has & JAI_HAS_RELEASE) || one->release == other->release);
}

static int sweeps(const JaiNote *note)
{
    return (note->has & JAI_HAS_SWEEP) && note->sweep_semitones != 0;
}

static JaiHeardNote *last_note(JaiCore *core, int64_t voice)
{
    int64_t index;
    if (!jai_int_map_get(&core->finder.notes_map, voice, &index)) {
        return NULL;
    }

    return &JAI_AT(core->finder.notes, JaiHeardNote, index);
}

static int start_of(JaiCore *core, int64_t voice, double *start)
{
    int64_t bits;
    if (!jai_int_map_get(&core->finder.starts, voice, &bits)) {
        return 0;
    }

    memcpy(start, &bits, sizeof(*start));
    return 1;
}

static int strikes_again(const JaiEvent *note, const JaiHeardNote *last, double start)
{
    if (note->track != last->track || note->time - start < RESTRIKE_SECONDS) {
        return 0;
    }

    if (sweeps(&note->u.note)) {
        return 0;
    }

    int same_instrument = note->u.note.program == last->note.program && note->u.note.bank == last->note.bank;
    return same_instrument && same_sound(&note->u.note, &last->note);
}

int jai_finder_played(JaiCore *core, int64_t tick, size_t first, size_t last)
{
    JaiFinder *finder = &core->finder;
    JaiEvent *events = &JAI_AT(core->events, JaiEvent, 0);
    size_t count = last - first;
    uint8_t quiet_small[256];
    uint8_t *quiet = count <= sizeof(quiet_small) ? quiet_small : calloc(count, 1);
    if (quiet == NULL) {
        return jai_out_of_memory(core);
    }

    memset(quiet, 0, count);
    int any_new = 0;
    for (size_t index = first; index < last; index++) {
        if (events[index].kind == JAI_EVENT_NOTE_ON && !events[index].u.note.continues) {
            any_new = 1;
        }
    }

    for (size_t index = first; index < last && any_new; index++) {
        JaiEvent *off = &events[index];
        if (off->kind != JAI_EVENT_NOTE_OFF || off->u.off.immediate) {
            continue;
        }

        JaiHeardNote *held = last_note(core, off->u.off.voice);
        double start;
        if (held == NULL || !start_of(core, off->u.off.voice, &start)) {
            continue;
        }

        for (size_t other = first; other < last; other++) {
            JaiEvent *note = &events[other];
            if (note->kind != JAI_EVENT_NOTE_ON || note->u.note.continues || quiet[other - first]) {
                continue;
            }

            if (strikes_again(note, held, start)) {
                quiet[index - first] = quiet[other - first] = 1;
                break;
            }
        }
    }

    int status = JAI_OK;
    for (size_t index = first; index < last && status == JAI_OK; index++) {
        JaiEvent *event = &events[index];
        if (event->kind == JAI_EVENT_NOTE_ON) {
            JaiNote *note = &event->u.note;
            JaiHeardNote *before = last_note(core, note->voice);
            if (note->continues && before != NULL && !sweeps(note) && same_sound(note, &before->note)) {
                quiet[index - first] = 1;
            }

            if (before == NULL) {
                int64_t place = (int64_t)finder->notes.count;
                before = jai_array_push(&finder->notes);
                if (before == NULL || jai_int_map_set(&finder->notes_map, note->voice, place) < 0) {
                    status = jai_out_of_memory(core);
                    break;
                }
            }

            before->track = event->track;
            before->time = event->time;
            before->note = *note;
            if (!note->continues) {
                int64_t bits;
                memcpy(&bits, &event->time, sizeof(bits));
                if (jai_int_map_set(&finder->starts, note->voice, bits) < 0) {
                    status = jai_out_of_memory(core);
                }
            }
        } else if (event->kind == JAI_EVENT_NOTE_OFF) {
            jai_int_map_remove(&finder->notes_map, event->u.off.voice);
        }
    }

    for (size_t index = first; index < last && status == JAI_OK; index++) {
        JaiEvent *event = &events[index];
        int heard_kind = event->kind != JAI_EVENT_PLAYER_CHANGE && event->kind != JAI_EVENT_END;
        if (heard_kind && !quiet[index - first]) {
            JaiPath *path = JAI_PATH(core, event->track);
            if (path->heard < 0) {
                int32_t *item = jai_array_push(&finder->heard_paths);
                if (item == NULL) {
                    status = jai_out_of_memory(core);
                    break;
                }

                *item = event->track;
            }

            path->heard = tick;
        }
    }

    if (quiet != quiet_small) {
        free(quiet);
    }

    return status;
}

typedef struct {
    int32_t path;
    int64_t start_tick;
    double start_time;
    int64_t ticks;
    double seconds;
} Round;

static int64_t gcd(int64_t one, int64_t other)
{
    while (other) {
        int64_t rest = one % other;
        one = other;
        other = rest;
    }

    return one;
}

static int64_t lcm_of(const Round *rounds, size_t count)
{
    int64_t whole = 1;
    for (size_t index = 0; index < count; index++) {
        int64_t ticks = rounds[index].ticks < 0 ? -rounds[index].ticks : rounds[index].ticks;
        if (ticks == 0) {
            return 0;
        }

        int64_t factor = whole / gcd(whole, ticks);
        whole = factor > LCM_CAP / ticks ? LCM_CAP : factor * ticks;
    }

    return whole;
}

static const Round *slowest_of(const Round *rounds, size_t count)
{
    const Round *slowest = &rounds[0];
    for (size_t index = 1; index < count; index++) {
        if (rounds[index].ticks > slowest->ticks) {
            slowest = &rounds[index];
        }
    }

    return slowest;
}

static int far_off(const Round *rounds, size_t count)
{
    const Round *slowest = slowest_of(rounds, count);
    int64_t whole = lcm_of(rounds, count);
    if (whole <= LONG_LOOP_ROUNDS * slowest->ticks) {
        return 0;
    }

    return (double)whole * slowest->seconds / (double)slowest->ticks > LONG_LOOP_SECONDS;
}

static int held_off(const Round *rounds, size_t count, int64_t heard_ticks)
{
    const Round *slowest = slowest_of(rounds, count);
    int64_t whole = lcm_of(rounds, count);
    double seconds = (double)whole * slowest->seconds / (double)slowest->ticks;
    return heard_ticks < whole && seconds > LONG_LOOP_SECONDS;
}

static void heard_round(JaiCore *core, const Round *repeats, size_t count, Round *playing, int64_t *ticks,
                        double *seconds, int *held)
{
    size_t playing_count = 0;
    int holds = 0;
    for (size_t index = 0; index < count; index++) {
        int64_t heard = JAI_PATH(core, repeats[index].path)->heard;
        if (heard > repeats[index].start_tick) {
            playing[playing_count++] = repeats[index];
        } else if (repeats[index].ticks > 1) {
            holds = 1;
        }
    }

    *held = playing_count > 0 && holds;
    if (!playing_count) {
        memcpy(playing, repeats, count * sizeof(Round));
        playing_count = count;
    }

    const Round *slowest = slowest_of(playing, playing_count);
    if (far_off(playing, playing_count)) {
        *ticks = slowest->ticks;
        *seconds = slowest->seconds;
        return;
    }

    int64_t rounds = lcm_of(playing, playing_count) / slowest->ticks;
    *ticks = rounds * slowest->ticks;
    *seconds = (double)rounds * slowest->seconds;
}

static int may_come_round(JaiCore *core, const int32_t *going, size_t count, size_t round_count)
{
    if (!round_count) {
        return 0;
    }

    int missing = 0;
    int has_latest = 0;
    int64_t latest = 0;
    int heard_round_ = 0;
    for (size_t index = 0; index < count; index++) {
        JaiPath *path = JAI_PATH(core, going[index]);
        if (!path->has_round_repeat) {
            missing = 1;
            continue;
        }

        int64_t start = path->repeat_start_tick;
        latest = !has_latest || start > latest ? start : latest;
        has_latest = 1;
        heard_round_ = heard_round_ || path->heard > start;
    }

    if (!has_latest || !missing || !heard_round_) {
        return 0;
    }

    for (size_t index = 0; index < count; index++) {
        JaiPath *path = JAI_PATH(core, going[index]);
        if (!path->has_round_repeat && path->heard > latest) {
            return 0;
        }
    }

    return 1;
}

static int first_at(JaiCore *core, JaiKeyMap *map, const uint8_t *key, size_t size, int64_t tick, double time,
                    int64_t random_flow, First *first)
{
    int added;
    int64_t slot = jai_key_map_put(map, key, size, (int64_t)core->finder.firsts.count, &added);
    if (slot < 0) {
        return jai_out_of_memory(core);
    }

    if (added) {
        First *made = jai_array_push(&core->finder.firsts);
        if (made == NULL) {
            return jai_out_of_memory(core);
        }

        made->tick = tick;
        made->time = time;
        made->random_flow = random_flow;
    }

    *first = JAI_AT(core->finder.firsts, First, jai_key_map_value(map, slot));
    return JAI_OK;
}

static int count_rounds(JaiCore *core, const int32_t *going, size_t count)
{
    JaiFinder *finder = &core->finder;
    int rounds = 0;
    for (size_t index = 0; index < finder->marked.count; index++) {
        JaiPath *path = JAI_PATH(core, JAI_AT(finder->marked, int32_t, index));
        if (!path->has_round_repeat) {
            continue;
        }

        int goes_on = 0;
        for (size_t other = 0; other < count && !goes_on; other++) {
            goes_on = &JAI_AT(core->paths, JaiPath, going[other]) == path;
        }

        if (goes_on) {
            rounds++;
        } else {
            path->has_round_repeat = 0;
        }
    }

    return rounds;
}

static int check_rounds(JaiCore *core, int64_t tick, double time, int64_t tempo, int64_t timebase,
                        const int32_t *going, const int64_t *parts, size_t count, int64_t random_flow,
                        int has_whole, int64_t whole, int *found)
{
    JaiFinder *finder = &core->finder;
    *found = 0;
    count_rounds(core, going, count);
    int next_tick = finder->has_last_tick && finder->last_tick == tick - 1;
    finder->has_last_tick = 1;
    finder->last_tick = tick;
    for (size_t index = 0; index < count; index++) {
        JaiPath *path = JAI_PATH(core, going[index]);
        if (path->has_round_repeat) {
            continue;
        }

        int64_t part = parts[index];
        if (next_tick && path->has_last_state && path->last_state == part) {
            path->has_round_repeat = 1;
            path->repeat_start_tick = tick - 1;
            path->repeat_start_time = finder->last_time;
            path->repeat_ticks = 1;
            path->repeat_seconds = time - finder->last_time;
            continue;
        }

        if (!path->has_last_state && !path->has_pass && !path->has_round_repeat &&
            mark(core, going[index]) < 0) {
            return JAI_FAILED;
        }

        path = JAI_PATH(core, going[index]);
        path->has_last_state = 1;
        path->last_state = part;
        int64_t key[3] = {tempo, timebase, part};
        First first;
        if (first_at(core, &finder->states, (const uint8_t *)key, sizeof(key), tick, time, random_flow,
                     &first) < 0) {
            return JAI_FAILED;
        }

        if (first.tick != tick && first.random_flow == random_flow) {
            path = JAI_PATH(core, going[index]);
            path->has_round_repeat = 1;
            path->repeat_start_tick = first.tick;
            path->repeat_start_time = first.time;
            path->repeat_ticks = tick - first.tick;
            path->repeat_seconds = time - first.time;
        }
    }

    finder->last_time = time;
    int round_count = count_rounds(core, going, count);
    finder->provisional = (uint8_t)may_come_round(core, going, count, (size_t)round_count);
    if (!count) {
        return JAI_OK;
    }

    for (size_t index = 0; index < count; index++) {
        if (!JAI_PATH(core, going[index])->has_round_repeat) {
            return JAI_OK;
        }
    }

    Round *repeats = malloc(2 * count * sizeof(Round));
    if (repeats == NULL) {
        return jai_out_of_memory(core);
    }

    for (size_t index = 0; index < count; index++) {
        JaiPath *path = JAI_PATH(core, going[index]);
        repeats[index] = (Round){going[index], path->repeat_start_tick, path->repeat_start_time,
                                 path->repeat_ticks, path->repeat_seconds};
    }

    int64_t ticks;
    double seconds;
    int held;
    heard_round(core, repeats, count, repeats + count, &ticks, &seconds, &held);
    int goes_on = 1;
    if (has_whole) {
        goes_on = held && ticks < whole;
    } else if (!far_off(repeats, count) && !(held && held_off(repeats, count, ticks))) {
        goes_on = 0;
    }

    if (goes_on) {
        const Round *latest = &repeats[0];
        for (size_t index = 1; index < count; index++) {
            if (repeats[index].start_tick > latest->start_tick) {
                latest = &repeats[index];
            }
        }

        int64_t end_tick = latest->start_tick + ticks;
        JaiLoop loop = {0};
        if (held && end_tick < tick) {
            loop = (JaiLoop){
                1, latest->start_tick, latest->start_time, end_tick, latest->start_time + seconds, 0, 0};
            jai_finder_found(core, &loop);
            *found = 1;
        } else {
            finder->provisional = (uint8_t)(finder->provisional || (held && end_tick > tick));
            if (!(tick - ticks < latest->start_tick)) {
                loop = (JaiLoop){1, tick - ticks, time - seconds, tick, time, 0, 0};
                jai_finder_found(core, &loop);
                *found = 1;
            }
        }
    }

    free(repeats);
    return JAI_OK;
}

static int place_key(JaiCore *core, int32_t slot, JaiBytes *key)
{
    JaiTrack *track = JAI_TRACK(core, slot);
    key->size = 0;
    int64_t depth = track->stack_depth;
    int failed = jai_bytes_append(key, &track->path, sizeof(track->path)) < 0 ||
                 jai_bytes_append(key, &track->position, sizeof(track->position)) < 0 ||
                 jai_bytes_append(key, &depth, sizeof(depth)) < 0 ||
                 jai_bytes_append(key, track->returns, (size_t)depth * sizeof(int64_t)) < 0;
    return failed ? jai_out_of_memory(core) : JAI_OK;
}

static int going_on(JaiCore *core, int32_t slot)
{
    int stuck = core->generation == JAI_GENERATION_1 ? jai1_stuck(core, slot) : jai2_stuck(core, slot);
    return JAI_TRACK(core, slot)->is_open && !stuck;
}

int jai_finder_check(JaiCore *core, const int64_t *flow, size_t flow_count, const int64_t *content,
                     size_t content_count, const int32_t *tracks, const int64_t *parts, size_t track_count,
                     const int32_t *polling, size_t polling_count)
{
    JaiFinder *finder = &core->finder;
    int64_t tick = core->tick;
    double time = core->time;
    int64_t random_flow = core->random_flow;
    int64_t tempo = flow[0], timebase = flow[1];
    core->going_paths.count = core->going_parts.count = 0;
    for (size_t index = 0; index < track_count; index++) {
        if (jai_array_push(&core->going_paths) == NULL || jai_array_push(&core->going_parts) == NULL) {
            return jai_out_of_memory(core);
        }
    }

    int32_t *going = (int32_t *)core->going_paths.data;
    int64_t *going_parts = (int64_t *)core->going_parts.data;

    int64_t epoch = ++core->poll_epoch;
    for (size_t index = 0; index < polling_count; index++) {
        JAI_PATH(core, polling[index])->polled = epoch;
    }

    size_t going_count = 0;
    for (size_t index = 0; index < track_count; index++) {
        if (going_on(core, tracks[index])) {
            going_parts[going_count] = parts[index];
            going[going_count++] = JAI_TRACK(core, tracks[index])->path;
        }
    }

    int status = JAI_OK;
    size_t flow_size = flow_count * sizeof(int64_t);
    int64_t seen_index = jai_key_map_get(&finder->seen_map, (const uint8_t *)flow, flow_size);
    JaiSeen *seen = seen_index >= 0 ? &JAI_AT(finder->seen, JaiSeen, seen_index) : NULL;
    if (seen != NULL && seen->random_flow == random_flow) {
        int exact = seen->content_size == content_count * sizeof(int64_t) &&
                    (content_count == 0 ||
                     memcmp(finder->contents.data + seen->content_offset, content, seen->content_size) == 0);
        JaiLoop loop = {1, seen->tick, seen->time, tick, time, (uint8_t)exact, 0};
        int held = loop.end_time - loop.start_time > LONG_LOOP_SECONDS;
        int found = 0;
        if (held) {
            status = check_rounds(core, tick, time, tempo, timebase, going, going_parts, going_count,
                                  random_flow, 1, loop.end_tick - loop.start_tick, &found);
        }

        if (status == JAI_OK && (!held || !found)) {
            jai_finder_found(core, &loop);
        }

        return status;
    }

    if (seen == NULL) {
        int added;
        int64_t slot = jai_key_map_put(&finder->seen_map, (const uint8_t *)flow, flow_size,
                                       (int64_t)finder->seen.count, &added);
        seen = slot < 0 ? NULL : jai_array_push(&finder->seen);
    }

    uint64_t offset = finder->contents.size;
    if (seen == NULL || jai_bytes_append(&finder->contents, content, content_count * sizeof(int64_t)) < 0) {
        return jai_out_of_memory(core);
    }

    *seen = (JaiSeen){tick, time, random_flow, offset, content_count * sizeof(int64_t)};

    JaiBytes *key = &core->scratch;
    for (size_t index = 0; index < track_count && status == JAI_OK; index++) {
        int32_t slot = tracks[index];
        int32_t path = JAI_TRACK(core, slot)->path;
        if (!jai_was_jumped(core, path) || JAI_PATH(core, path)->polled == epoch) {
            continue;
        }

        First first;
        status = place_key(core, slot, key);
        if (status == JAI_OK) {
            status = first_at(core, &finder->places, key->data, key->size, tick, time, random_flow, &first);
        }

        JaiPath *entry = JAI_PATH(core, path);
        if (status == JAI_OK && first.random_flow != random_flow && !entry->has_pass) {
            if (!entry->has_last_state && !entry->has_round_repeat) {
                status = mark(core, path);
                entry = JAI_PATH(core, path);
            }

            entry->has_pass = 1;
            entry->pass_ticks = tick - first.tick;
            entry->pass_seconds = time - first.time;
        }
    }

    int any_pass = 0;
    int64_t pass_ticks = 0;
    double pass_seconds = 0.0;
    for (size_t index = 0; index < finder->marked.count && status == JAI_OK; index++) {
        JaiPath *entry = JAI_PATH(core, JAI_AT(finder->marked, int32_t, index));
        if (entry->has_pass) {
            if (!any_pass || entry->pass_ticks > pass_ticks ||
                (entry->pass_ticks == pass_ticks && entry->pass_seconds > pass_seconds)) {
                pass_ticks = entry->pass_ticks;
                pass_seconds = entry->pass_seconds;
            }

            any_pass = 1;
        }
    }

    if (status == JAI_OK && any_pass) {
        int passing = 0, passed = 1, any_polling = polling_count > 0;
        for (size_t index = 0; index < going_count; index++) {
            if (JAI_PATH(core, going[index])->polled != epoch) {
                passing = 1;
                passed = passed && JAI_PATH(core, going[index])->has_pass;
            }
        }

        if (passed && (passing || !any_polling)) {
            JaiLoop loop = {1, tick - pass_ticks, time - pass_seconds, tick, time, 0, 1};
            jai_finder_found(core, &loop);
            return JAI_OK;
        }
    }

    int found;
    if (status == JAI_OK) {
        status = check_rounds(core, tick, time, tempo, timebase, going, going_parts, going_count, random_flow,
                              0, 0, &found);
    }

    return status;
}
