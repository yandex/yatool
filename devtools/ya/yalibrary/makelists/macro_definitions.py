from . import mk_common
from yalibrary.makelists import macro_signatures

import functools
from collections import deque

import typing as tp

TYPE_UNKNOWN = -1
TYPE_MACRO = 100
TYPE_MACRO_MODIFIER = 101
TYPE_VALUE = 200
TYPE_COMMENT = 300
TYPE_COMM_ELEMENT = 301
TYPE_COMM_INSIDE = 302
TYPE_COMM_TRAILING = 303

# These macros use columns, except for a compact single positional item, e.g.
# PEERDIR(
#     lib1
#     lib2
# )
COLUMNAR_LIST_MACROS = {
    'ADDINCL',
    'CFLAGS',
    'DEPENDS',
    'FILES',
    'NO_CHECK_IMPORTS',
    'PEERDIR',
    'PY_REGISTER',
    'PY_SRCS',
    'RECURSE',
    'RECURSE_FOR_TESTS',
    'RECURSE_ROOT_RELATIVE',
    'RESOURCE_FILES',
    'SRCS',
    'TEST_SRCS',
    'RESOURCE',
    'RUN_PROGRAM',
    'RUN_PYTHON3',
    'RUN_PY3_PROGRAM',
    'RUN_LUA',
    'RUN_JAVA_PROGRAM',
    'LUA',
}

# These macros use columns even for a single positional item, e.g.
# DATA_FILES(
#     path/to/file
# )
ALWAYS_COLUMNAR_LIST_MACROS = {
    'DATA',
    'DATA_FILES',
}

ONE_LINE_MACROS = {
    'BASE_CODEGEN',
    'BUILDWITH_CYTHON',
    'BUILD_CATBOOST',
    'BUILD_MN',
    'BUILD_ONLY_IF',
    'CONFIGURE_FILE',
    'COPY_FILE',
    'COPY_FILE_WITH_CONTEXT',
    'DECLARE_EXTERNAL_HOST_RESOURCES_BUNDLE_BY_JSON',
    'DECLARE_EXTERNAL_RESOURCE',
    'DLL_FOR',
    'DOCS_CONFIG',
    'END',
    'ENDIF',
    'GEN_SCHEEME2',
    'MESSAGE',
    'NO_BUILD_IF',
    'PY_MAIN',
    'SOURCE_GROUP',
    'SRC',
    'SRC_C_AVX',
    'SRC_C_AVX2',
    'SRC_C_AVX512',
    'SRC_C_SSE2',
    'SRC_C_SSE3',
    'SRC_C_SSE41',
    'SRC_C_SSSE3',
    'SRC_C_XOP',
    'TASKLET_REG',
}

MAX_OUTPUT_STRING_LEN = 110
MAX_COMPACT_CALL_LEN = 80
MAX_MERGED_LIST_LINES = 512


class ArgumentLayout(object):
    # Keep macro-specific syntax out of the lexer: the same word can be a flag,
    # a single-value parameter, or a list parameter in different macros. Styling
    # needs these boundaries to make each argument's scope visible without
    # changing the AST used by project-editing tools. Existing typed values
    # (e.g. GLOBAL sources) retain their own parsers and formatting.
    def __init__(
        self,
        keywords=None,
        prefixes=(),
        positional_arity=1,
        leading_flags=(),
        command=False,
        literal_keyword_values=False,
        option_pairs=False,
        coalesce_named_lists=True,
    ):
        # type: (tp.Optional[tp.Dict[str, tp.Optional[int]]], tp.Iterable[str], tp.Optional[int], tp.Iterable[str], bool, bool, bool, bool) -> None
        # Arity 0 denotes a switch, 1 a scalar, and None a list up to the next keyword.
        # Prefixes may chain before one value; leading flags apply once each before positional values.
        self.keywords = keywords or {}
        self.prefixes = frozenset(prefixes)
        self.positional_arity = positional_arity
        self.leading_flags = frozenset(leading_flags)
        self.command = command
        self.option_pairs = command or option_pairs
        self.literal_keyword_values = literal_keyword_values
        self.coalesce_named_lists = coalesce_named_lists

    def groups(self, nodes):
        # type: (tp.Iterable[Node]) -> tp.Iterator[tp.List[Node]]
        group = []
        remaining = self.positional_arity
        pending_prefix = False
        pending_literal_value = False
        leading_flags = set(self.leading_flags)
        for node in nodes:
            if node.node_type != TYPE_VALUE:
                group.append(node)
                continue

            name = mk_common.literal_argument(node.name) or node.name
            prefix = name in self.prefixes and not pending_literal_value
            keyword = name in self.keywords and not pending_literal_value
            pending_literal_value = False
            leading_flag = name in leading_flags
            if leading_flag:
                leading_flags.remove(name)
            else:
                leading_flags.clear()
            if prefix or keyword or leading_flag:
                if group and not (prefix and pending_prefix):
                    yield group
                    group = []
                group.append(node)
                pending_prefix = prefix
                remaining = 1 if prefix else self.keywords.get(name, 0)
                pending_literal_value = self.literal_keyword_values and keyword and remaining == 1
            else:
                group.append(node)
                pending_prefix = False
                if remaining is not None:
                    remaining -= 1

            if remaining == 0:
                yield group
                group = []
                remaining = self.positional_arity

        if group:
            yield group

    def _coalesced_groups(self, nodes):
        # type: (tp.Iterable[Node]) -> tp.Iterator[tp.List[Node]]
        # ymake accumulates repeated array keywords (NAME[]). Coalesce complete
        # adjacent groups for display, keeping the editing AST and comments intact.
        previous = []
        previous_name = None
        for group in self.groups(nodes):
            name = (
                group[0].name
                if self.coalesce_named_lists
                and len(group) > 1
                and group[0].name in self.keywords
                and self.keywords[group[0].name] is None
                # Brackets reset ymake's argument scope. Quoted words may be
                # keywords after ymake unquotes them, as can variable expansion
                # or splitting escaped atoms when forwarding to another macro.
                and all(
                    node.node_type == TYPE_VALUE
                    and not node.children
                    and node.name not in ('[', ']')
                    and '"' not in node.name
                    and "'" not in node.name
                    and '$' not in node.name
                    and '\\' not in node.name
                    and '\n' not in node.name
                    and '\r' not in node.name
                    for node in group
                )
                else None
            )
            if name is not None and name == previous_name and len(previous) + len(group) - 1 <= MAX_MERGED_LIST_LINES:
                previous.extend(group[1:])
            else:
                if previous:
                    yield previous
                previous = group
                previous_name = name
        if previous:
            yield previous

    @staticmethod
    def _option_pair_starts(nodes, command_pending, options_ended):
        # type: (tp.List[Node], bool, bool) -> tp.Tuple[tp.Set[int], bool]
        # CLI signatures are unavailable here. This visual heuristic keeps an
        # option with its sole following value; it never changes argument order.
        # Multiple values stay columnar, and comments must not be crossed.
        pairs = set()
        for index, node in enumerate(nodes):
            if node.node_type != TYPE_VALUE:
                continue
            if command_pending:
                command_pending = False
                continue
            option = mk_common.literal_argument(node.name)
            option = node.name if option is None else option
            if option == '--':
                options_ended = True
            if (
                options_ended
                or not option.startswith('-')
                or option == '-'
                or '=' in option
                or any(child.node_type == TYPE_COMMENT for child in node.children)
                or index + 1 == len(nodes)
            ):
                continue
            value = nodes[index + 1]
            if value.node_type != TYPE_VALUE or (mk_common.literal_argument(value.name) or value.name).startswith('-'):
                continue
            following = index + 2
            while following < len(nodes) and nodes[following].node_type != TYPE_VALUE:
                following += 1
            if following == len(nodes) or (
                mk_common.literal_argument(nodes[following].name) or nodes[following].name
            ).startswith('-'):
                pairs.add(index)
        return pairs, options_ended

    def write(self, nodes):
        # type: (tp.Iterable[Node]) -> tp.List[str]
        # Lists need a stable item-per-line layout for reviewable additions and
        # removals. Scalar parameters and prefixes instead belong with one value.
        out = []
        command_pending = self.command
        options_ended = False
        for group in self._coalesced_groups(nodes):
            first_value = next((node for node in group if node.node_type == TYPE_VALUE), None)
            first_name = (mk_common.literal_argument(first_value.name) or first_value.name) if first_value else None
            columnar = first_name in self.keywords and self.keywords[first_name] is None
            # Width is soft for fixed-arity groups: a wrapped resource pair or
            # scalar parameter would hide the relationship styling should show.
            wrap_positional = (
                self.positional_arity is None and first_value is not None and first_name not in self.keywords
            )
            command_group = self.command and wrap_positional
            pair_group = self.option_pairs and wrap_positional
            option_pairs = set()
            if pair_group:
                option_pairs, options_ended = self._option_pair_starts(group, command_pending, options_ended)
            indent = '    ' if command_group and not command_pending else ''
            list_pending = columnar
            line = ''
            for index, node in enumerate(group):
                if node.node_type != TYPE_VALUE:
                    if line:
                        out.append(line)
                        line = ''
                    out.extend(indent + part for part in node._write())
                    continue

                # Value names are indivisible here: wrapping a quoted argument
                # inside its name would change the string passed to ymake.
                value_lines = node._write_atom()
                if list_pending:
                    out.extend(value_lines)
                    list_pending = False
                    indent = '    '
                    continue
                if command_group and command_pending:
                    out.extend(value_lines)
                    command_pending = False
                    indent = '    '
                    continue
                if len(value_lines) != 1:
                    if line:
                        out.append(line)
                        line = ''
                    out.extend(indent + part for part in value_lines)
                    continue
                value = value_lines[0]
                join_previous = (
                    index - 1 in option_pairs
                    if pair_group
                    else not columnar
                    and (not wrap_positional or len(line) + len(value) + 1 <= MAX_OUTPUT_STRING_LEN - 4)
                )
                if line and join_previous:
                    line += ' ' + value
                else:
                    if line:
                        out.append(line)
                    line = indent + value
                if any(child.node_type == TYPE_COMMENT for child in node.children):
                    out.append(line)
                    line = ''
            if line:
                out.append(line)
        return out


# Named arguments are derived from configuration signatures. Only opaque
# built-ins/plugins and layout properties absent from signatures belong here.
ARGUMENT_LAYOUTS = {name: ArgumentLayout(keywords=keywords) for name, keywords in macro_signatures.KEYWORDS.items()}
ARGUMENT_LAYOUTS.update(
    {
        'CHECK_DEPENDENT_DIRS': ArgumentLayout(
            keywords={'DENY': 0, 'ALLOW_ONLY': 0, 'ALL': 0, 'PEERDIRS': 0}, prefixes=('GLOB', 'EXCEPT')
        ),
        # These stateful built-ins have opaque signatures. The editing model
        # normally prints their modifiers; lexical fallback needs the same pairs.
        'PY_SRCS': ArgumentLayout(
            keywords={
                'NAMESPACE': 1,
                'MAIN': 1,
                'TOP_LEVEL': 0,
                'DEPENDS': 1,
                'OBJECT_DEPENDS': 1,
                'SELECTIVE_INPUTS': 0,
                'CYTHON_C': 0,
                'CYTHON_C_H': 0,
                'CYTHON_C_API_H': 0,
                'CYTHON_CPP': 0,
                'CYTHON_CPP_H': 0,
                'CYTHON_CPP_API_H': 0,
                'CYTHON_DIRECTIVE': 1,
                'CYTHONIZE_PY': 0,
                'SWIG_C': 0,
                'SWIG_CPP': 0,
                '_MR': 0,
            },
            prefixes=('GLOBAL',),
            literal_keyword_values=True,
        ),
        'RESOURCE_FILES': ArgumentLayout(keywords={'PREFIX': 1}, literal_keyword_values=True),
        'SRCS': ArgumentLayout(keywords={'DEPENDS': 1, 'OBJECT_DEPENDS': 1}, prefixes=('GLOBAL',)),
        'PEERDIR': ArgumentLayout(prefixes=('ADDINCL',)),
        'CFLAGS': ArgumentLayout(prefixes=('GLOBAL',)),
        'CXXFLAGS': ArgumentLayout(prefixes=('GLOBAL',)),
        # IDEA also inspects the raw argv, where a repeated list header can
        # separate EXTERNAL from what would otherwise become a dependency.
        'JAVA_SRCS': ArgumentLayout(
            coalesce_named_lists=False,
            keywords={
                'SRCDIR': 1,
                'PACKAGE_PREFIX': 1,
                'RESOURCES': 0,
                'SKIP_CHECK_SRCDIR': 0,
                'FILES': None,
                'EXCLUDE': None,
            },
        ),
        'RESOURCE': ArgumentLayout(positional_arity=2, leading_flags=('DONT_PARSE', 'DONT_COMPRESS')),
        # Flatc flags are argv without a leading program. Reuse CLI pairing at
        # the normal list indentation; FLAGS... only declares list cardinality.
        'FLATC_FLAGS': ArgumentLayout(positional_arity=None, option_pairs=True),
        # EXECTEST's RUN is a Python plugin, so conf signatures cannot describe
        # its markers. Each consumes one value (including repeated ENV), as in
        # run_exectest.exectest.strip_markers; reuse command styling for its argv.
        # Marker values are literal even when they match another marker's name.
        'RUN': ArgumentLayout(
            keywords={
                'NAME': 1,
                'ENV': 1,
                'STDIN': 1,
                'STDOUT': 1,
                'STDERR': 1,
                'CWD': 1,
                'CANONIZE': 1,
                'CANONIZE_LOCALLY': 1,
                'CANONIZE_DIR': 1,
                'CANONIZE_DIR_LOCALLY': 1,
                'DIFF_TOOL': 1,
                'DIFF_TOOL_TIMEOUT': 1,
            },
            positional_arity=None,
            command=True,
            literal_keyword_values=True,
        ),
    }
)
for _name in ('RUN_PROGRAM', 'RUN_PYTHON3', 'RUN_PY3_PROGRAM', 'RUN_LUA'):
    if _name in macro_signatures.KEYWORDS:
        ARGUMENT_LAYOUTS[_name] = ArgumentLayout(
            keywords=macro_signatures.KEYWORDS[_name], positional_arity=None, command=True
        )
# RUN_JAVA_PROGRAM delegates its opaque Args... to this signature; LUA retains
# the script parameter layout without assuming that it starts with a command.
for _name, _signature in (('RUN_JAVA_PROGRAM', '_DO_2_RUN_JAR_PROGRAM'), ('LUA', 'RUN_LUA')):
    if _signature in macro_signatures.KEYWORDS:
        ARGUMENT_LAYOUTS[_name] = ArgumentLayout(keywords=macro_signatures.KEYWORDS[_signature], positional_arity=None)


class MacroException(mk_common.MkLibException):
    pass


class WrongProjectsCount(MacroException):
    pass


@functools.total_ordering
class Node(object):
    def __init__(self, name, node_type):
        self.name = name
        self.node_type = node_type
        self.children = []

    def __lt__(self, v):
        if not isinstance(v, Node):
            return NotImplemented
        if type(self).key == type(v).key:
            return self.key() < v.key()
        return self.name < v.name

    def __iter__(self):
        for node in self.children:
            yield node
            for x in iter(node):
                yield x

    def key(self):
        return self.name

    def insert_before(self, new_child, old_child):
        if old_child in self.children:
            i = self.children.index(old_child)
            self.children.insert(i, new_child)
        else:
            raise MacroException('error: no old_child in Node children')

    def insert_after(self, new_child, old_child):
        if old_child in self.children:
            i = self.children.index(old_child)
            self.children.insert(i + 1, new_child)
        else:
            raise MacroException('error: no old_child in Node children')

    def replace_child(self, new_child, old_child):
        self.insert_before(new_child, old_child)
        self.remove_child(old_child)

    def remove_child(self, old_child):
        if old_child in self.children:
            self.children.remove(old_child)
        else:
            raise MacroException('error: no old_child in Node children')

    def append_child(self, new_child):
        self.children.append(new_child)

    def is_empty(self):
        return not bool(self.children)

    def find_nodes(self, name):
        # type: (str) -> list[Node]
        nodes = []
        for child in self.children:
            if child.name == name:
                nodes.append(child)

        return nodes

    def find_siblings(self, name=None, names=None):
        # type: (str, list[str]) -> list["Macro"]
        names = names or []
        if names and name:
            raise AssertionError("You can't request name and names simultaneously")
        if not names and not name:
            raise AssertionError("At least one argument is required")

        if names:

            def match(x):
                return x in names

        else:

            def match(x):
                return x == name

        queue = deque([self])
        nodes = []
        while True:
            if len(queue) == 0:
                break

            node = queue.popleft()
            if node.node_type == TYPE_MACRO and match(node.name):
                nodes.append(node)

            for el in node.children:
                queue.append(el)

        return nodes

    def _layout_values(self):
        return [self]

    def _write(self):
        out = []
        previous = None
        for child in self.children:
            child_out = child._write()
            # Empty PEERDIR nodes disappear during serialization. Their
            # separators must disappear in the same pass as the nodes.
            if child_out:
                if out and previous.node_type != TYPE_COMM_INSIDE:
                    out.append('')
                out += child_out
                previous = child

        return out

    def write(self, file_name):
        with open(file_name, 'w') as f:
            f.write(self.dump())

    def dump(self):
        return '\n'.join(self._write()) + '\n'

    def __repr__(self):
        return "<{} {} {} with {} children>".format(type(self).__name__, self.name, self.node_type, len(self.children))


class Macro(Node):
    def __init__(self, name):
        super(Macro, self).__init__(name, TYPE_MACRO)

    def add_value(self, value_name):
        value_node = Value(value_name)
        self.append_child(value_node)

    def remove_value(self, value_name):
        value_nodes = self.find_values(value_name)
        for node in value_nodes:
            self.remove_child(node)

    def get_values(self):
        # type: () -> list[Value]
        if not self.is_empty():
            nodes = []
            for value_node in self.children:
                if value_node.node_type == TYPE_VALUE:
                    nodes.append(value_node)
            return nodes

        return []

    def find_values(self, name):
        # type: (str) -> list[Value]
        nodes = []
        for value_node in self.children:
            if value_node.node_type == TYPE_VALUE and value_node.name == name:
                nodes.append(value_node)

        return nodes

    def has_values(self):
        for child in self.children:
            if child.node_type == TYPE_VALUE:
                return True

        return False

    def sort_values(self):
        value_nodes = []
        com_nodes = []
        for node in self.children:
            if node.node_type == TYPE_VALUE:
                value_nodes.append(node)
            else:
                com_nodes.append(node)

        self.children = sorted(value_nodes) + com_nodes

    MODIFIERS = {
        'PY_SRCS': ['NAMESPACE', 'MAIN'],
        'RESOURCE_FILES': [
            'PREFIX',
        ],
    }

    def set_modifier(self, node_modifier):
        if self.NAME not in self.MODIFIERS:
            raise MacroException('Macro {} can not have any modifiers'.format(self.NAME))

        if node_modifier.NAME not in self.MODIFIERS[self.NAME]:
            raise MacroException(
                'Modifier {} not allowed for macro {} (expected names are {})'.format(
                    node_modifier.NAME, self.NAME, self.MODIFIERS[self.NAME]
                )
            )

        attr_name = node_modifier.NAME.lower()
        old_modifier = getattr(self, attr_name, None)

        if old_modifier:
            self.children.remove(old_modifier)

        setattr(self, attr_name, node_modifier)
        self.children.append(node_modifier)

    @staticmethod
    def create_node(name):
        if name in mk_common.PROJECT_MACROS:
            return Project.create_custom(name)
        elif name == 'PEERDIR':
            return Peerdir()
        elif name == 'SRCS':
            return Srcs()
        elif name == 'PY_SRCS':
            return PySrcs()
        elif name == 'JAVA_SRCS':
            return JavaSrcs()
        elif name == 'DOCS_DIR':
            return DocsDir()
        elif name in ['SET', 'SET_APPEND', 'DEFAULT']:
            return Set(name)
        elif name in ['CFLAGS', 'CXXFLAGS', 'CUDA_NVCC_FLAGS']:
            return Flags(name)
        elif name == 'ADDINCL':
            return Addincl()
        elif name in ['RUN_PYTHON3', 'RUN_PY3_PROGRAM', 'RUN_LUA', 'LUA', 'RUN_PROGRAM', 'RUN_JAVA_PROGRAM']:
            return Script(name)
        elif name in ['ARCHIVE', 'ARCHIVE_ASM', 'BUILD_MNS']:
            return Archive(name)
        elif name == 'RESOURCE':
            return Resource()
        elif name == 'OWNER':
            return Owner()
        elif name == 'FROM_SANDBOX':
            return FromSandbox()
        elif name == 'LICENSE':
            return LicenseMacro()
        elif name == 'RESOURCE_FILES':
            return ResourceFiles()
        elif name in ONE_LINE_MACROS:
            return StringMacro(name)
        else:
            return Macro(name)

    def parse_tokens_for_style(self, tokens):
        # Typed editing adapters may normalize fields; styling preserves order.
        self.parse_tokens(tokens)

    def parse_tokens(self, tokens):
        from .com_handler import CommentsHandler

        com_h = CommentsHandler(self, 1)
        START = 1
        VALUE = 2
        END = 3

        state = START
        for token in tokens:
            while True:
                if state == START:
                    if token.value == mk_common.V_END:
                        break

                    if token.comment and not token.value:
                        com_h.set_comment(token.comment)
                        com_h.add_new_line(inside=True)
                        break
                    elif token.comment:
                        com_h.set_comment(token.comment)

                    if token.value:
                        state = VALUE
                        val_obj = Value('')
                        com_h.set_element(val_obj)
                elif state == VALUE:
                    val_obj.name = token.value
                    state = END
                elif state == END:
                    self.children.append(val_obj)
                    state = START
                    com_h.add_new_line()
                    break

    def _write_macro(self):
        out = []
        value_output = []
        comments = get_comments_blocks(self.children)
        for comment in comments:
            out.append('{com}'.format(com=comment))

        value_output += self._write_children([TYPE_MACRO_MODIFIER])
        value_output += self._write_children([TYPE_VALUE, TYPE_COMM_ELEMENT])

        layout = ARGUMENT_LAYOUTS.get(self.name)
        string = '{name}('.format(name=self.name)
        candidate = string + ' '.join(value_output) + ')'
        values = [
            node
            for node in self.children
            if node.node_type not in (TYPE_MACRO, TYPE_COMM_TRAILING)
            and (node.node_type != TYPE_MACRO_MODIFIER or node._write())
        ]
        fixed_arity = macro_signatures.FIXED_POSITIONAL_ARITIES.get(self.name)
        # A fixed scalar tuple (e.g. a version) is one compact call, not a list.
        # Measure before parent blocks indent it, and keep comments and typed
        # editing values on their existing specialized serialization paths.
        fixed_scalars = (
            fixed_arity is not None
            and len(values) == fixed_arity
            and all(type(node) is Value and not node.children for node in values)
        )
        positional_list = (self.name in macro_signatures.VARIADIC_MACROS or isinstance(self, _GenericSrcs)) and all(
            isinstance(node, Value) and node._is_single_argument() for node in values
        )
        # A short singleton needs no list scaffolding. Inspect lexical values,
        # not rendered lines: GLOBAL source.cpp is one editable node but two
        # arguments, while a quoted path with spaces is one argument.
        compact_list = (
            (positional_list or self.name in COLUMNAR_LIST_MACROS)
            and self.name not in ALWAYS_COLUMNAR_LIST_MACROS
            and len(values) == 1
            and isinstance(values[0], Value)
            and values[0]._is_single_argument()
            and not values[0].children
            and len(candidate) <= MAX_COMPACT_CALL_LEN
            and '\n' not in candidate
            and '\r' not in candidate
            and (
                layout is None
                or (
                    layout.positional_arity == 1
                    and not layout.option_pairs
                    and values[0].name not in layout.keywords
                    and values[0].name not in layout.prefixes
                    and values[0].name not in layout.leading_flags
                )
            )
        )
        inline = (
            len(candidate) <= MAX_COMPACT_CALL_LEN and '\n' not in candidate and '\r' not in candidate
            if fixed_scalars
            else len(value_output) == 1 and value_output[0].find('#') == -1
        )
        if not value_output:
            string += ')'
            out.append(string)
        elif compact_list or (
            inline
            and not positional_list
            and self.name not in COLUMNAR_LIST_MACROS
            and (self.name not in macro_signatures.MODULE_ALIASES or len(candidate) <= MAX_COMPACT_CALL_LEN)
            and (layout is None or not layout.option_pairs)
        ):
            out.append(candidate)
        else:
            out.append(string)
            for line in value_output:
                out.append('    ' + line)

            out.append(')')

        return out

    def _write_children(self, types):
        if (
            type(self) is Macro
            and self.name in macro_signatures.MODULE_ALIASES
            and types == [TYPE_VALUE, TYPE_COMM_ELEMENT]
        ):
            # Lexical fallback still has a project header. Keep the first value
            # literal (a project may be named PREFIX), then lay out its parameters.
            # Project parsers inspect raw argv, so repeated EXPORTS must survive.
            values = [node for node in self.children if node.node_type in types]
            first_value = next((i for i, node in enumerate(values) if node.node_type == TYPE_VALUE), len(values))
            split = next(
                (
                    i
                    for i in range(first_value + 1, len(values))
                    if values[i].node_type == TYPE_VALUE
                    and (mk_common.literal_argument(values[i].name) or values[i].name) in ('PREFIX', 'EXPORTS')
                ),
                len(values),
            )
            return ArgumentLayout(positional_arity=None).write(values[:split]) + ArgumentLayout(
                keywords={'EXPORTS': None, 'PREFIX': 1}, literal_keyword_values=True, coalesce_named_lists=False
            ).write(values[split:])
        layout = ARGUMENT_LAYOUTS.get(self.name)
        if layout is not None and types == [TYPE_VALUE, TYPE_COMM_ELEMENT]:
            return layout.write(
                value for node in self.children if node.node_type in types for value in node._layout_values()
            )
        out = []
        for node in self.children:
            if node.node_type in types:
                out += node._write()
        return out

    def _write_trailing_comment(self, out):
        # A comment after ')' belongs to that macro's header, including IF
        # and ELSE headers whose output also contains nested macros.
        for node in self.children:
            if node.node_type == TYPE_COMM_TRAILING:
                out[-1] += ' ' + node.name.rstrip('\n')
        return out

    def _write_if_block(self):
        out = []
        value_nodes = []
        macro_nodes = []
        comments = get_comments_blocks(self.children)

        for node in self.children:
            if node.node_type in (TYPE_VALUE, TYPE_COMM_ELEMENT):
                value_nodes.append(node)
            elif node.node_type in [TYPE_MACRO, TYPE_COMM_INSIDE]:
                macro_nodes.append(node)

        for comment in comments:
            out.append('{com}'.format(com=comment))

        if self.name == 'ELSE':
            string = '{name}('.format(name=self.name)
        else:
            string = '{name} ('.format(name=self.name)

        if any(node.node_type == TYPE_COMM_ELEMENT or node.children for node in value_nodes):
            out.append(string)
            out.extend('    ' + line for line in ArgumentLayout(positional_arity=None).write(value_nodes))
            out.append(')')
        else:
            out.append(string + ' '.join(node.name for node in value_nodes) + ')')

        self._write_trailing_comment(out)

        # Separate macros as in module bodies, keeping branch boundaries and
        # standalone comments next to the statements they introduce.
        previous = None
        for node in macro_nodes:
            if node.name not in ['ELSE', 'ELSEIF', 'ENDIF']:
                node_out = node._write()
                if not node_out:
                    continue
                if previous is not None and previous.node_type != TYPE_COMM_INSIDE:
                    out.append('')
                previous = node
                for string in node_out:
                    if string:
                        out.append('    ' + string)
                    else:
                        out.append(string)
            else:
                out += node._write()

        return out

    def _write(self):
        out = []
        if self.name in ['IF', 'ELSEIF', 'ELSE']:
            out += self._write_if_block()
        else:
            out += self._write_trailing_comment(self._write_macro())
            previous = None
            for node in self.children:
                if node.node_type in [TYPE_MACRO, TYPE_COMM_INSIDE]:
                    node_out = node._write()
                    if node_out:
                        if previous is None or previous.node_type != TYPE_COMM_INSIDE:
                            out.append('')
                        out += node_out
                        previous = node

        return out


class Value(Node):
    def __init__(self, name):
        super(Value, self).__init__(name, TYPE_VALUE)

    @staticmethod
    def create_node(value, parent):
        if isinstance(parent, Peerdir):
            return PeerdirValue(value)
        elif isinstance(parent, (Srcs, PySrcs, JavaSrcs, DocsDir)):
            return SrcValue(value)
        else:
            return Value(value)

    def __eq__(self, v):
        if not isinstance(v, Value):
            return NotImplemented
        return self.name == v.name

    def __hash__(self):
        return hash(self.name)

    def _is_single_argument(self):
        # Composite editing values opt in only for their unmodified form.
        return type(self) is Value

    def _write_atom(self):
        # type: () -> tp.List[str]
        comments = [line for child in self.children if child.node_type == TYPE_COMMENT for line in child._write()]
        return ['{} {}'.format(self.name, comments[0])] + comments[1:] if comments else [self.name]

    def _write(self):
        # A value can be a quoted literal or a typed composite. Splitting its
        # text on whitespace changes literals and can move comments before
        # their values. Layout writers may wrap between values, never inside.
        return self._write_atom()


class Comment(Node):
    def __init__(self, name):
        super(Comment, self).__init__(name, TYPE_COMMENT)

    def _write(self):
        out = self.name.split('\n')
        if out[-1] == '':
            out = out[:-1]
        return out


class TrailingComment(Comment):
    def __init__(self, name):
        super(TrailingComment, self).__init__(name)
        self.node_type = TYPE_COMM_TRAILING


class CommElement(Node):
    def __init__(self, name):
        super(CommElement, self).__init__(name, TYPE_COMM_ELEMENT)

    def _write(self):
        out = self.name.split('\n')[:-1]
        return out


class CommInside(Node):
    def __init__(self, name):
        super(CommInside, self).__init__(name, TYPE_COMM_INSIDE)

    def _write(self):
        out = self.name.split('\n')[:-1]
        return out


class MakeList(Node):
    def __init__(self, name='root'):
        super(MakeList, self).__init__(name, TYPE_UNKNOWN)

    def iter_projects(self):
        def iter_projects_recursively(obj):
            for child in obj.children:
                if isinstance(child, Project):
                    yield child
                elif isinstance(child, Macro) and child.name in ['IF', 'ELSE', 'ELSEIF']:
                    for project in iter_projects_recursively(child):
                        yield project

        return iter_projects_recursively(self)

    def _find_project(self):
        num_proj = 0
        proj = None
        for project in self.iter_projects():
            num_proj += 1
            proj = project
        return proj, num_proj

    @property
    def project(self):
        proj, num_proj = self._find_project()

        if num_proj == 0:
            raise WrongProjectsCount('error: none projects in makelist')
        elif num_proj > 1:
            raise WrongProjectsCount('error: too many ({}) projects in makelist'.format(num_proj))

        return proj

    def get_values_from_macro(self, macro_name):
        nodes = self.find_siblings(macro_name)
        values = []
        for node in nodes:
            values.extend([value.name for value in node.get_values()])

        return values

    def has_project(self):
        return self._find_project()[1] > 0

    def find_parent(self, node):
        queue = deque([(self, self)])
        while True:
            if len(queue) == 0:
                raise MacroException('error: No parent')

            parent, child = queue.popleft()
            if child == node:
                return parent

            for el in child.children:
                queue.append((child, el))


class Project(Macro):
    def __init__(self, name):
        super(Project, self).__init__(name)
        if name not in mk_common.PROJECT_MACROS:
            raise MacroException('error: name - {name} is not supported'.format(name=name))

    @property
    def peerdir(self):
        peerdir_nodes = self.peerdirs(nested=False)
        if len(peerdir_nodes) > 1:
            raise MacroException('error: too many PEERDIR macros')

        if peerdir_nodes:
            return peerdir_nodes[0]

        before_node = self.find_nodes('SRCS')
        if not before_node:
            before_node = self.find_nodes('END')

        if len(before_node) != 1:
            raise MacroException('error: failed insert new PEERDIR macro')

        peerdir = Peerdir()
        self.insert_before(peerdir, before_node[0])

        return peerdir

    def peerdirs(self, nested=True):
        if nested:
            return self.find_siblings('PEERDIR')
        return self.find_nodes('PEERDIR')

    def _find_generic_srcs(self, src_class):
        srcs_nodes = self.find_siblings(src_class.NAME)
        if len(srcs_nodes) > 1:
            raise MacroException('error: too many {} macros'.format(src_class.NAME))

        if srcs_nodes:
            return srcs_nodes[0]

        before_node = self.find_nodes('END')
        if len(before_node) != 1:
            raise MacroException('error: failed insert new {} macro'.format(src_class.NAME))

        srcs = src_class()
        self.insert_before(srcs, before_node[0])

        return srcs

    def get_resource_files(self):
        return self._resource_files()

    def resource_files(self, prefix=''):
        return self._resource_files(prefix)[prefix]

    def _resource_files(self, prefix=None):
        resource_nodes = self.find_siblings(ResourceFiles.NAME)
        result = {}
        for node in resource_nodes:
            node_prefix = '' if node.prefix is None else node.prefix.value
            if prefix is not None and not prefix == node_prefix:
                continue

            if node_prefix not in result:
                result[node_prefix] = node
            else:
                raise MacroException('error: too many {} macros with prefix {}'.format(ResourceFiles.NAME, node_prefix))

        if result:
            return result

        before_node = self.find_nodes('END')
        if len(before_node) != 1:
            raise MacroException('error: failed insert new {} macro: {}'.format(ResourceFiles.NAME, before_node))

        resource_files = ResourceFiles()
        if prefix is not None:
            resource_files.set_prefix(prefix)
        self.insert_before(resource_files, before_node[0])
        result[prefix or ''] = resource_files

        return result

    def get_py_srcs(self):
        return self._py_srcs()

    def _py_srcs(self, namespace=None):
        srcs_nodes = self.find_siblings(PySrcs.NAME)
        result = {}
        for node in srcs_nodes:
            node_namespace = '' if node.namespace is None else node.namespace.value
            if namespace is not None and not namespace == node_namespace:
                continue

            if node_namespace not in result:
                result[node_namespace] = node
            else:
                raise MacroException('error: too many {} macros with prefix {}'.format(PySrcs.NAME, node_namespace))

        if result:
            return result

        before_node = self.find_nodes('END')
        if len(before_node) != 1:
            raise MacroException('error: failed insert new {} macro'.format(PySrcs.NAME))

        srcs = PySrcs()
        if namespace is not None:
            srcs.set_namespace(namespace)
        self.insert_before(srcs, before_node[0])
        result[namespace or ''] = srcs

        return result

    @property
    def srcs(self):
        return self._find_generic_srcs(Srcs)

    def py_srcs(self, namespace=''):
        return self._py_srcs(namespace)[namespace]

    @property
    def java_srcs(self):
        return self._find_generic_srcs(JavaSrcs)

    @property
    def docs_dir(self):
        return self._find_generic_srcs(DocsDir)

    @staticmethod
    def create_program():
        return Project('PROGRAM')

    @staticmethod
    def create_library():
        return Project('LIBRARY')

    @staticmethod
    def create_custom(name):
        return Project(name)

    def parse_tokens(self, tokens):
        START = 1
        VALUE = 2
        MAJ_VER = 3
        MIN_VER = 4
        MOD = 5
        EXPORTS = 6
        PREFIX = 7
        END = 8

        state = START
        change_state = ['EXPORTS', 'PREFIX', mk_common.V_END]

        for token in tokens:
            while True:
                if state == START:
                    if not token.value or token.value is mk_common.V_END:
                        break
                    if token.value:
                        val_obj = ProjectValue('')
                        state = VALUE
                elif state == VALUE:
                    val_obj.project_name = token.value
                    state = MOD
                    break
                elif state == MOD:
                    if token.value == 'EXPORTS':
                        state = EXPORTS
                        break
                    elif token.value == 'PREFIX':
                        state = PREFIX
                        break
                    elif token.value == mk_common.V_END:
                        state = END
                    else:
                        state = MAJ_VER
                elif state == MAJ_VER:
                    val_obj.major_version = token.value
                    state = MIN_VER
                    break
                elif state == MIN_VER:
                    if token.value in change_state:
                        state = MOD
                    else:
                        val_obj.minor_version = token.value
                        state = MOD
                        break
                elif state == PREFIX:
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    val_obj.prefix = token.value
                    state = MOD
                    break
                elif state == EXPORTS:
                    if token.value in change_state:
                        state = MOD
                    else:
                        val_obj.exports.append(token.value)
                        break
                elif state == END:
                    val_obj._update()
                    self.children.append(val_obj)
                    break


class ProjectValue(Value):
    def __init__(self, value):
        super(ProjectValue, self).__init__(value)
        self._project_name = ''
        self._major_version = ''
        self._minor_version = ''
        self._exports = []
        self._prefix = ''

    def key(self):
        return self._project_name, self._major_version, self._minor_version, self._exports, self._prefix

    @property
    def project_name(self):
        return self._project_name

    @project_name.setter
    def project_name(self, name):
        self._project_name = name
        self._update()

    @property
    def major_version(self):
        return self._major_version

    @major_version.setter
    def major_version(self, version):
        self._major_version = version
        self._update()

    @property
    def minor_version(self):
        return self._minor_version

    @minor_version.setter
    def minor_version(self, version):
        self._minor_version = version
        self._update()

    @property
    def exports(self):
        return self._exports

    @exports.setter
    def exports(self, sym_file):
        self._exports = sym_file
        self._update()

    @property
    def prefix(self):
        return self._prefix

    @prefix.setter
    def prefix(self, pref):
        self._prefix = pref
        self._update()

    def _argument_groups(self):
        # type: () -> tp.Tuple[tp.List[str], tp.List[str]]
        positional = [value for value in (self._project_name, self._major_version, self._minor_version) if value]
        parameters = []
        if self._exports:
            parameters.append('EXPORTS')
            parameters.extend(self._exports)
        if self._prefix:
            parameters.extend(('PREFIX', self._prefix))
        return positional, parameters

    def _update(self):
        positional, parameters = self._argument_groups()
        self.name = ' '.join(positional + parameters)

    def _write(self):
        # Project-editing tools keep one composite value, but it contains several
        # argv tokens. Reuse argument layouts on the fields instead of splitting
        # their joined text, which would corrupt quoted names or export paths.
        # Preserve repeated EXPORTS: the module parser consumes one value per marker.
        self._update()
        positional, parameters = self._argument_groups()
        positional_values = [Value(value) for value in positional]
        parameter_values = [Value(value) for value in parameters]
        values = positional_values + parameter_values
        if values:
            values[-1].children = self.children
        return ArgumentLayout(positional_arity=None).write(positional_values) + ArgumentLayout(
            keywords={'EXPORTS': None, 'PREFIX': 1}, literal_keyword_values=True, coalesce_named_lists=False
        ).write(parameter_values)


class Owner(Macro):
    def __init__(self):
        super(Owner, self).__init__('OWNER')

    def parse_tokens(self, tokens):
        super(Owner, self).parse_tokens(tokens)
        self.sort_values()

    def sort_values(self):
        logins = set()
        groups = set()
        for node in self.children:
            if node.name.startswith('g:'):
                groups.add(node)
            else:
                logins.add(node)

        self.children = sorted(logins) + sorted(groups)


class Peerdir(Macro):
    def __init__(self):
        super(Peerdir, self).__init__('PEERDIR')

    def __getitem__(self, project):
        nodes = self.find_peerdirs(project)
        if len(nodes) != 1:
            raise KeyError()

        return nodes[0]

    def add(self, project):
        if not self.find_peerdirs(project):
            new_peerdir = PeerdirValue(project)
            self.append_child(new_peerdir)
            self.sort_values()
            return new_peerdir
        else:
            return None

    def add_peerdir(self, node):
        if not self.find_peerdirs(node.name):
            self.append_child(node)
            self.sort_values()
            return node
        else:
            return None

    def remove(self, project):
        peerdirs = self.find_peerdirs(project)
        for peer in peerdirs:
            self.remove_child(peer)

    def remove_peerdir(self, node):
        nodes = self.find_peerdirs(node.name)
        for peer_node in nodes:
            self.remove_child(peer_node)

    def find_peerdirs(self, name):
        nodes = []
        for node in self.children:
            if isinstance(node, PeerdirValue) and node.path == name:
                nodes.append(node)

        return nodes

    def parse_tokens(self, tokens):
        from .com_handler import CommentsHandler

        com_h = CommentsHandler(self, 1)

        START = 1
        MOD = 2
        ADDINCL = 3
        VALUE = 4
        END = 5

        state = START
        comments = []
        for token in tokens:
            while True:
                if state == START:
                    if token.value == mk_common.V_END:
                        break

                    if token.comment and not token.value:
                        com_h.set_comment(token.comment)
                        com_h.add_new_line(inside=True)
                        break
                    elif token.comment:
                        comments.append(token.comment)

                    if token.value:
                        val_obj = PeerdirValue('')
                        state = MOD
                elif state == MOD:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    if token.value == 'ADDINCL':
                        state = ADDINCL
                    else:
                        state = VALUE
                elif state == ADDINCL:
                    val_obj.modifier = 'ADDINCL'
                    state = MOD
                    break
                elif state == VALUE:
                    val_obj.path = token.value
                    state = END
                elif state == END:
                    self.children.append(val_obj)
                    if comments:
                        com_h.set_element(val_obj)
                        com_h.set_comment(''.join(comments))
                        com_h.add_new_line()
                        comments = []
                    state = START
                    break

    def _write(self):
        if self.is_empty():
            return []
        else:
            return super(Peerdir, self)._write()


class PeerdirValue(Value):
    def __init__(self, name):
        super(PeerdirValue, self).__init__(name)
        self._path = name
        self._modifier = ''

    def _is_single_argument(self):
        return not self.modifier

    def _update(self):
        if self._modifier:
            self.name = '{mod} {name}'.format(mod=self._modifier, name=self._path)
        else:
            self.name = self._path

    @property
    def path(self):
        return self._path

    @path.setter
    def path(self, name):
        self._path = name
        self._update()

    @property
    def modifier(self):
        return self._modifier

    @modifier.setter
    def modifier(self, mod):
        self._modifier = mod
        self._update()

    def key(self):
        return self.path, self.modifier


class _GenericSrcs(Macro):
    def __init__(self, name):
        super(_GenericSrcs, self).__init__(name)

    def __getitem__(self, project):
        nodes = self.find_values(project)
        if len(nodes) != 1:
            raise KeyError()

        return nodes[0]

    def add(self, source_path):
        if not self.find_values(source_path):
            src = SrcValue(source_path)
            self.append_child(src)
            self.sort_values()
            return src
        else:
            return None

    def add_src(self, node):
        if not self.find_values(node.name):
            self.append_child(node)
            self.sort_values()
            return node
        else:
            return None

    def remove(self, source_path):
        nodes = self.find_values(source_path)
        for node in nodes:
            self.remove_child(node)

    def remove_src(self, node):
        nodes = self.find_values(node.name)
        for src_node in nodes:
            self.remove_child(src_node)

    def find_srcs(self, path=None):
        nodes = []
        for node in self.children:
            if isinstance(node, SrcValue) and (path is None or node.filepath == path):
                nodes.append(node)

        return nodes

    def parse_tokens(self, tokens):
        from .com_handler import CommentsHandler

        com_h = CommentsHandler(self, 1)
        START = 1
        MOD = 2
        GLOBAL = 3
        OBJECT_DEPENDS = 4
        DEPENDS = 5
        VALUE = 6
        END = 7
        MODIFIER = 8
        MODIFIER_VALUE = 9

        modifier_map = {
            "MAIN": PyMainValue,
            "NAMESPACE": PyNamespaceValue,
        }

        state = START
        comments = []
        for token in tokens:
            while True:
                if state == START:
                    if token.value == mk_common.V_END:
                        break

                    if token.comment and not token.value:
                        com_h.set_comment(token.comment)
                        com_h.add_new_line(inside=True)
                        break
                    elif token.comment:
                        comments.append(token.comment)

                    if token.value:
                        state = MODIFIER
                elif state == MODIFIER:
                    if token.value in modifier_map:
                        state = MODIFIER_VALUE
                        val_obj = modifier_map[token.value]()
                        break
                    else:
                        val_obj = SrcValue('')
                        state = GLOBAL
                elif state == MODIFIER_VALUE:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    val_obj.value = token.value
                    state = END
                    break
                elif state == GLOBAL:
                    if token.value == 'GLOBAL':
                        val_obj.global_modifier = token.value
                        state = VALUE
                        break
                    else:
                        state = VALUE
                elif state == VALUE:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    val_obj.filepath = token.value
                    state = MOD
                    break
                elif state == MOD:
                    if token.value == 'DEPENDS':
                        if token.comment and token.comment not in comments:
                            comments.append(token.comment)
                        state = DEPENDS
                        break
                    elif token.value == 'OBJECT_DEPENDS':
                        if token.comment and token.comment not in comments:
                            comments.append(token.comment)
                        state = OBJECT_DEPENDS
                        break
                    else:
                        state = END
                elif state == DEPENDS:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    val_obj.depends.append(token.value)
                    state = MOD
                    break
                elif state == OBJECT_DEPENDS:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    val_obj.object_depends.append(token.value)
                    state = MOD
                    break
                elif END:
                    if val_obj.node_type == TYPE_MACRO_MODIFIER:
                        self.set_modifier(val_obj)
                    else:
                        val_obj._set_name()
                        self.children.append(val_obj)
                    state = START
                    if comments:
                        com_h.set_comment(''.join(comments))
                        com_h.set_element(val_obj)
                        com_h.add_new_line()
                        comments = []


class ResourceFiles(_GenericSrcs):
    NAME = 'RESOURCE_FILES'

    def __init__(self):
        super(ResourceFiles, self).__init__(self.NAME)
        self.prefix = None
        self.set_modifier(ResourcePrefixValue())

    def set_prefix(self, prefix):
        prefix_node = ResourcePrefixValue()
        prefix_node.value = prefix
        self.set_modifier(prefix_node)

    def parse_tokens(self, tokens):
        from .com_handler import CommentsHandler

        com_h = CommentsHandler(self, 1)
        START = 1
        PREFIX = 2
        PREFIX_VALUE = 3
        VALUE = 4
        END = 5

        state = START
        comments = []
        for token in tokens:
            while True:
                if state == START:
                    if token.value == mk_common.V_END:
                        break

                    if token.comment and not token.value:
                        com_h.set_comment(token.comment)
                        com_h.add_new_line(inside=True)
                        break
                    elif token.comment:
                        comments.append(token.comment)

                    if token.value:
                        state = PREFIX
                elif state == PREFIX:
                    if token.value == 'PREFIX':
                        state = PREFIX_VALUE
                        val_obj = ResourcePrefixValue()
                        break
                    else:
                        val_obj = SrcValue('')
                        state = VALUE
                elif state == PREFIX_VALUE:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    val_obj.value = token.value
                    state = END
                elif state == VALUE:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        state = END
                        continue
                    if not token.value:
                        break
                    val_obj.filepath = token.value
                    state = END
                elif state == END:
                    if val_obj.node_type == TYPE_MACRO_MODIFIER:
                        self.set_modifier(val_obj)
                    else:
                        val_obj._set_name()
                        self.children.append(val_obj)
                    state = START
                    if comments:
                        com_h.set_comment(''.join(comments))
                        com_h.set_element(val_obj)
                        com_h.add_new_line()
                        comments = []
                    break


class ResourcePrefixValue(Node):
    NAME = 'PREFIX'

    def __init__(self):
        super(ResourcePrefixValue, self).__init__(self.NAME, TYPE_MACRO_MODIFIER)
        self._prefix = ''

    @property
    def value(self):
        return self._prefix

    @value.setter
    def value(self, namespace):
        self._prefix = namespace

    def _write(self):
        return ['{} {}'.format(self.NAME, self._prefix)] if self._prefix else []

    def _set_name(self):
        self.name = self._prefix


class Srcs(_GenericSrcs):
    NAME = 'SRCS'

    def __init__(self):
        super(Srcs, self).__init__(self.NAME)

    def parse_tokens_for_style(self, tokens):
        # SRCS can dispatch to PY_SRCS; the C++ model cannot represent its
        # namespace/main fields, but formatting must keep those raw arguments.
        if any(token.value in Macro.MODIFIERS['PY_SRCS'] for token in tokens):
            Macro.parse_tokens(self, tokens)
        else:
            self.parse_tokens(tokens)


class PySrcs(_GenericSrcs):
    NAME = 'PY_SRCS'

    def __init__(self):
        super(PySrcs, self).__init__(self.NAME)
        self.namespace = None
        self.main = None
        self.set_modifier(PyNamespaceValue())

    def set_namespace(self, ns_name):
        ns_node = PyNamespaceValue()
        ns_node.value = ns_name
        self.set_modifier(ns_node)


class PyNamespaceValue(Node):
    NAME = 'NAMESPACE'

    def __init__(self):
        super(PyNamespaceValue, self).__init__(self.NAME, TYPE_MACRO_MODIFIER)
        self._namespace = ''

    @property
    def value(self):
        return self._namespace

    @value.setter
    def value(self, namespace):
        self._namespace = namespace

    def _write(self):
        return ['{} {}'.format(self.NAME, self._namespace)] if self._namespace else []


class PyMainValue(Node):
    NAME = 'MAIN'

    def __init__(self):
        super(PyMainValue, self).__init__(self.NAME, TYPE_MACRO_MODIFIER)
        self._modifier_value = ''

    @property
    def value(self):
        return self._modifier_value

    @value.setter
    def value(self, namespace):
        self._modifier_value = namespace

    def _write(self):
        return ['{} {}'.format(self.NAME, self._modifier_value)] if self._modifier_value else []


class JavaSrcs(_GenericSrcs):
    NAME = 'JAVA_SRCS'

    def __init__(self):
        super(JavaSrcs, self).__init__(self.NAME)


class DocsDir(_GenericSrcs):
    NAME = 'DOCS_DIR'

    def __init__(self):
        super(DocsDir, self).__init__(self.NAME)


class SrcValue(Value):
    def __init__(self, value):
        super(SrcValue, self).__init__(value)
        self._filepath = value
        self._global_modifier = ''
        self._object_depends = []
        self._depends = []

    def _is_single_argument(self):
        return not (self.global_modifier or self.object_depends or self.depends)

    def _set_name(self):
        if self._global_modifier:
            value = '{glob} {filepath}'.format(glob=self.global_modifier, filepath=self.filepath)
        else:
            value = self.filepath

        for path in self.object_depends:
            value += ' OBJECT_DEPENDS {path}'.format(path=path)
        for path in self.depends:
            value += ' DEPENDS {path}'.format(path=path)

        self.name = value

    @property
    def filepath(self):
        return self._filepath

    @filepath.setter
    def filepath(self, path):
        self._filepath = path
        self._set_name()

    @property
    def global_modifier(self):
        return self._global_modifier

    @global_modifier.setter
    def global_modifier(self, mod):
        self._global_modifier = mod
        self._set_name()

    @property
    def object_depends(self):
        return self._object_depends

    @object_depends.setter
    def object_depends(self, val):
        self._object_depends = val
        self._set_name()

    @property
    def depends(self):
        return self._depends

    @depends.setter
    def depends(self, val):
        self._depends = val
        self._set_name()

    def key(self):
        return self.filepath, self.global_modifier, self.object_depends, self.depends


class Set(Macro):
    def __init__(self, name):
        super(Set, self).__init__(name)

    @property
    def var_name(self):
        for node in self.children:
            if node.node_type == TYPE_VALUE:
                return node.name
        return None

    def sort_values(self):
        var = self.children.pop(0)
        super(Set, self).sort_values()
        self.children.insert(0, var)

    def _write_macro(self):
        out = []
        value_output = []
        comments = get_comments_blocks(self.children)
        for comment in comments:
            out.append('{com}'.format(com=comment))

        var_name = None
        var_comment = False
        for node in self.children:
            if node.node_type == TYPE_VALUE and var_name is None:
                var_name = node._write()
                # Even an empty SET needs its closing parenthesis below an
                # inline comment attached to the variable name.
                var_comment = any(child.node_type == TYPE_COMMENT for child in node.children)
            elif node.node_type in [TYPE_VALUE, TYPE_COMM_ELEMENT]:
                value_output.extend(node._write())

        string = '{name}({var_name}'.format(name=self.name, var_name='\n'.join(var_name or []))
        if not value_output and not var_comment:
            string += ')'
            out.append(string)
        elif not var_comment and len(value_output) == 1 and value_output[0].find('#') == -1:
            string += '{space}{val})'.format(space=' ' if var_name else '', val=value_output[0])
            out.append(string)
        else:
            out.append(string)
            for line in value_output:
                out.append('    ' + line)

            out.append(')')

        return out


class Flags(Macro):
    def __init__(self, name):
        super(Flags, self).__init__(name)

    def parse_tokens(self, tokens):
        from .com_handler import CommentsHandler

        com_h = CommentsHandler(self, 1)
        START = 1
        VALUE = 2
        GLOBAL = 3
        END = 4

        state = START
        comments = []
        for token in tokens:
            while True:
                if state == START:
                    if token.value == mk_common.V_END:
                        break

                    if token.comment and not token.value:
                        com_h.set_comment(token.comment)
                        com_h.add_new_line(inside=True)
                        break
                    elif token.comment:
                        comments.append(token.comment)

                    if token.value:
                        val_obj = FlagsValue('')
                        state = GLOBAL
                elif state == GLOBAL:
                    if token.value == 'GLOBAL':
                        val_obj.modifier = token.value
                        state = VALUE
                        break
                    else:
                        state = VALUE
                elif state == VALUE:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        break
                    if not token.value:
                        break

                    val_obj.value = token.value
                    state = END
                elif state == END:
                    self.children.append(val_obj)
                    state = START
                    if comments:
                        com_h.set_comment(''.join(comments))
                        com_h.set_element(val_obj)
                        com_h.add_new_line()
                        comments = []
                    break


class FlagsValue(Value):
    def __init__(self, value):
        super(FlagsValue, self).__init__(value)
        self._modifier = ''
        self._value = value

    def _is_single_argument(self):
        return not self.modifier

    @property
    def modifier(self):
        return self._modifier

    @modifier.setter
    def modifier(self, mod):
        self._modifier = mod
        self.name = ' '.join([self._modifier, self._value])

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        self._value = value
        if self.modifier:
            self.name = ' '.join([self._modifier, self._value])
        else:
            self.name = self._value


class Addincl(Macro):
    def __init__(self):
        super(Addincl, self).__init__('ADDINCL')

    def parse_tokens(self, tokens):
        from .com_handler import CommentsHandler

        com_h = CommentsHandler(self, 1)
        START = 1
        VALUE = 2
        GLOBAL = 3
        END = 4

        state = START
        comments = []
        for token in tokens:
            while True:
                if state == START:
                    if token.value == mk_common.V_END:
                        break

                    if token.comment and not token.value:
                        com_h.set_comment(token.comment)
                        com_h.add_new_line(inside=True)
                        break
                    elif token.comment:
                        comments.append(token.comment)

                    if token.value:
                        val_obj = AddinclValue('')
                        state = GLOBAL
                elif state == GLOBAL:
                    if token.value == 'GLOBAL':
                        val_obj.modifier = token.value
                        state = VALUE
                        break
                    else:
                        state = VALUE
                elif state == VALUE:
                    if token.comment and token.comment not in comments:
                        comments.append(token.comment)
                    if token.value is mk_common.V_END:
                        break
                    if not token.value:
                        break

                    val_obj.value = token.value
                    state = END
                elif state == END:
                    self.children.append(val_obj)
                    state = START
                    if comments:
                        com_h.set_comment(''.join(comments))
                        com_h.set_element(val_obj)
                        com_h.add_new_line()
                        comments = []
                    break


class AddinclValue(Value):
    def __init__(self, value):
        super(AddinclValue, self).__init__(value)
        self._modifier = ''
        self._value = value

    def _is_single_argument(self):
        return not self.modifier

    @property
    def modifier(self):
        return self._modifier

    @modifier.setter
    def modifier(self, mod):
        self._modifier = mod
        self.name = ' '.join([self._modifier, self._value])

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        self._value = value
        if self._modifier:
            self.name = ' '.join([self._modifier, self._value])
        else:
            self.name = self._value


class Script(Macro):
    def __init__(self, name):
        super(Script, self).__init__(name)


class Archive(Macro):
    def __init__(self, name):
        super(Archive, self).__init__(name)

    def _write_macro(self):
        out = []
        value_output = []
        comments = get_comments_blocks(self.children)
        for comment in comments:
            out.append('{com}'.format(com=comment))

        for node in self.children:
            if node.node_type in [TYPE_VALUE, TYPE_COMM_ELEMENT]:
                value_output.extend(node._write())

        string = '{name}('.format(name=self.name)
        if not value_output:
            string += ')'
            out.append(string)
            return out

        out.append(string)

        for line in value_output:
            if out[-1] == '    NAME':
                out[-1] += ' ' + line
            else:
                out.append('    ' + line)

        out.append(')')

        return out


class Resource(Macro):
    def __init__(self):
        super(Resource, self).__init__('RESOURCE')


class AddTestValue(Value):
    def __init__(
        self,
        type,
        paths,
        data=None,
        depends=None,
        timeout=None,
        fork_tests=False,
        fork_subtests=False,
        split_factor=None,
        test_size=None,
        tags=None,
    ):
        super(AddTestValue, self).__init__('')
        self.type = type
        self.rel_paths = paths or []
        self.data = data or []
        self.depends = depends or []
        self.timeout = timeout
        self.fork_tests = fork_tests
        self.fork_subtests = fork_subtests
        self.split_factor = split_factor
        self.test_size = test_size
        self.tags = tags or []
        self._make_value()

    def _write(self):
        self._make_value()
        return super(AddTestValue, self)._write()

    def _make_value(self):
        value = [self.type]
        if self.rel_paths:
            value += self.rel_paths
        if self.tags:
            value += ['TAG'] + self.tags
        if self.data:
            value += ['DATA'] + self.data
        if self.depends:
            value += ['DEPENDS'] + self.depends
        if self.timeout:
            value += ['TIMEOUT', self.timeout]
        if self.fork_tests:
            value += ['FORK_TESTS']
        if self.fork_subtests:
            value += ['FORK_SUBTESTS']
        if self.split_factor:
            value += ['SPLIT_FACTOR', self.split_factor]
        if self.test_size:
            value += ['SIZE', self.test_size]

        self.name = ' '.join(value)


class StringMacro(Macro):
    def __init__(self, name):
        super(StringMacro, self).__init__(name)

    def parse_tokens_for_style(self, tokens):
        if self.name in ARGUMENT_LAYOUTS or self.name in macro_signatures.FIXED_POSITIONAL_ARITIES:
            Macro.parse_tokens(self, tokens)
        else:
            self.parse_tokens(tokens)

    def parse_tokens(self, tokens):
        if any(token.comment for token in tokens):
            super(StringMacro, self).parse_tokens(tokens)
        elif tokens:
            self.children.append(
                StringMacroValue(' '.join([token.value for token in tokens if token.value != mk_common.V_END]))
            )


class StringMacroValue(Value):
    def __init__(self, value):
        super(StringMacroValue, self).__init__(value)


class FromSandbox(Macro):
    def __init__(self):
        super(FromSandbox, self).__init__('FROM_SANDBOX')

    def parse_tokens(self, tokens):
        value = FromSandboxValue('', [])
        state = 'mode'
        pending_comments = []
        for token in tokens:
            if token.value == mk_common.V_END:
                break
            if not token.value:
                if token.comment:
                    pending_comments.append(token.comment + '\n')
                continue
            state, anchor = self._consume_field(value, state, token.value)
            value.children.extend(ArgumentComment(comment, anchor) for comment in pending_comments)
            pending_comments = []
            if token.comment:
                value.children.append(ArgumentComment(token.comment + '\n', anchor, inline=True))
        value.children.extend(ArgumentComment(comment, None) for comment in pending_comments)
        fields = value._argument_fields()
        source_values = [token.value for token in tokens if token.value and token.value != mk_common.V_END]
        source_comments = [token.comment + '\n' for token in tokens if token.comment]
        field_values = [text for _, text in fields]
        # Editors rely on normalized FromSandboxValue fields. Builder separately
        # checks lexical representability when formatting rather than editing.
        representable = sorted(source_values) == sorted(field_values)
        # Keep incomplete groups and newer macro parameters intact even when
        # the typed editing adapter cannot represent their grammar yet.
        if (
            not representable
            or source_comments != [comment.name for comment in value.children]
            or (not fields and source_comments)
        ):
            super(FromSandbox, self).parse_tokens(tokens)
        elif fields:
            value._make_value()
            self.children.append(value)

    @staticmethod
    def _consume_field(node, state, value):
        if state == 'prefix':
            node.prefix = value
            return 'mode', 'prefix'
        if state == 'autoupdated':
            node.autoupdated = value
            return 'mode', 'autoupdated'
        if state == 'files':
            anchor = ('filenames', len(node.filenames))
            node.filenames.append(value)
            return state, anchor
        if state == 'rename' and value not in ('OUT', 'OUT_NOAUTO'):
            anchor = ('rename_files', len(node.rename_files))
            node.rename_files.append(value)
            return state, anchor
        if value in ('OUT', 'OUT_NOAUTO'):
            node._out_token = value
            return 'files', 'out'
        if value == 'FILE':
            node.is_archive = False
        elif value == 'PREFIX':
            return 'prefix', value
        elif value == 'AUTOUPDATED':
            return 'autoupdated', value
        elif value == 'RENAME':
            return 'rename', value
        else:
            node.resource_id = value
            return 'mode', 'resource_id'
        return state, value


class FromSandboxValue(Value):
    def __init__(self, resource_id, filenames):
        super(FromSandboxValue, self).__init__('')
        self.resource_id = resource_id
        self.filenames = filenames or []
        self.is_archive = True
        self.prefix = None
        self.autoupdated = None
        self.rename_files = []
        self._out_token = ''
        self._make_value()

    def _write(self):
        self._make_value()
        return super(FromSandboxValue, self)._write()

    def _argument_fields(self):
        fields = []
        if not self.is_archive:
            fields.append(('FILE', 'FILE'))
        if self.resource_id:
            fields.append(('resource_id', str(self.resource_id)))
        if self.autoupdated:
            fields.extend([('AUTOUPDATED', 'AUTOUPDATED'), ('autoupdated', self.autoupdated)])
        if self.prefix:
            fields.extend([('PREFIX', 'PREFIX'), ('prefix', self.prefix)])
        if self.rename_files:
            fields.append(('RENAME', 'RENAME'))
            fields.extend((('rename_files', i), name) for i, name in enumerate(self.rename_files))
        if self._out_token:
            fields.append(('out', self._out_token))
        fields.extend((('filenames', i), name) for i, name in enumerate(self.filenames))
        return fields

    def _make_value(self):
        self.name = ' '.join(value for _, value in self._argument_fields())

    def _layout_values(self):
        # Keep the editing model (resource_id, filenames, etc.) authoritative.
        # Comments follow semantic fields instead of a cached source string,
        # so edits still use the same generated argument layout as styling.
        comments = {}  # type: tp.Dict[object, tp.List[ArgumentComment]]
        for comment in self.children:
            if isinstance(comment, ArgumentComment):
                comments.setdefault(comment.anchor, []).append(comment)
        result = []
        for anchor, text in self._argument_fields():
            value = Value(text)
            for comment in comments.get(anchor, ()):
                if comment.inline:
                    value.children.append(Comment(comment.name))
                else:
                    result.append(CommElement(comment.name))
            result.append(value)
        result.extend(CommElement(comment.name) for comment in comments.get(None, ()))
        return result


class ArgumentComment(Comment):
    def __init__(self, name, anchor, inline=False):
        super(ArgumentComment, self).__init__(name)
        self.anchor = anchor
        self.inline = inline


class LicenseMacro(Macro):
    def __init__(self):
        super(LicenseMacro, self).__init__('LICENSE')

    def parse_tokens(self, tokens):
        if not tokens:
            return

        AND_TOKEN = 'AND'
        OR_TOKEN = 'OR'
        WITH_TOKEN = 'WITH'

        keywords = (AND_TOKEN, OR_TOKEN, WITH_TOKEN)

        latest = []
        already_with = False
        already_quote = False
        for i, token in enumerate(tokens):
            if token.value == mk_common.V_END:
                break
            if token.value == '"':
                if not already_quote:
                    already_quote = True
                    latest.append(token)
                    continue
            if token.value.startswith('"'):
                already_quote = True
            if already_quote:
                ends = token.value.replace('\\\\', '').replace('\\"', '')
                if ends.endswith('"') and not ends.endswith('\\"'):
                    already_quote = False
                else:
                    latest.append(token)
                    continue

            if already_with:
                if token.value in keywords:
                    raise MacroException('Unexpected {} token at position {}'.format(token.value, i))
                already_with = False
                self.children[-1].name = self.children[-1].name + ' {} {}'.format(WITH_TOKEN, token.value)
                continue
            if token.value == WITH_TOKEN:
                if not self.children:
                    raise MacroException('Unexpected {} token at position {}'.format(token.value, i))
                already_with = True
                continue

            assert not already_quote
            assert not already_with

            if token.value == AND_TOKEN:
                pass
            elif token.value == OR_TOKEN:
                if not self.children:
                    raise MacroException('Unexpected {} token at position {}'.format(token.value, i))
                self.children[-1] = LicenseOrMacroValue(self.children[-1].name, self.children[-1].comment)
            else:
                latest.append(token)

            if latest:
                candidate_value = ' '.join([i.value for i in latest if i.value])
                candidate_comment = ' '.join([i.comment for i in latest if i.comment])
                if candidate_value.startswith('(') and candidate_value.endswith(')'):
                    candidate_value = '"' + candidate_value + '"'
                if candidate_comment:
                    candidate_value += candidate_comment
                self.children.append(LicenseAndMacroValue(candidate_value, candidate_comment))
                latest = []

        else:
            raise MacroException("Something wrong: can't find END token")

    def parse_strings(self, strings):
        from . import mk_builder

        tokens = [mk_builder.Token(v, '') for v in strings] + [mk_builder.Token(mk_common.V_END, '')]
        self.parse_tokens(tokens)

    def add_values(self, *values):
        from . import mk_builder

        values_to_add = []
        for v in values:
            if self.find_values(v):
                if values_to_add and values_to_add[-1] in ('AND', 'OR'):
                    values_to_add = values_to_add[:-1]
            else:
                values_to_add.append(v)
        tokens = [mk_builder.Token(v, '') for v in values_to_add] + [mk_builder.Token(mk_common.V_END, '')]
        self.parse_tokens(tokens)

    def add_value(self, value_name):
        self.add_values(value_name)

    def contains_or(self):
        for child in self.children:
            if isinstance(child, LicenseOrMacroValue):
                return True
        return False

    def get_licenses(self):
        return list(item.key() for item in self.children)

    def _write(self):
        values = [node for node in self.children if node.node_type != TYPE_COMM_TRAILING]

        if len(values) == 1:
            return super(LicenseMacro, self)._write()

        out = ['LICENSE(']
        latest_non_comment = -1
        for i, value in enumerate(values):
            if not value.comment or value.comment != value.key():
                latest_non_comment = i

        for i, value in enumerate(values):
            if value.comment and value.comment == value.key():
                out.append('    {}'.format(value.key()))
            elif value.comment.strip():
                out.append(
                    '    {}{} {}'.format(
                        value.key()[: -len(value.comment)],
                        '' if i >= latest_non_comment else value.suffix(),
                        value.key()[-len(value.comment) :],
                    )
                )
            else:
                out.append('    {}{}'.format(value.key(), '' if i == len(values) - 1 else value.suffix()))

        out.append(')')
        return self._write_trailing_comment(out)


class LicenseAndMacroValue(Value):
    def __init__(self, value, comment=None):
        self.comment = comment
        super(LicenseAndMacroValue, self).__init__(value)

    @staticmethod
    def suffix():
        return ' AND'


class LicenseOrMacroValue(Value):
    def __init__(self, value, comment=None):
        self.comment = comment
        super(LicenseOrMacroValue, self).__init__(value)

    @staticmethod
    def suffix():
        return ' OR'


def get_comments_blocks(nodes):
    comments = []
    for el in nodes:
        if el.node_type == TYPE_COMMENT:
            comments.extend(el.name.split('\n')[:-1])

    return comments
