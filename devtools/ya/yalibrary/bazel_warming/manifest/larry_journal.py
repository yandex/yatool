"""Read the finalized publication observations of one isolated Larry attempt."""

from collections.abc import Set
from enum import StrEnum
import json
from pathlib import Path
from typing import BinaryIO, NamedTuple

from yalibrary.store.bazel_store import protocol
from yalibrary.bazel_warming.manifest import model

_VERSION = 1
_RECORD_LIMIT = 16 * 1024 * 1024 + 4096


class NodeState(StrEnum):
    EXECUTED = 'executed'
    RESTORED = 'restored'
    FAILED = 'failed'
    NOT_REACHED = 'not_reached'


class PublicationState(StrEnum):
    ALREADY_PRESENT = 'already_present'
    INELIGIBLE = 'ineligible'
    UNVERIFIED_NAMES = 'unverified_names'
    DISABLED = 'disabled'
    SKIPPED_SIZE = 'skipped_size'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    PUBLISHED = 'published'


class Publication(NamedTuple):
    status: PublicationState
    files: tuple[model.WrittenFile, ...]


class Observations(NamedTuple):
    nodes: dict[str, NodeState]
    publications: dict[str, Publication]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record: dict[str, object] = {}
    for key, value in pairs:
        if key in record:
            raise model.ManifestError('Duplicate field in the Larry warming journal.')
        record[key] = value
    return record


def _publication_files(raw_files: object) -> tuple[model.WrittenFile, ...]:
    if not isinstance(raw_files, list) or not raw_files:
        raise model.ManifestError('Larry publication files must be a nonempty array.')
    files = []
    sizes: dict[str, int] = {}
    links: dict[str, str] = {}
    for value in raw_files:
        file = model.WrittenFile.from_dict(value)
        if file.path in sizes or file.size >= 2**64 or ('symlink' in value and file.symlink is None):
            raise model.ManifestError('Invalid or duplicate Larry publication file.')
        sizes[file.path] = file.size
        if file.symlink is not None:
            links[file.path] = file.symlink
        files.append(file)
    try:
        targets = protocol.resolve_symlinks(sizes, links)
    except (ValueError, RecursionError) as error:
        raise model.ManifestError('Invalid Larry publication file layout.') from error
    if any(sizes[link] != sizes[target] for link, target in targets.items()):
        raise model.ManifestError('A Larry journal symlink and its target have different sizes.')
    return tuple(files)


def _next_record(journal: BinaryIO) -> dict[str, object] | None:
    line = journal.readline(_RECORD_LIMIT + 2)
    if not line:
        return None
    if len(line) > _RECORD_LIMIT + 1 or not line.endswith(b'\n'):
        raise model.ManifestError('Incomplete or oversized Larry warming record.')
    try:
        value = json.loads(line.decode('utf-8'), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as error:
        raise model.ManifestError('Invalid Larry warming journal record.') from error
    if not isinstance(value, dict):
        raise model.ManifestError('A Larry warming record must be an object.')
    return value


def read_larry_warming_journal(path: Path, dispatched_uids: set[str], selected_uids: Set[str]) -> Observations:
    """Check attempt identity and reconcile all evaluations with the graph."""
    with path.open('rb') as journal:
        header = _next_record(journal)
        if (
            header != {'type': 'header', 'version': _VERSION, 'attempt': path.name}
            or type(header['version']) is not int
        ):
            raise model.ManifestError('The Larry journal attempt or version does not match.')

        nodes: dict[str, NodeState] = {}
        publications: dict[str, Publication] = {}
        observed_publications: set[str] = set()
        while (item := _next_record(journal)) is not None:
            kind = item.get('type')
            if kind == 'complete':
                if (
                    set(item) != {'type', 'records'}
                    or type(item['records']) is not int
                    or item['records'] != len(nodes) + len(observed_publications)
                    or journal.read(1)
                    or nodes.keys() != dispatched_uids
                ):
                    raise model.ManifestError('The Larry journal footer does not match the dispatched graph.')
                for uid, state in nodes.items():
                    if (state in ('executed', 'restored')) != (uid in observed_publications):
                        raise model.ManifestError('The Larry execution and publication records disagree.')
                return Observations(nodes, publications)
            uid, status = item.get('uid'), item.get('status')
            if not isinstance(uid, str) or uid not in dispatched_uids or not isinstance(status, str):
                raise model.ManifestError('Invalid UID or status in the Larry warming journal.')
            common_keys = {'type', 'uid', 'status'}
            if kind == 'node':
                if set(item) != common_keys or status not in NodeState or uid in nodes:
                    raise model.ManifestError('Invalid or duplicate Larry execution record.')
                nodes[uid] = NodeState(status)
            elif kind == 'publication':
                if (
                    nodes
                    or status not in PublicationState
                    or uid in observed_publications
                    or set(item) - common_keys - {'files'}
                    or (status in ('published', 'skipped_size') and 'files' not in item)
                ):
                    raise model.ManifestError('Invalid, misplaced or duplicate Larry publication record.')
                files = _publication_files(item['files']) if 'files' in item else ()
                observed_publications.add(uid)
                if uid in selected_uids:
                    publications[uid] = Publication(PublicationState(status), files)
            else:
                raise model.ManifestError('Unknown Larry warming record type.')
    raise model.ManifestError('Larry left an incomplete warming journal.')
