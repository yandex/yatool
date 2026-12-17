"""Portable transformations of saved Larry diagnostics."""

from typing import Any

_FIRST_NODE_FAILURE_FIELDS = ('stage', 'node', 'kind', 'exit_code', 'signal', 'command_index')


def sanitize_saved_report(report: dict[str, Any]) -> dict[str, Any]:
    result = dict(report)
    # Older saved reports can contain free-form node messages and command stderr.
    failure = result.pop('first_node_failure', None)
    if isinstance(failure, dict):
        result['first_node_failure'] = {key: failure[key] for key in _FIRST_NODE_FAILURE_FIELDS if key in failure}
    return result
