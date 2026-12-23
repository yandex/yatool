from . import mk_common
import logging
import sys

logger = logging.getLogger(__name__)

STATE_MACRO_START = 10
STATE_MACRO_END = 20
STATE_VALUE = 30
STATE_VAL = 35
STATE_COMMENT = 40
STATE_WH = 60
STATE_VALUE_STRING = 70
STATE_NEXT_CHAR = 80
STATE_VALUE_VARIABLE = 90


class ParserException(mk_common.MkLibException):
    pass


class Parser(object):
    def __init__(self, builder):
        self.builder = builder

    def parse_file(self, path, preserve_newlines=False):
        try:
            self.parse(read(path, preserve_newlines=preserve_newlines))
        except Exception:
            logger.error('Unable to parse file %s', path)
            raise

    def parse(self, raw_data):
        state = STATE_MACRO_START
        state_stack = []
        string = ''
        comment = ''
        bracer = ''
        i = 0
        while i < len(raw_data):
            c = raw_data[i]
            if state not in (STATE_VALUE_STRING, STATE_NEXT_CHAR):
                if c == '\r' and state == STATE_COMMENT:
                    i += 1
                    continue
                # Match makefile_lang.rl6's ASCII space class without changing
                # literal/escaped characters or whitespace inside comments.
                if c in ('\t', '\v', '\f', '\r') and state != STATE_COMMENT:
                    c = ' '

            while True:
                if state == STATE_MACRO_START:
                    if c in [' ', '\n']:
                        if c == '\n':
                            self.builder.on_new_line()
                        state_stack.append(state)
                        state = STATE_WH
                        break
                    elif c == '#':
                        state_stack.append(state)
                        state = STATE_COMMENT
                    elif c == '(':
                        if len(string) > 0:
                            self.builder.on_macro_start(string)
                            string = ''
                        else:
                            raise ParserException('Macros without name')
                        state = STATE_VALUE
                        break
                    else:
                        string += c
                        break
                elif state == STATE_VALUE:
                    if c in [' ', '#', '\n', ')']:
                        if len(string) > 0:
                            self.builder.on_value(string)
                            string = ''
                            bracer = ''

                        if c == '#':
                            state_stack.append(state)
                            state = STATE_COMMENT
                        else:
                            if c == '\n':
                                self.builder.on_value_new_line()
                            elif c == ')':
                                self.builder.on_macro_end()
                                state = STATE_MACRO_END
                            elif c == ' ':
                                state_stack.append(state)
                                state = STATE_WH
                            break
                    else:
                        state = STATE_VAL
                elif state == STATE_MACRO_END:
                    if c == ' ':
                        state_stack.append(state)
                        state = STATE_WH
                        break
                    elif c == '#':
                        state_stack.append(state)
                        state = STATE_COMMENT
                    else:
                        self.builder.on_new_line()
                        state = STATE_MACRO_START
                        if c == '\n':
                            break
                elif state == STATE_WH:
                    if c != ' ':
                        state = state_stack.pop()
                    else:
                        break
                elif state == STATE_VAL:
                    if c in [' ', '#', '\n', ')']:
                        state = STATE_VALUE
                    elif c in ['\'', '"'] and not string:
                        # ymake only opens a quoted literal at an argument boundary.
                        state = STATE_VALUE_STRING
                        bracer = c
                        string += c
                        break
                    elif c in ['\\']:
                        state_stack.append(state)
                        state = STATE_NEXT_CHAR
                        string += c
                        break
                    elif c == '(' and string == '$':
                        state = STATE_VALUE_VARIABLE
                        string += c
                        break
                    else:
                        string += c
                        break
                elif state == STATE_VALUE_VARIABLE:
                    # Native makefile atoms may start with $(name); its closing
                    # parenthesis belongs to the argument, not the macro.
                    if c == ')':
                        if string == '$(':
                            raise ParserException('Empty parenthesized variable')
                        state = STATE_VAL
                    elif c in (' ', '\n', '(', '#', '\\'):
                        raise ParserException('Invalid character in parenthesized variable')
                    string += c
                    break
                elif state == STATE_COMMENT:
                    if c == '\n':
                        state = state_stack.pop()
                        if state == STATE_VALUE:
                            self.builder.on_value_comment(comment)
                        else:
                            self.builder.on_comment(comment)
                        comment = ''
                    else:
                        comment += c
                        break
                elif state == STATE_VALUE_STRING:
                    if c == bracer:
                        string += c
                        self.builder.on_value(string)
                        string = ''
                        bracer = ''
                        state = STATE_VALUE
                        break
                    if c == '\\':
                        state_stack.append(state)
                        state = STATE_NEXT_CHAR
                        string += c
                        break
                    else:
                        string += c
                        break
                elif state == STATE_NEXT_CHAR:
                    string += c
                    state = state_stack.pop()
                    break
            i += 1
        if state == STATE_COMMENT:
            state = state_stack.pop()
            if state == STATE_VALUE:
                self.builder.on_value_comment(comment)
            else:
                self.builder.on_comment(comment)
        final_state = state_stack[-1] if state == STATE_WH else state
        if final_state not in (STATE_MACRO_START, STATE_MACRO_END) or string:
            raise ParserException('Unterminated macro or string at end of input')
        self.builder.on_global_end()


def read(path, preserve_newlines=False):
    # The lexer handles line endings outside literals. Translating them here
    # would also change quoted arguments before the lexer can distinguish them.
    if preserve_newlines and sys.version_info[0] >= 3:
        with open(path, 'r', newline='') as f:
            return f.read()

    with open(path, 'rb' if preserve_newlines else 'r') as f:
        return f.read()
