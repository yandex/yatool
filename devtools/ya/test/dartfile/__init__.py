import base64
import collections.abc
import six
import shlex

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devtools.ya.test.test_types.common import AbstractTestSuite  # noqa

MERGE_FIELDS = ["TEST-FILES"]
HASH_FIELDS = ["SCRIPT-REL-PATH", "SOURCE-FOLDER-PATH", "TEST-NAME"]


type DartEntry = dict[str, str | list[str]]
type DartParseErrorReporter = collections.abc.Callable[[str, DartEntry], None]


def parse_dart(
    dart_content: collections.abc.Iterable[str],
    string_pool: dict[str, str] | None = None,
    *,
    record_separator: str | None = None,
    on_error: DartParseErrorReporter | None = None,
) -> list[DartEntry]:
    """Parse records, retaining the legacy separator prefix for callers without an exact delimiter.

    With on_error, report the first malformed line per record and discard that record.
    Omit ambiguous fields from the diagnostic context if the record has duplicate keys.
    """
    result: list[DartEntry] = []
    dart_entry: DartEntry = {}
    field_count = 0
    error = None

    def error_context() -> DartEntry:
        # A continuation that looks like a field can overwrite the real value.
        return dart_entry if field_count == len(dart_entry) else {}

    for line_number, line in enumerate(dart_content, 1):
        is_record_separator = line == record_separator if record_separator is not None else line.startswith('===')
        if is_record_separator:
            if error is not None and on_error is not None:
                on_error(error, error_context())
            elif dart_entry:
                result.append(dart_entry)
            dart_entry = {}
            field_count = 0
            error = None
        elif line:
            key, separator, value = line.partition(': ')
            if not separator:
                error = error or f"Malformed DART field at line {line_number}: expected 'KEY: VALUE' on one line"
                if on_error is None:
                    raise ValueError(error)
                continue
            key = key.strip()
            value = value.strip()
            if value.startswith('"') and value.endswith('"'):
                value = value.strip('"').split(';')
            if string_pool is not None:
                key = string_pool.setdefault(key, key)
                if isinstance(value, list):
                    value = [string_pool.setdefault(item, item) for item in value]
                else:
                    value = string_pool.setdefault(value, value)
            dart_entry[key] = value
            field_count += 1

    if error is not None and on_error is not None:
        on_error(error, error_context())
    return result


def get_dart_id(dart_info):
    return tuple(dart_info[v] for v in HASH_FIELDS)


def get_suite_id(suite: "AbstractTestSuite") -> tuple[str, ...]:
    return (suite.name, type(suite).__name__, suite.project_path, suite.salt)


def merge_darts(darts):
    darts_map = {}
    for dart_info in darts:
        dart_uid = get_dart_id(dart_info)
        if dart_uid not in darts_map:
            darts_map[dart_uid] = dart_info
        else:
            for field in MERGE_FIELDS:
                if field in darts_map[dart_uid] and field in dart_info:
                    darts_map[dart_uid][field].extend(dart_info[field])
                else:
                    raise AssertionError(
                        "field {} not found in dartinfo. old dart: {} new dart: {}".format(
                            field, darts_map[dart_uid], dart_info
                        )
                    )
    for dart_uid, dart_info in six.iteritems(darts_map):
        for field in MERGE_FIELDS:
            if field in dart_info:
                dart_info[field] = sorted(list(set(dart_info[field])))

    return [darts_map[key] for key in sorted(darts_map.keys())]


def decode_recipe_cmdline(raw):
    recipes_string = six.ensure_str(base64.b64decode(raw))
    recipes_cmds = []
    for line in recipes_string.splitlines():
        line = line.strip()
        if line:
            args = shlex.split(line)
            recipes_cmds.append(args)
    return recipes_cmds
