"""Validate the aggregate fingerprint section of an imprint cache."""

import hashlib
import json
import logging
import ntpath
import os
import posixpath

import six

from exts import hashing

logger = logging.getLogger(__name__)
_VERSION = 6
_HASH_PROBE = 'imprint path fingerprint cache'


def _relative_source_path(path):
    return (
        isinstance(path, six.string_types)
        and bool(path)
        and not path.startswith('/')
        and not ntpath.splitdrive(path)[0]
        and '\\' not in path
        and posixpath.normpath(path) == path
        and path not in ('.', '..', '.arc')
        and not path.startswith(('../', '.arc/'))
    )


def unchanged_path_fingerprints(root, fingerprints, changed):
    changed = set(changed)
    if not all(_relative_source_path(path) for path in changed):
        raise ValueError('Expected root-relative paths in imprint change list')

    parents = set()
    for path in changed:
        parent = posixpath.dirname(path)
        while parent and parent not in parents:
            parents.add(parent)
            parent = posixpath.dirname(parent)

    def affected(path):
        if path in parents:
            return True
        while path:
            if path in changed:
                return True
            path = posixpath.dirname(path)
        return False

    return {
        os.path.join(root, path.replace('/', os.sep)): fingerprint
        for path, fingerprint in fingerprints.items()
        if _relative_source_path(path)
        and isinstance(fingerprint, six.string_types)
        and fingerprint
        and not affected(path)
    }


def _digest(payload):
    data = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def capture_path_fingerprints(root, path_fingerprints, excluded_dirs, restored_paths=()):
    if restored_paths:
        # A trusted changelist preserves the path below the root. The root itself can differ between checkouts.
        normalized_root = os.path.normpath(root)
        if os.path.realpath(normalized_root) != normalized_root:
            restored_paths = ()
    root = os.path.join(root, '')
    fingerprints = {}
    for path, value in path_fingerprints:
        if not path.startswith(root):
            continue
        relative = path[len(root) :].replace(os.sep, '/')
        if (
            _relative_source_path(relative)
            and os.path.normpath(path) == path
            and (path in restored_paths or (os.path.realpath(path) == path and os.path.exists(path)))
        ):
            fingerprints[relative] = value
    if not fingerprints:
        return None
    # Directory fingerprints sort absolute paths, including their separators.
    payload = [_VERSION, os.sep, str(hashing.fast_hash(_HASH_PROBE)), list(excluded_dirs), fingerprints]
    logger.debug('Saving %s aggregate source fingerprints', len(fingerprints))
    return [_digest(payload), payload]


def restore_path_fingerprints(root, record, changed_paths, excluded_dirs):
    if record is None:
        return {}
    try:
        checksum, payload = record
        version, path_separator, hash_probe, exclusions, fingerprints = payload
        if (
            version != _VERSION
            or path_separator != os.sep
            or hash_probe != str(hashing.fast_hash(_HASH_PROBE))
            or exclusions != list(excluded_dirs)
            or not isinstance(fingerprints, dict)
            or _digest(payload) != checksum
        ):
            return {}
        restored = unchanged_path_fingerprints(root, fingerprints, changed_paths)
        logger.debug('Restored %s aggregate source fingerprints', len(restored))
        return restored
    except (TypeError, ValueError, RuntimeError):
        logger.debug('Could not restore aggregate source fingerprints', exc_info=True)
        return {}
