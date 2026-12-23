import copy
import typing as tp

from . import mk_common
from . import macro_definitions
from . import macro_signatures
from . import mk_parser

STYLE_JOIN_MACROS = mk_common.SAFE_JOIN_MACROS | macro_signatures.APPEND_MACROS
SOURCE_MACROS = frozenset(('SRCS', 'PY_SRCS'))


class _SourceKeys(object):
    def __init__(self, source_count=0):
        self.source_count = source_count
        self.named = set()  # type: tp.Set[tp.Tuple[str, str]]
        self.implicit = set()  # type: tp.Set[tp.Tuple[str, str]]
        self.suffixes = set()  # type: tp.Set[tp.Tuple[str, str]]

    def isdisjoint(self, other):
        # type: (_SourceKeys) -> bool
        # Implicit modules have an unknown common namespace prefix. An explicit
        # name can coincide with one only at a dot-delimited suffix.
        return (
            self.named.isdisjoint(other.named)
            and self.implicit.isdisjoint(other.implicit)
            and self.implicit.isdisjoint(other.suffixes)
            and self.suffixes.isdisjoint(other.implicit)
        )

    def update(self, other):
        # type: (_SourceKeys) -> None
        self.named.update(other.named)
        self.implicit.update(other.implicit)
        self.suffixes.update(other.suffixes)
        self.source_count += other.source_count


_JoinCandidate = tp.NamedTuple(
    '_JoinCandidate',
    [('node', macro_definitions.Macro), ('source_keys', tp.Optional[_SourceKeys])],
)


class Token(object):
    def __init__(self, value='', comment=''):
        self.value = value
        self.comment = comment

    def __str__(self):
        return '"{value}" "{comment}"'.format(value=self.value, comment=self.comment)


class Builder(object):
    def __init__(self, preserve_comment_positions=False):
        # type: (bool) -> None
        # Project editors expect SAFE_JOIN_MACROS to form one editable node.
        # Formatting opts into lexical boundaries to keep comments in place.
        self.preserve_comment_positions = preserve_comment_positions
        # Keep legacy editors' normalized nodes. Styling additionally derives
        # append-only macros from configuration; the legacy set covers opaque
        # built-ins/plugins that have no usable declaration in that schema.
        self.join_macros = STYLE_JOIN_MACROS if preserve_comment_positions else mk_common.SAFE_JOIN_MACROS
        self.root = macro_definitions.MakeList('root')
        self.current = self.root
        self.last_macro = None
        self.pending_merge = None
        self.after_macro = False
        self.comments = []
        self.macros_stack = []
        self.scope = {}
        self.scope_stack = []
        self.value_tokens = []
        self.if_value_comment = False
        self.current_macro_name = ''
        self.module_name = None  # type: tp.Optional[str]

    def on_macro_start(self, name):
        self._finish_macro()
        if self.comments:
            self._flush_comments()
            # Joining past a standalone explanation would move it away from
            # the values it documents. Keep the next occurrence separate.
            if self.preserve_comment_positions:
                self.scope = {}
        self.current_macro_name = name
        self.after_macro = False

    def on_macro_end(self):
        if self.current_macro_name in macro_signatures.MODULE_ALIASES:
            # Some declared projects (e.g. FBS_LIBRARY) use a generic editing
            # node. Infer context only from an unambiguous top-level header;
            # conditional or nested headers keep the conservative global rules.
            self.module_name = (
                self.current_macro_name if self.current is self.root and self.module_name is None else None
            )
        elif self.current_macro_name == 'END':
            self.module_name = None
        if self.value_tokens:
            self.value_tokens.append(Token(mk_common.V_END))

        removed_empty_peerdir = (
            self.preserve_comment_positions and self.current_macro_name == 'PEERDIR' and not self.value_tokens
        )
        if self.preserve_comment_positions and self.current_macro_name not in self.scope and not removed_empty_peerdir:
            # An empty PEERDIR disappears on output and must not split otherwise
            # adjacent calls. A following comment still clears scope below.
            self.scope = {}
        source_macro = self.current_macro_name in SOURCE_MACROS
        join_keywords = self._join_keywords() if self.preserve_comment_positions else set()
        can_join = not self.preserve_comment_positions or (
            join_keywords is not None
            and self._alias_calls_append()
            and not any(
                token.comment or '$' in token.value or not self._plain_argument(token.value, join_keywords)
                for token in self.value_tokens
                if token.value is not mk_common.V_END
            )
        )
        if not can_join:
            # Comments keep their call boundary; expansion may observe the preceding value.
            self.scope = {}

        if self.current_macro_name in self.scope:
            # Wait until the macro's physical line ends: a following inline
            # comment needs a separate occurrence. Parse into the chosen node
            # once, after that decision, without constructing a temporary AST.
            self.pending_merge = (self.scope[self.current_macro_name], self.value_tokens)
            self.after_macro = True
            self.value_tokens = []
            return
        else:
            node = macro_definitions.Macro.create_node(self.current_macro_name)
            node, complete = self._parse_tokens(node, self.value_tokens)
            if node.name in self.join_macros and can_join and complete and not removed_empty_peerdir:
                source_keys = self._source_keys(node) if self.preserve_comment_positions and source_macro else None
                if not self.preserve_comment_positions or not source_macro or source_keys is not None:
                    self.scope[node.name] = _JoinCandidate(node, source_keys)

        if node.name in ['ELSE', 'ELSEIF', 'ENDIF']:
            self.scope = {}
            if self.current.name in ['ELSE', 'ELSEIF'] and self.macros_stack:
                self.current = self.macros_stack.pop()
        self.current.children.append(node)
        self.last_macro = node
        self.after_macro = True

        if node.name in mk_common.PROJECT_MACROS or node.name in ['IF', 'ELSE', 'ELSEIF']:
            self.macros_stack.append(self.current)
            self.current = node
            if node.name not in ['ELSE', 'ELSEIF']:
                self.scope_stack.append(self.scope)
                self.scope = {}
        elif node.name in ['END', 'ENDIF']:
            # An INCLUDE fragment may close a module or condition that was
            # opened elsewhere. Such a closer must not consume a local block
            # of a different kind or the root sentinel.
            closes_current = (
                self.current.name in mk_common.PROJECT_MACROS if node.name == 'END' else self.current.name == 'IF'
            )
            if closes_current:
                self.current = self.macros_stack.pop()
                self.scope = self.scope_stack.pop()
            else:
                self.scope = {}

        self.value_tokens = []

    def _parse_tokens(self, node, tokens):
        # type: (macro_definitions.Macro, list[Token]) -> tuple[macro_definitions.Macro, bool]
        if not self.preserve_comment_positions:
            node.parse_tokens(tokens)
            return node, True

        complete = True
        node.parse_tokens_for_style(tokens)
        if type(node).parse_tokens is not macro_definitions.Macro.parse_tokens:
            # Editing adapters can reorder/replace modifiers, sort values, or
            # discard fields they cannot represent. Formatting must preserve
            # the lexical arguments instead, including repeats and comments.
            expected = []
            for token in tokens:
                if token.value and token.value != mk_common.V_END:
                    expected.append(('value', token.value))
                if token.comment:
                    expected.append(('comment', token.comment))
            collector = _StyleSyntaxCollector()
            mk_parser.Parser(collector).parse(node.dump())
            quoted_header_parameter = False
            if isinstance(node, macro_definitions.Project):
                # A quoted marker stored as a version/export is a parameter in
                # ymake. Project names and literal PREFIX values remain typed.
                for value in node.get_values():
                    arguments = [value.major_version, value.minor_version] + value.exports
                    quoted_header_parameter = any(
                        mk_common.literal_argument(argument) in ('PREFIX', 'EXPORTS') for argument in arguments
                    )
            if collector.events != expected or quoted_header_parameter:
                # Reordering can still represent complete arguments, but a lost
                # token may be a pending modifier. Joining another call would
                # let that modifier consume an argument from the next scope.
                complete = sorted(collector.events) == sorted(expected)
                node = macro_definitions.Macro(node.name)
                node.parse_tokens(tokens)
        return node, complete

    def _join_keywords(self):
        # type: () -> tp.Optional[tp.Set[str]]
        # ymake applies aliases once. Include every possible direct target,
        # since formatting has no module context. Unknown grammars are not
        # evidence that a call contains only positional values.
        names = {self.current_macro_name}
        names.update(macro_signatures.ALIASES.get(self.current_macro_name, ()))
        keywords = set()  # type: tp.Set[str]
        for name in names:
            keywords.update(macro_signatures.KEYWORDS.get(name, ()))
            layout = macro_definitions.ARGUMENT_LAYOUTS.get(name)
            if layout is None:
                if (
                    name not in macro_signatures.POSITIONAL_MACROS
                    and name not in macro_signatures.KEYWORDS
                    and name not in mk_common.SAFE_JOIN_MACROS
                ):
                    return None
                continue
            keywords.update(layout.keywords)
            keywords.update(layout.prefixes)
            keywords.update(layout.leading_flags)
        return keywords

    def _alias_calls_append(self):
        # type: () -> bool
        # A positional signature does not make an alias compositional: DOCS
        # expands each SRCS separately and applies glob limits to each call.
        aliases = macro_signatures.MODULE_ALIASES.get(self.module_name, macro_signatures.ALIASES)
        if aliases is None:
            return False
        for target in aliases.get(self.current_macro_name, ()):
            seen = set()
            while target not in self.join_macros:
                if target in seen or target not in macro_signatures.FORWARD_MACROS:
                    return False
                seen.add(target)
                target = macro_signatures.FORWARD_MACROS[target]
        return True

    def _plain_argument(self, value, keywords):
        # type: (str, tp.Set[str]) -> bool
        if not value or value == mk_common.V_END:
            return True
        literal = mk_common.literal_argument(value)
        if literal is None:
            return False
        # Compiler flags are split again by PrepareMacroCall after unquoting.
        values = literal.split(' ') if self.current_macro_name in ('CFLAGS', 'CXXFLAGS') else (literal,)
        return keywords.isdisjoint(values)

    @staticmethod
    def _source_argument(value):
        # type: (str) -> tp.Optional[str]
        # Keep the source spelling; only analyze simple literal identities.
        if not value or '\\' in value or '\n' in value or '\r' in value:
            return None
        literal = mk_common.literal_argument(value)
        if literal is None:
            return None
        return literal or None

    @staticmethod
    def _source_identity(argument):
        # type: (str) -> tp.Optional[_SourceKeys]
        keys = _SourceKeys(source_count=1)
        path, separator, module = argument.partition('=')
        # Coverage enables Cython tracing for the entire call if any .pyx
        # matches its filter, so even distinct paths have call-local behavior.
        if not path or path.endswith('.pyx'):
            return None
        if path.endswith('.gztproto') and not separator:
            # PROTO's Python variant feeds Gazetteer sources into the same
            # generated PY_SRCS call as .proto, with the same module suffixes.
            path = path[: -len('.gztproto')] + '.proto'
        if not path.endswith(('.py', '.pyi', '.proto', '.ev')):
            if separator:
                return None
            keys.named.add(('path', argument))
            return keys
        stem, suffix = path.rsplit('.', 1)
        if separator:
            # Generated source mappings depend on suffixes selected by the
            # module configuration. Only direct Python identities are known.
            if suffix not in ('py', 'pyi') or not module:
                return None
        else:
            # PROTO normalizes '-' in implicit names, but leaves explicit
            # file=module names intact. Both contexts are possible here.
            stem = stem.replace('/', '.')
            # Separate .proto/.ev calls can feed one generated PY_SRCS after
            # joining, so their implicit module bases need collision checks too.
            keys.implicit.update(((suffix, stem), (suffix, stem.replace('-', '_'))))
            if path.rsplit('/', 1)[-1] != '__main__.py':
                return keys
            # Python2 programs name any implicit entry file __main__. Keep its
            # normal identity too, since the enclosing module may be Python3.
            module = '__main__'
        # Resource names replace dots with slashes; explicit spellings such
        # as pkg.mod and pkg/mod must not acquire the same destination on join.
        module = module.replace('/', '.')
        keys.named.add((suffix, module))
        parts = module.split('.')
        for index in range(len(parts)):
            keys.suffixes.add((suffix, '.'.join(parts[index:])))
        return keys

    @staticmethod
    def _source_keys(node):
        # type: (macro_definitions.Macro) -> tp.Optional[_SourceKeys]
        # PY_SRCS checks .py and .pyi duplicates separately within each call.
        keys = _SourceKeys()
        for value in node.get_values():
            if not isinstance(value, macro_definitions.SrcValue):
                return None
            argument = Builder._source_argument(value.filepath)
            if argument is None:
                return None
            item = Builder._source_identity(argument)
            if item is None or not keys.isdisjoint(item):
                return None
            keys.update(item)
        return keys

    def _finish_macro(self, join=True):
        if self.pending_merge is not None:
            candidate, tokens = self.pending_merge
            previous = candidate.node
            if self.preserve_comment_positions:
                node, complete = self._parse_tokens(macro_definitions.Macro.create_node(previous.name), tokens)
                join = join and complete
                source_keys = None
                if join and candidate.source_keys is not None:
                    source_keys = self._source_keys(node)
                    join = source_keys is not None and candidate.source_keys.isdisjoint(source_keys)
                at_limit = False
                if join:
                    if source_keys is not None:
                        # Plain source values each print on one line. The two
                        # delimiter lines also bound empty and compact calls.
                        lines = candidate.source_keys.source_count + source_keys.source_count + 2
                    else:
                        combined = copy.copy(previous)
                        combined.children = previous.children + node.children
                        lines = combined.dump().count('\n')
                    at_limit = lines > macro_definitions.MAX_MERGED_LIST_LINES
                    join = not at_limit
                if not join:
                    self.scope = {node.name: _JoinCandidate(node, source_keys)} if at_limit else {}
                if join:
                    previous.children.extend(node.children)
                    if source_keys is not None:
                        # Retain identities with the candidate to avoid rescanning
                        # an ever-growing source list on each appended call.
                        candidate.source_keys.update(source_keys)
                    node = previous
            else:
                node = previous if join else macro_definitions.Macro.create_node(previous.name)
                self._parse_tokens(node, tokens)
            if not join:
                self.current.children.append(node)
            self.last_macro = node
            self.pending_merge = None

    def on_value(self, value):
        token = Token(value)
        self.value_tokens.append(token)
        self.if_value_comment = True

    def on_comment(self, comment):
        if self.after_macro:
            self._finish_macro(join=not self.preserve_comment_positions)
            self.last_macro.children.append(macro_definitions.TrailingComment(comment + '\n'))
            if self.preserve_comment_positions:
                self.scope = {}
        else:
            self.comments.append(comment + '\n')

    def _flush_comments(self):
        # Standalone comments belong to the current lexical block, even when
        # the preceding macro is ENDIF. Do not infer attachment from blank
        # lines: printing itself normalizes those lines.
        self.current.children.append(macro_definitions.CommInside(''.join(self.comments)))
        self.comments = []

    def on_value_comment(self, comment):
        if self.if_value_comment:
            self.value_tokens[-1].comment = comment
            self.if_value_comment = False
        else:
            token = Token('', comment)
            self.value_tokens.append(token)

    def on_value_new_line(self):
        self.if_value_comment = False

    def on_new_line(self):
        self._finish_macro()
        self.after_macro = False
        self.if_value_comment = False

    def on_global_end(self):
        self._finish_macro()
        if self.comments:
            self._flush_comments()


class _StyleSyntaxCollector(object):
    def __init__(self):
        self.events = []

    def on_value(self, value):
        self.events.append(('value', value))

    def on_comment(self, comment):
        self.events.append(('comment', comment))

    on_value_comment = on_comment

    def on_macro_start(self, name):
        pass

    def on_macro_end(self):
        pass

    def on_new_line(self):
        pass

    def on_value_new_line(self):
        pass

    def on_global_end(self):
        pass
