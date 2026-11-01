#include "jaiseq/internal.h"

#define VOICE_MASK  0x07
#define MORE_BYTES  0x80
#define VALUE_BITS  0x7F
#define TEXT_END    0x00
#define TEXT_ESCAPE 0x5C
#define TEXT_VALUE  0x25
#define WAIT_8      0x80
#define WAIT_16     0x88
#define RELEASED    0x08
#define FAMILY_MASK 0xF0
#define PARAM       0x90
#define REG         0xA0
#define TABLE       0xC0
#define REG_OP      0xA9
#define REG_TABLE   0xAA
#define CALL_F      0xC4
#define JMP_F       0xC8

static int has_handler_2(int opcode)
{
    switch (opcode) {
        case 0xB1:
        case 0xB2:
        case 0xB3:
        case 0xB4:
        case 0xB8:
        case 0xB9:
        case 0xBA:
        case 0xBB:
        case 0xE0:
        case 0xE1:
        case 0xE2:
        case 0xE3:
        case 0xE7:
        case 0xE8:
        case 0xE9:
        case 0xEA:
        case 0xEB:
        case 0xEC:
        case 0xED:
        case 0xF1:
        case 0xF3:
        case 0xF4:
        case 0xF5:
        case 0xF6:
        case 0xF7:
        case 0xF8:
        case 0xF9:
        case 0xFF:
            return 1;
        default:
            return (opcode >= 0xC1 && opcode <= 0xCC) || (opcode >= 0xD0 && opcode <= 0xDC);
    }
}

typedef struct {
    const uint8_t *data;
    int64_t size;
} Bytes;

static int byte_at(Bytes bytes, int64_t position, int64_t *value)
{
    if (position < 0 || position >= bytes.size) {
        return 0;
    }

    *value = bytes.data[position];
    return 1;
}

static int number_at(Bytes bytes, int64_t position, int size, int64_t *value)
{
    if (position < 0 || position + size > bytes.size) {
        return 0;
    }

    int64_t number = 0;
    for (int index = 0; index < size; index++) {
        number = number << 8 | bytes.data[position + index];
    }

    *value = number;
    return 1;
}

static int operand_size(int kind)
{
    return kind == JAI_U16 ? 2 : kind == JAI_U24 ? 3 : 1;
}

static int variable_length(Bytes bytes, const JaiDialect *dialect, int64_t *position, int64_t *value)
{
    int64_t number = 0;
    for (int size = 1; size <= dialect->variable_length_bytes; size++) {
        int64_t byte;
        if (!byte_at(bytes, (*position)++, &byte)) {
            return 0;
        }

        number = number << 7 | (byte & VALUE_BITS);
        if (!(byte & MORE_BYTES)) {
            *value = number;
            return 1;
        }
    }

    return 0;
}

static int printf_end(Bytes bytes, const JaiDialect *dialect, int64_t position, int64_t *end)
{
    int64_t index = 0;
    int64_t values = 0;
    int terminated = 0;
    while (index < dialect->printf_buffer) {
        int64_t byte;
        if (!byte_at(bytes, position++, &byte)) {
            return 0;
        }

        if (byte == TEXT_END) {
            terminated = 1;
            break;
        }

        if (byte == TEXT_ESCAPE || byte == TEXT_VALUE) {
            int64_t following;
            if (!byte_at(bytes, position++, &following)) {
                return 0;
            }

            if (following == TEXT_END) {
                terminated = 1;
                break;
            }

            if (byte == TEXT_VALUE) {
                values++;
                index++;
            }
        }

        index++;
    }

    (void)terminated;
    if (position + values > bytes.size) {
        return 0;
    }

    *end = position + values;
    return 1;
}

static int covered_operands(int64_t prefix, int64_t mask)
{
    int count = (int)(prefix & 0x07) + 1;
    int covered = 0;
    for (int index = 0; index < count; index++) {
        if (mask & (0x80 >> index)) {
            covered |= 1 << index;
        }
    }

    return covered;
}

static int read_operands(Bytes bytes, const JaiInfo *info, int covered, int64_t position, JaiCommand *command)
{
    command->count = info->count;
    command->registers = 0;
    for (int index = 0; index < info->count; index++) {
        int kind = (covered >> index & 1) ? JAI_REGISTER : info->kinds[index];
        int size = operand_size(kind);
        if (!number_at(bytes, position, size, &command->operands[index])) {
            return 0;
        }

        if (kind == JAI_REGISTER) {
            command->registers = (uint8_t)(command->registers | 1 << index);
        }

        position += size;
    }

    command->end = position;
    return 1;
}

//
// JAudio2
//

static int decode_2(Bytes bytes, const JaiDialect *dialect, int64_t start, JaiCommand *command)
{
    int64_t byte;
    if (!byte_at(bytes, start, &byte)) {
        return 0;
    }

    if (byte >= dialect->notes_start && byte < dialect->notes_stop) {
        int64_t flags, velocity;
        if (!byte_at(bytes, start + 1, &flags) || !byte_at(bytes, start + 2, &velocity)) {
            return 0;
        }

        int64_t position = start + 3;
        if (flags & VOICE_MASK) {
            command->kind = JAI_NOTE_ON;
            command->operands[0] = flags & VOICE_MASK;
            command->operands[1] = byte;
            command->operands[2] = velocity;
            command->end = position;
            return 1;
        }

        int64_t length;
        if (!variable_length(bytes, dialect, &position, &length)) {
            return 0;
        }

        command->kind = JAI_GATE;
        command->operands[0] = byte;
        command->operands[1] = velocity;
        command->operands[2] = length;
        command->operands[3] = flags;
        command->end = position;
        return 1;
    }

    if (byte >= dialect->note_offs_start && byte < dialect->note_offs_stop) {
        int64_t voice = byte & VOICE_MASK;
        command->kind = voice ? JAI_NOTE_OFF : JAI_GATE_OFF;
        command->operands[0] = voice;
        command->end = start + 1;
        return 1;
    }

    int64_t position = start + 1;
    int covered = 0;
    int64_t opcode = byte;
    if (byte >= dialect->prefixes_start && byte < dialect->prefixes_stop) {
        int64_t mask;
        if (!byte_at(bytes, position, &mask) || !byte_at(bytes, position + 1, &opcode)) {
            return 0;
        }

        covered = covered_operands(byte, mask);
        position += 2;
    }

    if (opcode < dialect->first_opcode) {
        return 0;
    }

    const JaiInfo *info = &dialect->info[opcode];
    command->opcode = (uint8_t)opcode;
    if (info->layout == JAI_LAYOUT_EXTENDED) {
        int64_t extended;
        if (!byte_at(bytes, position, &extended) || extended >= dialect->extended_count) {
            return 0;
        }

        command->kind = JAI_NOTHING;
        command->end = position + 1;
        return 1;
    }

    if (info->layout == JAI_LAYOUT_VARIABLE_LENGTH) {
        if (!variable_length(bytes, dialect, &position, &command->operands[0])) {
            return 0;
        }

        command->kind = JAI_WAIT;
        command->end = position;
        return 1;
    }

    if (info->layout == JAI_LAYOUT_TEXT) {
        command->kind = JAI_NOTHING;
        return printf_end(bytes, dialect, position, &command->end);
    }

    if (!read_operands(bytes, info, covered, position, command)) {
        return 0;
    }

    if (!has_handler_2((int)opcode)) {
        command->kind = JAI_NOTHING;
    } else {
        command->kind = command->registers ? JAI_HANDLE_REGISTERS : JAI_HANDLE;
    }

    return 1;
}

//
// JAudio1
//

static int custom_kinds(int64_t opcode, int64_t first, int64_t second, uint8_t *kinds)
{
    int count = 0;
    kinds[count++] = JAI_U8;
    if (opcode == CALL_F || opcode == JMP_F) {
        if (!(first & 0x80)) {
            kinds[count++] = JAI_U24;
        } else if (!(first & 0x40)) {
            kinds[count++] = JAI_REGISTER;
        } else {
            kinds[count++] = JAI_REGISTER;
            kinds[count++] = (first & 0x20) ? JAI_REGISTER : JAI_U24;
        }

        return count;
    }

    static const uint8_t sources[4] = {JAI_REGISTER, JAI_U8, JAI_U8, JAI_U16};
    if (opcode == REG_TABLE && (first & 0x0F) == (REG_OP & 0x0F)) {
        opcode = REG_OP;
        first = second;
        kinds[count++] = JAI_U8;
    }

    kinds[count++] = JAI_U8;
    if (opcode == REG_TABLE) {
        kinds[count++] = JAI_REGISTER;
        kinds[count++] = sources[(first & 0x0C) >> 2];
    } else if ((first & 0x0C) != 0x08) {
        kinds[count++] = sources[(first & 0x0C) >> 2];
    }

    return count;
}

static int read_custom(Bytes bytes, int64_t position, int64_t opcode, JaiCommand *command)
{
    int64_t first, second = 0;
    if (!byte_at(bytes, position, &first)) {
        return 0;
    }

    if (position + 1 < bytes.size) {
        second = bytes.data[position + 1];
    }

    uint8_t kinds[JAI_MAX_OPERANDS];
    int count = custom_kinds(opcode, first, second, kinds);
    command->count = (uint8_t)count;
    command->registers = 0;
    for (int index = 0; index < count; index++) {
        int size = operand_size(kinds[index]);
        if (!number_at(bytes, position, size, &command->operands[index])) {
            return 0;
        }

        if (kinds[index] == JAI_REGISTER) {
            command->registers = (uint8_t)(command->registers | 1 << index);
        }

        position += size;
    }

    command->kind = JAI_INSTRUCTION_1;
    command->opcode = (uint8_t)opcode;
    command->end = position;
    return 1;
}

static int decode_1(Bytes bytes, const JaiDialect *dialect, int64_t start, JaiCommand *command)
{
    int64_t byte;
    if (!byte_at(bytes, start, &byte)) {
        return 0;
    }

    if (byte >= dialect->notes_start && byte < dialect->notes_stop) {
        int64_t flags, velocity;
        if (!byte_at(bytes, start + 1, &flags) || !byte_at(bytes, start + 2, &velocity)) {
            return 0;
        }

        command->kind = JAI_NOTE_1;
        command->operands[0] = byte;
        command->operands[1] = flags;
        command->operands[2] = velocity;
        command->operands[3] = JAI_NONE;
        command->operands[4] = JAI_NONE;
        if (flags & VOICE_MASK) {
            command->end = start + 3;
            return 1;
        }

        int size = (int)(flags >> 3 & 0x03);
        if (!byte_at(bytes, start + 3, &command->operands[3]) ||
            !number_at(bytes, start + 4, size, &command->operands[4])) {
            return 0;
        }

        command->end = start + 4 + size;
        return 1;
    }

    if (byte == WAIT_8 || byte == WAIT_16) {
        int size = byte == WAIT_8 ? 1 : 2;
        if (!number_at(bytes, start + 1, size, &command->operands[0])) {
            return 0;
        }

        command->kind = JAI_WAIT_1;
        command->end = start + 1 + size;
        return 1;
    }

    if (byte > WAIT_8 && byte < PARAM) {
        command->kind = JAI_NOTE_OFF_1;
        command->operands[0] = byte & VOICE_MASK;
        command->operands[1] = JAI_NONE;
        command->end = start + 1;
        if (byte & RELEASED) {
            if (!byte_at(bytes, start + 1, &command->operands[1])) {
                return 0;
            }

            command->end = start + 2;
        }

        return 1;
    }

    int64_t family = byte & FAMILY_MASK;
    if (family == PARAM || family == REG) {
        if (byte == REG_OP || byte == REG_TABLE) {
            return read_custom(bytes, start + 1, byte, command);
        }

        command->kind = JAI_INSTRUCTION_1;
        command->opcode = (uint8_t)byte;
        return read_operands(bytes, &dialect->info[byte], 0, start + 1, command);
    }

    int64_t position = start + 1;
    int covered = 0;
    int64_t opcode = byte;
    if (byte >= dialect->prefixes_start && byte < dialect->prefixes_stop) {
        int64_t mask;
        if (!byte_at(bytes, position, &opcode) || !byte_at(bytes, position + 1, &mask)) {
            return 0;
        }

        covered = covered_operands(byte, mask);
        position += 2;
        if (opcode < TABLE) {
            return 0;
        }
    } else if (byte < TABLE) {
        return 0;
    }

    const JaiInfo *info = &dialect->info[opcode];
    if (info->layout == JAI_LAYOUT_TEXT) {
        command->kind = JAI_PRINTF_1;
        return printf_end(bytes, dialect, position, &command->end);
    }

    if (opcode == CALL_F || opcode == JMP_F) {
        if (!read_custom(bytes, position, opcode, command)) {
            return 0;
        }
    } else {
        command->kind = JAI_INSTRUCTION_1;
        command->opcode = (uint8_t)opcode;
        if (!read_operands(bytes, info, covered, position, command)) {
            return 0;
        }
    }

    command->custom = info->layout == JAI_LAYOUT_CUSTOM;
    return 1;
}

//
// The prepared commands
//

const JaiCommand *jai_command_at(JaiCore *core, int64_t position)
{
    int64_t index;
    if (jai_int_map_get(&core->prepared_map, position, &index)) {
        return &JAI_AT(core->prepared, JaiCommand, index);
    }

    JaiCommand *command = jai_array_push(&core->prepared);
    if (command == NULL) {
        jai_out_of_memory(core);
        return NULL;
    }

    Bytes bytes = {core->data, core->size};
    int decoded = core->generation == JAI_GENERATION_1 ? decode_1(bytes, &core->dialect, position, command)
                                                       : decode_2(bytes, &core->dialect, position, command);
    if (!decoded) {
        command->kind = JAI_NOT_CODE;
        command->end = position;
    }

    index = (int64_t)core->prepared.count - 1;
    if (jai_int_map_set(&core->prepared_map, position, index) < 0) {
        jai_out_of_memory(core);
        return NULL;
    }

    return command;
}

int jai_read_bytes(JaiCore *core, int64_t offset, int size, int64_t *value)
{
    offset &= U32;
    Bytes bytes = {core->data, core->size};
    return number_at(bytes, offset, size, value);
}
