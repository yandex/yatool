"""Extract argument arities from ymake declarations at build time."""

import ast
import re
import sys
import typing as tp

# Reuse the formal-argument grammar from devtools/ymake/lang/confreader.cpp.
# The language server has a TypeScript implementation (schema/MacroSignature.ts),
# which cannot be imported by this PY23 library or its build-time generator.
_DECLARATION = re.compile(r'^[ \t]*macro[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(', re.MULTILINE)
_ALIASES = re.compile(r'^[ \t]*\.ALIASES[ \t]*=[ \t]*(.*)$', re.MULTILINE)
_TOKEN = re.compile(r'\s+|\\\n|\#[^\n]*|"(?:\\.|[^"\\])*"|[A-Za-z_][A-Za-z0-9_]*|\.\.\.|\[\]|.', re.DOTALL)
_MODULE = re.compile(
    r'^[ \t]*(?:multi)?module[ \t]+([A-Za-z_][A-Za-z0-9_]*)' r'(?:[ \t]*:[ \t]*([A-Za-z_][A-Za-z0-9_]*))?[ \t]*\{',
    re.MULTILINE,
)
_CONF_OPAQUE = re.compile(
    r'(?P<aliases>^[ \t]*\.ALIASES[ \t]*=(?:\\\n|[^\n])*)|\\[^\n]|^[ \t]*(?!\.ALIASES\b)[.A-Za-z_][A-Za-z0-9_.]*[ \t]*\+?=(?:\\\n|[^\n])*'
    r'|\#[^\n]*|"(?:\\.|[^"\\])*"',
    re.MULTILINE,
)
_MODULE_EVENT = re.compile(r'\{|\}|^[ \t]*\.ALIASES[ \t]*=[ \t]*(.*)$', re.MULTILINE)
_FORWARD_DEFINITION = re.compile(
    r'(?P<parameters>(?:[A-Za-z_][A-Za-z0-9_]*\s*(?:\[\]|\.\.\.)\s*,?\s*)+)\)\s*\{\s*'
    r'(?P<callee>[A-Za-z_][A-Za-z0-9_]*)\(\s*(?P<values>(?:\$[A-Za-z_][A-Za-z0-9_]*\s*)+)\)\s*\}'
)

_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_STRING = re.compile(r'^"(?:\\.|[^"\\])*"$', re.DOTALL)

# A variadic signature alone says nothing about repeated calls: VERSION replaces
# its value, while FLATC_FLAGS appends. Infer joining only for direct append-only
# declarations; the signature parser remains the authority on ambiguity.
_APPEND_DEFINITION = re.compile(
    r'\s*(?P<argument>[A-Za-z_][A-Za-z0-9_]*)\s*\.\.\.\s*\)\s*\{\s*'
    r'SET_APPEND\(\s*[A-Za-z_][A-Za-z0-9_]*\s+\$(?P=argument)\s*\)\s*\}'
)


_Signature = tp.NamedTuple(
    '_Signature',
    [('keywords', tp.Dict[str, tp.Optional[int]]), ('fixed_arity', tp.Optional[int]), ('variadic', bool)],
)


def _arguments(text, start):
    # type: (str, int) -> tp.Optional[_Signature]
    tokens = (
        match.group()
        for match in _TOKEN.finditer(text, start)
        if not match.group().isspace() and match.group() != '\\\n' and not match.group().startswith('#')
    )
    token = next(tokens, '')
    keywords = {}  # type: tp.Dict[str, tp.Optional[int]]
    names = set()
    fixed_arity = 0  # type: tp.Optional[int]
    while token != ')':
        # Specializations and unsupported declarations have no safe generic layout.
        if not _NAME.match(token) or token in names:
            return None
        name = token
        names.add(name)
        token = next(tokens, '')
        if token == '...':
            return _Signature(keywords, None, True) if next(tokens, '') == ')' else None
        if token == '{':
            while True:
                if next(tokens, '') not in ('input', 'output', 'tool', 'env'):
                    return None
                token = next(tokens, '')
                if token != ';':
                    break
            if token != '}':
                return None
            token = next(tokens, '')
        if token == '[]':
            keywords[name] = None
            fixed_arity = None
            token = next(tokens, '')
        elif token == '=':
            if not _STRING.match(next(tokens, '')):
                return None
            keywords[name] = 1
            fixed_arity = None
            token = next(tokens, '')
        elif token == '?':
            keywords[name] = 0
            fixed_arity = None
            token = next(tokens, '')
            if token.startswith('"'):
                if not _STRING.match(token) or next(tokens, '') != ':' or not _STRING.match(next(tokens, '')):
                    return None
                token = next(tokens, '')
        elif fixed_arity is not None:
            fixed_arity += 1
        if token == ')':
            break
        if token != ',':
            return None
        token = next(tokens, '')
        if token == ')':
            return None
    return _Signature(keywords, fixed_arity, False)


def _python_name(node, symbols):
    # type: (ast.AST, tp.Dict[str, str]) -> str
    if isinstance(node, ast.Name):
        return symbols.get(node.id, '')
    if isinstance(node, ast.Attribute):
        parent = _python_name(node.value, symbols)
        return parent + '.' + node.attr if parent else ''
    return ''


def _python_scope_nodes(tree):
    # type: (ast.Module) -> tp.Iterator[ast.AST]
    # Annotations of module-level macros resolve in the module namespace.
    # Function/class locals and comprehension targets must not invalidate it.
    pending = [tree]
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.ClassDef, getattr(ast, 'AsyncFunctionDef', ast.FunctionDef))):
            for field, value in ast.iter_fields(node):
                if field == 'body':
                    continue
                children = value if isinstance(value, list) else [value]
                for child in children:
                    if isinstance(child, ast.AST):
                        pending.append(child)
        elif isinstance(node, ast.Lambda):
            pending.append(node.args)
        elif isinstance(node, ast.comprehension):
            pending.extend([node.iter] + node.ifs)
        else:
            pending.extend(ast.iter_child_nodes(node))


def _python_symbols(tree):
    # type: (ast.Module) -> tp.Dict[str, str]
    symbols = {'str': 'str', 'bool': 'bool', 'tuple': 'tuple'}
    imported = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            entries = [(item.asname or item.name.split('.')[0], item.name) for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            entries = [(item.asname or item.name, (node.module or '') + '.' + item.name) for item in node.names]
        else:
            continue
        for name, target in entries:
            if name in imported and symbols.get(name) != target:
                symbols[name] = ''
            else:
                symbols[name] = target
            imported.add(name)
    # A rebound alias or builtin cannot establish the annotation's runtime type.
    for node in _python_scope_nodes(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            symbols.pop(node.id, None)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef, getattr(ast, 'AsyncFunctionDef', ast.FunctionDef))):
            symbols.pop(node.name, None)
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body:
            for item in node.names:
                symbols.pop(item.asname or item.name.split('.')[0], None)
    # Explicit global declarations may mutate the module from a nested scope.
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            for name in node.names:
                symbols.pop(name, None)
    return symbols


def _python_keyword(arg, default, symbols):
    # type: (ast.arg, ast.AST, tp.Dict[str, str]) -> tp.Optional[tp.Dict[str, tp.Optional[int]]]
    name = _python_name(arg.annotation, symbols)
    if name == 'str' and isinstance(default, ast.Constant) and isinstance(default.value, str):
        return {arg.arg: 1}
    if name == 'bool' and isinstance(default, ast.Constant) and default.value is False:
        return {arg.arg: 0}
    if isinstance(arg.annotation, ast.Subscript) and _python_name(arg.annotation.value, symbols) == 'tuple':
        item_types = arg.annotation.slice
        if (
            isinstance(item_types, ast.Tuple)
            and len(item_types.elts) == 2
            and _python_name(item_types.elts[0], symbols) == 'str'
            and isinstance(item_types.elts[1], ast.Constant)
            and item_types.elts[1].value is Ellipsis
        ):
            return {arg.arg: None}
    return None


def _python_arguments(function, decorator, symbols):
    # type: (ast.FunctionDef, ast.AST, tp.Dict[str, str]) -> tp.Optional[_Signature]
    ignored = set()
    if isinstance(decorator, ast.Call):
        if decorator.args or len(decorator.keywords) > 1:
            return None
        for keyword in decorator.keywords:
            if keyword.arg != 'ignored_args' or not isinstance(keyword.value, ast.Set):
                return None
            if not all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in keyword.value.elts):
                return None
            ignored.update(item.value for item in keyword.value.elts)
    arguments = function.args
    if arguments.defaults or arguments.kwarg or any(value is None for value in arguments.kw_defaults):
        return None
    positionals = [arg for arg in getattr(arguments, 'posonlyargs', []) + arguments.args if arg.arg not in ignored]
    if not positionals or _python_name(positionals[0].annotation, symbols) != 'ymake.Unit':
        return None
    if any(_python_name(arg.annotation, symbols) != 'str' for arg in positionals[1:]):
        return None
    if function.returns is not None and not (
        isinstance(function.returns, ast.Constant) and function.returns.value is None
    ):
        return None
    variadic = arguments.vararg is not None and arguments.vararg.arg not in ignored
    if variadic and _python_name(arguments.vararg.annotation, symbols) != 'str':
        return None
    keywords = {}  # type: tp.Dict[str, tp.Optional[int]]
    for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults):
        if arg.arg in ignored:
            continue
        keyword = _python_keyword(arg, default, symbols)
        if keyword is None:
            return None
        keywords.update(keyword)
    return _Signature(keywords, len(positionals) - 1 if not keywords and not variadic else None, variadic)


def _python_declarations(sources, include_legacy=False):
    # type: (tp.Iterable[str], bool) -> tp.Iterator[tp.Tuple[str, tp.Optional[_Signature]]]
    # Typed plugin macros use the contract in ymake/plugins/pybridge/signature_conversion.cpp.
    # stdlib ast reads declarations without importing plugins or running their decorators.
    # The C++ extractor needs a live ymake context; opaque wrappers stay unsupported here.
    for source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        symbols = _python_symbols(tree)
        deferred_annotations = any(
            isinstance(node, ast.ImportFrom)
            and node.module == '__future__'
            and any(item.name == 'annotations' for item in node.names)
            for node in tree.body
        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            if include_legacy and node.name.startswith('on'):
                yield node.name[2:].upper(), None
            decorators = [
                decorator
                for decorator in node.decorator_list
                if _python_name(decorator.func if isinstance(decorator, ast.Call) else decorator, symbols)
                == 'ymake.macro'
            ]
            if decorators:
                supported = node in tree.body and len(node.decorator_list) == 1 and not deferred_annotations
                yield node.name, _python_arguments(node, decorators[0], symbols) if supported else None


def _read_signatures(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Dict[str, _Signature]
    signatures = {}  # type: tp.Dict[str, tp.Optional[_Signature]]
    conf_declarations = (
        (declaration.group(1), _arguments(text, declaration.end()))
        for text in sources
        for declaration in _DECLARATION.finditer(text)
    )
    conf_names = set()
    for declarations in (conf_declarations, _python_declarations(python_sources)):
        for name, signature in declarations:
            # A Python *args handler accepts keywords as ordinary strings and adds
            # no layout constraints to its .conf declaration (e.g. LARGE_FILES).
            # Preserve ambiguous .conf declarations rather than guessing a variant.
            if declarations is conf_declarations:
                conf_names.add(name)
            if declarations is not conf_declarations and name in conf_names and signature == _Signature({}, None, True):
                continue
            if (
                declarations is not conf_declarations
                and name in conf_names
                and signatures.get(name) == _Signature({}, None, True)
            ):
                # An opaque conf hook adds no argument constraints either. The
                # typed plugin still defines the grammar (e.g. YQL UDF policy hooks).
                signatures.pop(name)
            if name in signatures and signatures[name] != signature:
                signatures[name] = None
            else:
                signatures[name] = signature
    return {name: signature for name, signature in signatures.items() if signature is not None}


def read_signatures(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Dict[str, tp.Dict[str, tp.Optional[int]]]
    return {
        name: signature.keywords
        for name, signature in _read_signatures(sources, python_sources).items()
        if signature.keywords
    }


def read_aliases(sources):
    # type: (tp.Iterable[str]) -> tp.Dict[str, tp.Set[str]]
    # Preserve unknown targets too: a missing schema must not look like a
    # target with no keyword arguments.
    aliases = {}  # type: tp.Dict[str, tp.Set[str]]
    for source in sources:
        source = _TOKEN.sub(
            lambda match: ' ' if match.group().startswith(('#', '"')) else match.group(), source
        ).replace('\\\n', ' ')
        for declaration in _ALIASES.finditer(source):
            for pair in declaration.group(1).split(' '):
                alias, separator, target = pair.partition('=')
                if separator and _NAME.match(alias) and _NAME.match(target):
                    aliases.setdefault(alias, set()).add(target)
    return aliases


_Module = tp.NamedTuple(
    '_Module',
    [
        ('name', str),
        ('base', tp.Optional[str]),
        ('aliases', tp.Dict[str, tp.Set[str]]),
        ('variants', tp.List['_Module']),
    ],
)


def _hide_conf_value(match):
    # type: (tp.Match[str]) -> str
    if match.lastgroup == 'aliases':
        value = re.sub(r'\#[^\n]*', lambda comment: ' ' * len(comment.group()), match.group())
        return value.replace('\\\n', '  ')
    return re.sub(r'[^\n]', ' ', match.group())


def _module_definitions(sources):
    # type: (tp.Iterable[str]) -> tp.Dict[str, tp.List[_Module]]
    modules = {}  # type: tp.Dict[str, tp.List[_Module]]
    for source in sources:
        # Configuration assignments are line values, not balanced expressions:
        # shell snippets may contain unmatched braces and quotes. Hide them
        # before looking for module scopes, keeping source offsets intact.
        clean = _CONF_OPAQUE.sub(_hide_conf_value, source).replace('\\\n', '  ')
        headers = {
            match.end() - 1: _Module(name=match.group(1), base=match.group(2), aliases={}, variants=[])
            for match in _MODULE.finditer(clean)
        }
        stack = []  # type: tp.List[tp.Optional[_Module]]
        for event in _MODULE_EVENT.finditer(clean):
            if event.group() == '{':
                module = headers.get(event.start())
                if module is not None:
                    owner = next((item for item in reversed(stack) if item is not None), None)
                    if owner is None:
                        modules.setdefault(module.name, []).append(module)
                    else:
                        owner.variants.append(module)
                stack.append(module)
            elif event.group() == '}':
                if stack:
                    stack.pop()
            else:
                module = next((item for item in reversed(stack) if item is not None), None)
                if module is None:
                    continue
                raw = event.group(1).strip()
                if '"' in source[event.start() : event.end()].partition('=')[2].split('#', 1)[0]:
                    module.aliases.setdefault('', set()).add('')
                for pair in raw.split():
                    alias, separator, target = pair.partition('=')
                    if separator and _NAME.match(alias) and _NAME.match(target):
                        module.aliases.setdefault(alias, set()).add(target)
                    else:
                        # An unsupported binding must not establish a context
                        # in which absence of an alias would permit joining.
                        module.aliases.setdefault('', set()).add('')
    return modules


def _collect_module_aliases(module, modules, seen):
    # type: (_Module, tp.Dict[str, tp.List[_Module]], tp.Set[int]) -> tp.Optional[tp.Dict[str, tp.Set[str]]]
    if id(module) in seen or '' in module.aliases:
        return None
    seen = seen | {id(module)}
    aliases = {name: set(targets) for name, targets in module.aliases.items()}
    parents = modules.get(module.base, []) if module.base else []
    if module.base and not parents:
        return None
    for item in parents + module.variants:
        inherited = _collect_module_aliases(item, modules=modules, seen=seen)
        if inherited is None:
            return None
        for name, targets in inherited.items():
            aliases.setdefault(name, set()).update(targets)
    return aliases


def read_module_aliases(sources):
    # type: (tp.Iterable[str]) -> tp.Dict[str, tp.Optional[tp.Dict[str, tp.Set[str]]]]
    modules = _module_definitions(sources)
    result = {}  # type: tp.Dict[str, tp.Optional[tp.Dict[str, tp.Set[str]]]]

    for name, definitions in modules.items():
        aliases = {}  # type: tp.Dict[str, tp.Set[str]]
        for module in definitions:
            inherited = _collect_module_aliases(module, modules=modules, seen=set())
            if inherited is None:
                result[name] = None
                break
            for alias, targets in inherited.items():
                aliases.setdefault(alias, set()).update(targets)
        else:
            result[name] = aliases
    return result


def read_forwarded_macros(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Dict[str, str]
    sources = list(sources)
    python_sources = list(python_sources)
    signatures = _read_signatures(sources, python_sources)
    forwards = {}  # type: tp.Dict[str, tp.Optional[str]]
    for source in sources:
        source = _TOKEN.sub(lambda match: '\n' if match.group().startswith('#') else match.group(), source)
        for declaration in _DECLARATION.finditer(source):
            name = declaration.group(1)
            signature = signatures.get(name)
            body = _FORWARD_DEFINITION.match(source, declaration.end())
            target = None
            if (
                body
                and signature
                and signature.variadic
                and all(value is None for value in signature.keywords.values())
            ):
                parameters = re.findall(r'[A-Za-z_][A-Za-z0-9_]*', body.group('parameters'))
                if body.group('values').split() == ['$' + parameter for parameter in parameters]:
                    target = body.group('callee')
            forwards[name] = target if name not in forwards or forwards[name] == target else None
    python_names = {name for name, _ in _python_declarations(python_sources, include_legacy=True)}
    return {name: target for name, target in forwards.items() if target is not None and name not in python_names}


def read_positional_arities(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Dict[str, int]
    return {
        name: signature.fixed_arity
        for name, signature in _read_signatures(sources, python_sources).items()
        if signature.fixed_arity is not None
    }


def read_variadic_macros(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Set[str]
    return {name for name, signature in _read_signatures(sources, python_sources).items() if signature.variadic}


def read_positional_macros(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Set[str]
    sources = list(sources)
    python_sources = list(python_sources)
    signatures = _read_signatures(sources, python_sources)
    # An opaque Python *args implementation can recognize undeclared modes.
    # Its positional signature must not stand in for a complete keyword set.
    python_names = {name for name, _ in _python_declarations(python_sources, include_legacy=True)}
    return {name for name, signature in signatures.items() if not signature.keywords and name not in python_names}


def read_append_macros(sources, python_sources=()):
    # type: (tp.Iterable[str], tp.Iterable[str]) -> tp.Set[str]
    sources = list(sources)
    python_sources = list(python_sources)
    signatures = _read_signatures(sources, python_sources)
    append_only = {}  # type: tp.Dict[str, bool]
    for source in sources:
        source = _TOKEN.sub(lambda match: '\n' if match.group().startswith('#') else match.group(), source)
        for declaration in _DECLARATION.finditer(source):
            name = declaration.group(1)
            append_only[name] = append_only.get(name, True) and bool(
                _APPEND_DEFINITION.match(source, declaration.end())
            )
    # Python implementations may override a .conf declaration. Their argument
    # annotations describe cardinality, not whether their body is append-only.
    python_names = {name for name, _ in _python_declarations(python_sources, include_legacy=True)}
    return {
        name
        for name, append in append_only.items()
        if append and signatures.get(name) == _Signature({}, None, True) and name not in python_names
    }


if __name__ == '__main__':
    conf_sources = []
    python_sources = []
    for path in sys.argv[1:]:
        with open(path) as source:
            (python_sources if path.endswith('.py') else conf_sources).append(source.read())
    signatures = _read_signatures(conf_sources, python_sources)
    print('# Generated from ymake declarations and typed Python macros; do not edit.')
    print('KEYWORDS = {')
    for name, signature in sorted(signatures.items()):
        if signature.keywords:
            arguments = ', '.join('{!r}: {!r}'.format(key, value) for key, value in sorted(signature.keywords.items()))
            print('    {!r}: {{{}}},'.format(name, arguments))
    print('}')
    print('ALIASES = {')
    for name, targets in sorted(read_aliases(conf_sources).items()):
        print('    {!r}: frozenset({!r}),'.format(name, sorted(targets)))
    print('}')
    print('MODULE_ALIASES = {')
    for name, aliases in sorted(read_module_aliases(conf_sources).items()):
        if aliases is None:
            print('    {!r}: None,'.format(name))
        else:
            bindings = ', '.join(
                '{!r}: frozenset({!r})'.format(alias, sorted(targets)) for alias, targets in sorted(aliases.items())
            )
            print('    {!r}: {{{}}},'.format(name, bindings))
    print('}')
    print('FORWARD_MACROS = {')
    for name, target in sorted(read_forwarded_macros(conf_sources, python_sources).items()):
        print('    {!r}: {!r},'.format(name, target))
    print('}')
    print('FIXED_POSITIONAL_ARITIES = {')
    for name, signature in sorted(signatures.items()):
        if signature.fixed_arity is not None:
            print('    {!r}: {!r},'.format(name, signature.fixed_arity))
    print('}')
    print('VARIADIC_MACROS = frozenset([')
    for name, signature in sorted(signatures.items()):
        if signature.variadic:
            print('    {!r},'.format(name))
    print('])')
    print('POSITIONAL_MACROS = frozenset({!r})'.format(sorted(read_positional_macros(conf_sources, python_sources))))
    print('APPEND_MACROS = frozenset({!r})'.format(sorted(read_append_macros(conf_sources, python_sources))))
