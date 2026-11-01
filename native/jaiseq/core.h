#ifndef PYSAR_CORE_JAISEQ_CORE_H
#define PYSAR_CORE_JAISEQ_CORE_H

#include <stdint.h>
#include "jaiseq/buffers.h"

#define JAI_GENERATION_1 1
#define JAI_GENERATION_2 2

#define JAI_OK     0
#define JAI_FAILED -1
#define JAI_HANG   1

#define JAI_CHILDREN              16
#define JAI_STACK_DEPTH           8
#define JAI_PORTS                 16
#define JAI_SLOTS                 8
#define JAI_GATE_SLOT             0
#define JAI_MAX_OPERANDS          8
#define JAI_REGISTERS_2           14
#define JAI_REGISTERS_1           32
#define JAI_MOVERS                6
#define JAI_TIMED                 18
#define JAI_MIX_LINES             6
#define JAI_FILTER_TAPS           8
#define JAI_INTERRUPTS_1          8
#define JAI_MAX_COMMANDS_PER_TICK 0x10000
#define JAI_NONE                  (-1)

#define JAI_END_FINISHED      1
#define JAI_END_STALLED       2
#define JAI_END_ENDLESS_NOTES 3
#define JAI_END_HUNG          4

enum {
    JAI_LAYOUT_OPERANDS,
    JAI_LAYOUT_VARIABLE_LENGTH,
    JAI_LAYOUT_TEXT,
    JAI_LAYOUT_EXTENDED,
    JAI_LAYOUT_CUSTOM
};
enum { JAI_U8, JAI_U16, JAI_U24, JAI_REGISTER };

typedef struct {
    uint8_t layout;
    uint8_t count;
    uint8_t kinds[JAI_MAX_OPERANDS];
} JaiInfo;

typedef struct {
    int generation;
    int notes_start, notes_stop;
    int note_offs_start, note_offs_stop;
    int prefixes_start, prefixes_stop;
    int first_opcode;
    int extended_count;
    int variable_length_bytes;
    int printf_buffer;
    JaiInfo info[256];
} JaiDialect;

enum {
    JAI_NOTHING,
    JAI_HANDLE,
    JAI_HANDLE_REGISTERS,
    JAI_NOTE_ON,
    JAI_GATE,
    JAI_NOTE_OFF,
    JAI_GATE_OFF,
    JAI_WAIT,
    JAI_NOT_CODE,
    // JAudio1's
    JAI_NOTE_1,
    JAI_NOTE_OFF_1,
    JAI_WAIT_1,
    JAI_INSTRUCTION_1,
    JAI_PRINTF_1,
};

typedef struct {
    int64_t end;
    uint8_t kind;
    uint8_t opcode;
    uint8_t count;
    uint8_t registers;
    uint8_t custom;
    int64_t operands[JAI_MAX_OPERANDS];
} JaiCommand;

//
// Tracks
//

typedef struct {
    double value;
    double target;
    int64_t ticks;
} JaiMover;

typedef struct {
    double value;
    double target;
    double duration;
    double step;
} JaiTimed;

typedef struct {
    int64_t identity;
    int64_t content;
} JaiTable;

typedef struct {
    int64_t target;
    double rate;
    JaiTable attack;
    JaiTable release;
    double width;
    double vertex;
    uint8_t release_continues;
} JaiOscillator;

typedef struct {
    double volume;
    double pitch;
    double pan;
    double fx_mix;
    double dolby;
} JaiCombined;

typedef struct {
    int32_t refs;
    int32_t parent;
    int32_t path;
    int32_t depth;
    uint8_t index;
    uint8_t is_open;
    int32_t children[JAI_CHILDREN];
    int64_t position;
    int32_t stack_depth;
    int64_t returns[JAI_STACK_DEPTH];
    int64_t counts[JAI_STACK_DEPTH];
    int64_t wait;
    uint8_t waits_for_note;
    // JAudio2's interrupts
    int64_t interrupt_table;
    int64_t interrupt_mask;
    int64_t interrupts;
    uint8_t has_interrupted_at;
    int64_t interrupted_at;
    int64_t timer_count;
    int64_t timer;
    int64_t timer_interval;
    int64_t registers[JAI_REGISTERS_1];
    int64_t ports[JAI_PORTS];
    int64_t imports;
    int64_t exports;
    JaiMover movers[JAI_MOVERS];
    uint8_t movers_moving;
    int64_t transpose;
    int64_t latest_key;
    int64_t bend_sense;
    int64_t gate_rate;
    int64_t skip_samples;
    int64_t bank;
    int64_t program;
    int64_t note_on_priority;
    int64_t release_priority;
    double pan_power;
    int64_t direct_release;
    double vibrato_depth;
    double vibrato_rate;
    double tremolo_depth;
    double tremolo_rate;
    int64_t vibrato_delay;
    int64_t tremolo_delay;
    uint8_t has_envelope[2];
    int64_t envelopes[2];
    uint8_t has_adsr;
    int64_t adsr[4];
    double envelope_scales[2];
    int64_t mix[JAI_MIX_LINES];
    int64_t fir[JAI_FILTER_TAPS];
    int64_t iir[JAI_FILTER_TAPS];
    int64_t filter_mode;
    int64_t iir_cutoff;
    uint8_t muted;
    int64_t timebase;
    double ticks_per_subframe;
    uint8_t tied;
    int64_t slots[JAI_SLOTS];
    uint8_t has_gate_release;
    int64_t gate_release;
    int64_t key_sweep;
    // The values last reported (JAudio2)
    uint8_t has_reported;
    double reported[19];
    uint8_t has_numbered_flow;
    uint8_t has_numbered_content;
    int64_t numbered_flow;
    int64_t numbered_content;
    JaiBytes numbered_flow_state;
    JaiBytes numbered_content_state;
    uint8_t has_content_image;
    int64_t content_image_number;
    int64_t content_image_epoch;
    JaiBytes content_image;
    // JAudio1's (Jai1Track)
    JaiTimed timed[JAI_TIMED];
    int64_t flags;
    int64_t tempo;
    uint8_t tempo_set;
    double accumulator;
    double tempo_factor;
    int64_t time_relation;
    int64_t pause_status;
    int64_t final_transpose;
    int64_t last_note;
    int64_t note_flags;
    uint8_t gate_mode;
    uint8_t note_played;
    int64_t note_ticks;
    int64_t enabled;
    int64_t raised;
    int64_t active;
    int64_t handlers[JAI_INTERRUPTS_1];
    int64_t saved_position;
    int64_t saved_wait;
    int64_t routes[2];
    JaiOscillator oscillators[2];
    uint8_t has_reported_oscillator[2];
    JaiOscillator reported_oscillators[2];
    int64_t pan_types[3];
    int64_t parent_pan_types[3];
    int64_t child_mutes;
    int64_t connection;
} JaiTrack;

typedef struct {
    int32_t depth;
    uint64_t offset;
    uint64_t number;
    int32_t open_slot;
    uint8_t muted;
    uint8_t opened;
    int64_t jumped;
    uint8_t dirty;
    uint8_t spinning;
    uint8_t moving;
    uint8_t watching;
    int64_t last_note;
    uint8_t has_reported;
    double reported[19];
    uint8_t has_combined;
    JaiCombined combined;
    uint8_t has_round;
    uint8_t round_listed;
    int64_t round_tick;
    uint8_t round_spins;
    JaiBytes round_state;
    int64_t heard;
    uint8_t has_last_state;
    int64_t last_state;
    uint8_t has_pass;
    int64_t pass_ticks;
    double pass_seconds;
    uint8_t has_round_repeat;
    int64_t repeat_start_tick;
    double repeat_start_time;
    int64_t repeat_ticks;
    double repeat_seconds;
    int64_t polled;
    // The number as a Python int
    void *number_object;
} JaiPath;

//
// Voices and events
//

typedef struct {
    int64_t number;
    int32_t track;
    int64_t key;
    uint8_t has_duration;
    double duration;
    double release;
    double peak_release;
    double decay_start;
    double decay_end;
    int64_t priority;
    uint8_t released;
    double started;
    uint8_t has_end;
    double ends_at;
    int64_t order;
    uint8_t has_release_priority;
    int64_t release_priority;
} JaiVoice;

enum {
    JAI_EVENT_NOTE_ON,
    JAI_EVENT_NOTE_OFF,
    JAI_EVENT_TRACK_CHANGE,
    JAI_EVENT_OSCILLATOR_CHANGE,
    JAI_EVENT_PLAYER_CHANGE,
    JAI_EVENT_TRACK_START,
    JAI_EVENT_TRACK_END,
    JAI_EVENT_END,
};

#define JAI_HAS_LENGTH  0x01
#define JAI_HAS_ATTACK  0x02
#define JAI_HAS_DECAY   0x04
#define JAI_HAS_SUSTAIN 0x08
#define JAI_HAS_RELEASE 0x10
#define JAI_HAS_HOLD    0x20
#define JAI_HAS_SWEEP   0x40

typedef struct {
    int64_t voice;
    int64_t key;
    int64_t velocity;
    int64_t length;
    int64_t program;
    int64_t priority;
    int64_t attack;
    int64_t decay;
    int64_t sustain;
    int64_t release;
    int64_t hold;
    int64_t sweep_semitones;
    int64_t sweep_length;
    int64_t bank;
    uint8_t has;
    uint8_t continues;
} JaiNote;

typedef struct {
    uint8_t kind;
    int64_t tick;
    double time;
    int32_t track;
    int64_t serial;
    void *object;
    union {
        JaiNote note;
        struct {
            int64_t voice;
            uint8_t immediate;
            uint8_t has_release;
            int64_t release;
            uint8_t has_at;
            double at;
        } off;
        struct {
            int64_t parameter;
            double value;
            int64_t lfo;
        } change;
        struct {
            int64_t slot;
            JaiOscillator oscillator;
        } oscillator;
        struct {
            int64_t parameter;
            int64_t value;
        } player;
        int64_t position;
        int64_t reason;
    } u;
} JaiEvent;

enum { JAI_TEMPO, JAI_TIMEBASE };
enum {
    JAI_P_VOLUME,
    JAI_P_PITCH,
    JAI_P_PAN,
    JAI_P_FX_MIX,
    JAI_P_DOLBY,
    JAI_P_DIST_FILTER,
    JAI_P_VIBRATO_DEPTH,
    JAI_P_VIBRATO_RATE,
    JAI_P_VIBRATO_DELAY,
    JAI_P_TREMOLO_DEPTH,
    JAI_P_TREMOLO_RATE,
    JAI_P_TREMOLO_DELAY,
    JAI_P_IIR_CUTOFF,
    JAI_P_MIX,
    JAI_P_BEND,
    JAI_P_PAN_POWER,
    JAI_P_OSC_ROUTE,
    JAI_P_COUNT,
};

typedef struct {
    int64_t tick;
    int32_t track;
    char message[128];
} JaiWarning;

typedef struct {
    int32_t track;
    int64_t position;
    int64_t after;
    size_t first;
    size_t last;
} JaiTraced;

typedef struct {
    uint8_t found;
    int64_t start_tick;
    double start_time;
    int64_t end_tick;
    double end_time;
    uint8_t exact;
    uint8_t random;
} JaiLoop;

typedef struct {
    int64_t tick;
    double time;
    int64_t random_flow;
    uint64_t content_offset;
    uint64_t content_size;
} JaiSeen;

typedef struct {
    int32_t track;
    double time;
    JaiNote note;
} JaiHeardNote;

typedef struct {
    JaiLoop loop;
    uint8_t provisional;
    JaiKeyMap seen_map;
    JaiArray seen;
    JaiBytes contents;
    JaiKeyMap places;
    JaiKeyMap states;
    JaiArray firsts;
    JaiArray marked;
    uint8_t has_last_tick;
    int64_t last_tick;
    double last_time;
    JaiIntMap notes_map;
    JaiArray notes;
    JaiIntMap starts;
    JaiArray heard_paths;
} JaiFinder;

//
// The player
//

typedef struct JaiCore {
    int generation;
    JaiDialect dialect;
    const uint8_t *data;
    int64_t size;
    // The Python bytes object that holds data
    void *data_object;
    // The prepared commands
    JaiIntMap prepared_map;
    JaiArray prepared;
    int64_t *starts;
    uint8_t *starts_commands;
    int64_t start_count;

    // Settings
    int64_t start_position;
    JaiArray muted_paths;
    JaiBytes muted_bytes;
    int64_t port_count;
    int64_t port_numbers[JAI_PORTS];
    int64_t port_values[JAI_PORTS];
    uint8_t has_sync;
    JaiIntMap sync_answers;
    uint32_t random_state;
    int64_t random_v0;
    int64_t random_v1;
    int64_t voice_limit;
    uint8_t ends_reported;
    // A Python object
    void *voice_model;
    uint8_t no_instruments;
    double subframe_seconds;
    // PlayerCore
    int64_t tempo;
    int64_t timebase;
    int64_t tick;
    double time;
    uint8_t ended;
    uint8_t started;
    int64_t subframe;
    float accumulator;
    uint8_t clock_free;
    JaiArray events;
    size_t step_start;
    JaiArray warnings;
    JaiArray silences;
    int64_t voice_count;
    // Voices
    JaiArray voices;
    JaiArray free_voices;
    JaiIntMap sounding;
    double ended_until;
    JaiHeap endings;
    int64_t order;
    JaiArray tracks;
    JaiArray free_tracks;
    JaiArray open_tracks;
    int64_t open_count;
    int32_t root;
    JaiArray paths;
    JaiKeyMap path_ids;
    JaiBytes path_bytes;
    // JaiPlayer
    JaiHeap gates;
    uint8_t changed;
    uint8_t tempo_synced;
    JaiKeyMap flows;
    JaiKeyMap contents;
    int32_t busy;
    int32_t going;
    int64_t jump_epoch;
    JaiArray jumped;
    int64_t random_flow;
    uint8_t ran;
    int64_t reached;
    int64_t arguments[8];
    JaiIntMap timeouts;
    JaiHeap timeout_heap;
    JaiArray last_notes;
    int32_t requested;
    uint8_t has_request;
    JaiBytes request_path;
    int32_t request_path_id;
    int64_t request_port_count;
    int64_t request_port_numbers[64];
    int64_t request_port_values[64];
    uint8_t has_request_done;
    int64_t request_done_port;
    int64_t request_done_value;
    uint8_t direct;
    uint8_t done;
    JaiArray following;
    JaiArray spinning;
    uint8_t skipping;
    JaiArray dirty;
    uint8_t stale_all;
    JaiArray stale;
    JaiKeyMap table_contents;
    JaiArray table_points;
    JaiBytes table_bytes;
    int64_t table_identities;
    JaiTable vibrato_table;
    JaiTable tremolo_table;
    JaiTable release_table;
    JaiArray round_paths;
    int64_t event_serial;
    JaiFinder finder;
    int64_t loop_version;
    int64_t number_epoch;
    JaiBytes image_bytes;
    int64_t poll_epoch;
    uint8_t failure;
    uint8_t tracing;
    JaiArray traced;
    void *gil;
    uint8_t may_release;
    JaiBytes scratch;
    JaiBytes state_bytes;
    JaiArray loop_flow;
    JaiArray loop_content;
    JaiArray loop_parts;
    JaiArray loop_tracks;
    JaiArray going_paths;
    JaiArray going_parts;
} JaiCore;

#define JAI_FAILURE_PYTHON 1
#define JAI_FAILURE_MEMORY 2

int jai_out_of_memory(JaiCore *core);

#define JAI_TRACK(core, slot)  (&JAI_AT((core)->tracks, JaiTrack, (slot)))
#define JAI_PATH(core, id)     (&JAI_AT((core)->paths, JaiPath, (id)))
#define JAI_VOICE(core, index) (&JAI_AT((core)->voices, JaiVoice, (index)))

#endif
