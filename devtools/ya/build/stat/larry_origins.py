# Classify Larry's final node origins consistently in the execution log,
# cache counters and public reports. A restore attempt alone is not a hit.
REMOTE_CACHE = frozenset(('yt_cache', 'bazel_cache'))
CACHE = REMOTE_CACHE | {'local_cache'}
