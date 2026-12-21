import base64
import collections
from concurrent.futures import ThreadPoolExecutor
import contextlib2
from contextlib import nullcontext
import copy
import logging
import devtools.ya.test.suite_storage.suites as suite_storage
import os
import re2
import six
import queue
import sys
import tempfile
import devtools.ya.test.const as test_consts
import traceback
import functools

import typing as tp  # noqa
from itertools import chain

import exts.fs
import exts.path2
import exts.asyncthread as core_async
import exts.timer
import exts.yjson as json
import exts.hashing as hashing
from exts.strtobool import strtobool
from library.python import unique_id
import app_config
import yalibrary.fetcher.tool_chain_fetcher as fetcher
import yalibrary.tools as tools
import devtools.ya.core.yarg
import devtools.ya.core.report
import devtools.ya.core.event_handling
from devtools.ya.core.imprint import imprint
from devtools.ya.core import stage_tracer
import devtools.ya.test.const as tconst
import devtools.ya.test.dartfile

import yalibrary.platform_matcher as pm
import yalibrary.graph.commands as graph_cmd
import yalibrary.graph.const as graph_const
import yalibrary.graph.node as graph_node
from yalibrary.toolscache import toolscache_version
import yalibrary.debug_store
from yalibrary.monitoring import YaMonEvent

import devtools.ya.build.makelist as bml
from devtools.ya.build.result_renaming import rename_conflicting_results
import devtools.ya.build.node_checks as node_checks
from devtools.ya.build import configuration
from devtools.ya.build.configuration import (
    ConfigurationKind as _GraphKind,
    should_run_tests as _should_run_tests,
)
import devtools.ya.build.gen_plan as gen_plan
import devtools.ya.build.ymake2 as ymake2
import devtools.ya.build.graph_description as graph_descr
from devtools.ya.build.ymake2.consts import YmakeEvents
import devtools.ya.build.genconf as bg
from devtools.ya.build.build_graph_cache import target_tc as bg_cache_target_tc
from devtools.ya.build.evlog.progress import get_print_status_func
import devtools.ya.build.ccgraph as ccgraph
from devtools.ya.test.common import set_python_pattern

if tp.TYPE_CHECKING:
    from devtools.ya.test.test_types.common import AbstractTestSuite


import devtools.libs.yaplatform.python.platform_map as platform_map

try:
    import yalibrary.build_graph_cache as bg_cache
except ImportError:

    class Mock:
        def configure_build_graph_cache_dir(*args, **kwargs):
            return None

        def archive_cache_dir(*args, **kwargs):
            return None

        def BuildGraphCacheCLFromArc(*args, **kwargs):
            return None

    bg_cache = Mock()


ALLOWED_EXTRA_RESOURCES = {
    'JDK': 'java',
    'JDK10': 'java10',
    'MAVEN': 'mvn',
    'ERRORPRONE': 'error_prone',
    'JSTYLERUNNER': 'jstyle_runner',
    'KYTHE': 'kythe',
    'KYTHETOPROTO': 'kythe_to_proto',
    'UBERJAR': 'uber_jar',
    'UBERJAR_10': 'uber_jar10',
    'SCRIPTGEN': 'scriptgen',
    'PYTHON3': 'python3',
    'GDB': 'gdb',
    'DLV': 'dlv',
    'YTEXEC': 'ytexec',
    'KTLINT': 'ktlint',
    'KTLINT_OLD': 'ktlint_old',
}

GRAPH_STAT_VERSION = 1
EVENTS_WITH_PROGRESS = YmakeEvents.DEFAULT.value + YmakeEvents.PROGRESS.value + YmakeEvents.TOOLS.value


logger = logging.getLogger(__name__)
stager = stage_tracer.get_tracer("graph")


class GraphBuildError(Exception):
    retriable = False


class GraphMergeError(Exception):
    retriable = False


class _OptimizableGraph(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.resource_pattern = re2.compile(r'\$\((.*?)\)')
        self.actual_resources_patterns = {'VCS'}

    def filter_graph_resources(self, resources, list_of_commands):
        for string in list_of_commands:
            matches = self.resource_pattern.findall(string)
            if matches:
                self.actual_resources_patterns.update(matches)

        result = [r for r in resources if r['pattern'] in self.actual_resources_patterns]

        return result

    def optimize_resources(self):
        reduce_graph_resources_stage = stager.start('reduce_graph_resources')
        try:
            resources = self['conf']['resources']
            commands = ccgraph.collect_resource_commands(self.get('graph', []))

            if resources:
                filtered_resources = self.filter_graph_resources(resources, commands)
                self['conf']['resources'] = filtered_resources
        except Exception as err:
            logger.error(err, exc_info=True)
        finally:
            reduce_graph_resources_stage.finish()


def union_inputs(inputs1, inputs2):
    inputs1.update(inputs2)
    return inputs1


def _iter_cmds(args):
    if 'cmd_args' in args and args['cmd_args']:
        res = {}

        for x in (
            'cmd_args',
            'cwd',
            'env',
            'stdout',
        ):
            if x in args:
                res[x] = args[x]

        if res:
            yield res

    if 'cmds' in args:
        yield from args['cmds']


def _merge_nodes(x, y):
    ret = {
        'uid': x['uid'],
        'deps': y['deps'],
        'inputs': y['inputs'],
        'outputs': x['outputs'] + y['outputs'],
        'cmds': list(_iter_cmds(y)) + list(_iter_cmds(x)),
    }

    for k in ('cache', 'target_properties', 'platform', 'platform_id', 'priority', 'kv'):
        if k in x:
            ret[k] = x[k]

    ret['tags'] = [y.get('kv', {}).get('p', 'unknown').lower()] + x.get('tags', []) + y.get('tags', [])

    return ret


def _optimize_graph(graph):
    by_uid = {}

    for x in graph['graph']:
        by_uid[x['uid']] = x

    r_deps = collections.defaultdict(list)

    for uid, node in by_uid.items():
        for d in node['deps']:
            r_deps[d].append(uid)

    def iter_nodes():
        visited = set()

        def visit(x):
            uid = x['uid']

            if uid not in visited:
                visited.add(uid)

                while len(x['deps']) == 1 and len(r_deps[x['deps'][0]]) == 1:
                    x = _merge_nodes(x, by_uid[x['deps'][0]])

                yield x

                for dep in x['deps']:
                    yield from visit(by_uid[dep])

        for n in graph['result']:
            yield from visit(by_uid[n])

    return {
        'inputs': graph.get('inputs', {}),
        'result': graph['result'],
        'graph': list(iter_nodes()),
        'conf': graph['conf'],
    }


def _add_modules_to_results(graph):
    results = set(graph['result'])
    for node in graph['graph']:
        if node_checks.is_module(node):
            results.add(node['uid'])
    graph['result'] = list(results)
    return graph


def _set_share_for_results(graph):
    results = set(graph['result'])
    for node in graph['graph']:
        if node['uid'] in results:
            node['share'] = True
    return graph


def _add_json_prefix(graph, tests, prefix):
    old_to_new_uids = {}
    for node in graph['graph']:
        old_to_new_uids[node['uid']] = prefix + node['uid']

    _substitute_uids(graph, tests, old_to_new_uids)


def _gen_rename_nodes(graph: graph_descr.DictGraph, host_tool_resolver: "_HostToolResolver", uid_map, src_dir):
    return rename_conflicting_results(graph, host_tool_resolver.resolve('python3', 'YMAKE_PYTHON3')['pattern'], uid_map)


def _iter_extra_resources(g):
    if node_checks.is_empty_graph(g):
        return

    seen = set()

    for n in g['graph']:
        for k in n.get('kv', {}):
            if k.startswith('needs_resource'):
                k = k[len('needs_resource') :]
                if k in ALLOWED_EXTRA_RESOURCES and k not in seen:
                    seen.add(k)
                    yield k, ALLOWED_EXTRA_RESOURCES[k]


def _naive_merge(g1: graph_descr.DictGraph | None, g2: graph_descr.DictGraph | None) -> graph_descr.DictGraph:
    assert g1 is not None or g2 is not None

    if node_checks.is_empty_graph(g1):
        return g2

    if node_checks.is_empty_graph(g2):
        return g1

    g1: graph_descr.DictGraph
    g2: graph_descr.DictGraph

    conf1 = g1.get('conf', {}).copy()
    conf2 = g2.get('conf', {})

    conf1['resources'] = conf1.get('resources', []) + conf2.get('resources', [])

    return {
        'conf': conf1,
        'graph': g1['graph'] + g2['graph'],
        'result': g1['result'] + g2['result'],
        'inputs': _union_inputs_from_graphs(g1, g2),
    }


def _union_inputs_from_graphs(g1, g2):
    return union_inputs(g1.get('inputs', {}), g2.get('inputs', {}))


def _add_resources(resources, to):
    to_resources = to.get('conf', {}).get('resources', [])
    patterns = {r['pattern'] for r in to_resources}
    for r in resources:
        if r['pattern'] not in patterns:
            to_resources.append(r)
    to.setdefault('conf', {})['resources'] = to_resources
    return to


def strip_graph(
    graph: graph_descr.DictGraph, result: tp.Sequence[graph_descr.GraphNodeUid] | None = None
) -> graph_descr.DictGraph:
    result = result or graph['result']
    original_nodes = graph['graph']
    nodes = _strip_unused_nodes(original_nodes, result)
    if isinstance(original_nodes, ccgraph.NodeListView):
        nodes = original_nodes.with_nodes(nodes)

    conf = graph.get('conf', {}).copy()
    conf['resources'] = _filter_duplicate_resources(conf.get('resources', []))

    return {'conf': conf, 'inputs': graph.get('inputs', {}), 'result': list(set(result)), 'graph': nodes}


def _strip_unused_nodes(
    graph_nodes: list[graph_descr.GraphNode], result: tp.Sequence[graph_descr.GraphNodeUid]
) -> list[graph_descr.GraphNode]:
    by_uid = {n['uid']: n for n in graph_nodes}
    result_nodes: list[graph_descr.GraphNode] = []

    def visit(uid):
        node = by_uid.pop(uid, None)
        if node is not None:
            result_nodes.append(node)
            for dep in node['deps']:
                visit(dep)  # noqa: F821

    for uid in result:
        visit(uid)

    # Break the recursive closure so the graph does not wait for cyclic GC.
    # Pyflakes checks the recursive call after processing this deletion.
    del visit
    logger.debug('stripped %d, left %d nodes', len(graph_nodes) - len(result_nodes), len(result_nodes))

    return result_nodes


def _filter_duplicate_resources(resources):
    v = set()
    result = []
    for x in resources:
        if x['pattern'] not in v:
            v.add(x['pattern'])
            result.append(x)
    return result


class GraphMalformedException(Exception):
    pass


_TargetGraphsResult = collections.namedtuple("TargetGraphsResult", ["pic", "no_pic", "target_tc"])

# class _TargetGraphsResult(tp.NamedTuple):
#     pic


# _MergeTargetGraphResult = collections.namedtuple("_MergeTargetGraphResult", ["graph", "test_bundle", "make_files"])
class _MergeTargetGraphResult(tp.NamedTuple):
    graph: ccgraph.Graph | graph_descr.DictGraph
    test_bundle: tp.Any
    make_files: tp.Any


# _GenGraphResult = collections.namedtuple("_GenGraphResult", ["graph", "tc_tests", "java_darts", "make_files_map"])


class _GenGraphResult(tp.NamedTuple):
    graph: ccgraph.Graph
    tc_tests: list["AbstractTestSuite"]
    java_darts: list
    make_files_map: list


def _get_node_out_names_map(node):
    KV_PRE = 'ext_out_name_for_'
    return {k[len(KV_PRE) :]: v for k, v in node.get('kv').items() if k.startswith(KV_PRE)}


def _apply_out_names_map(mapping, name):
    dirname, basename = os.path.split(name)
    new_name = mapping.get(basename)
    if new_name:
        return os.path.join(dirname, new_name), True
    else:
        return name, False


def filter_nodes_by_output(graph, flt, warn=False, host=None, any_match=False):
    found = False

    for node in graph.get('graph'):
        mapping = _get_node_out_names_map(node)
        has_match = False
        has_mismatch = False
        has_renaming = False
        if host is not None:
            if host != node.get('host_platform', False):
                continue
        for out_name in node.get('outputs'):
            new_out_name, renamed = _apply_out_names_map(mapping, out_name)
            if new_out_name.endswith(flt):
                has_match = True
            elif not any_match:
                has_mismatch = True
            has_renaming = has_renaming or renamed
        if has_match:
            found = True
            full_match = not has_mismatch and not has_renaming
            yield node, full_match

    if warn and not found:
        logger.warning('No nodes found for output: {}'.format(flt))


def _resolve_tool_resid(tool, res_dir):
    formula = tool['formula']
    host_info = tool['platform']['host']
    platform = host_info['os'].lower()
    arch = host_info['arch'].lower()

    if tool['name'] == 'msvc2013':
        platform = 'win32'

    if tool['name'].startswith('msvc2015'):  # Dancing on the crutches...
        platform = 'win32'

    if tool['name'] == 'gcc49' and platform == 'cygwin':  # XXX: resource platform should be multiple
        platform = 'win32'

    try:
        platform = pm.canonize_platform(platform)
    except pm.PlatformNotSupportedException:
        if platform == 'freebsd':
            platform = 'freebsd9'
        else:
            raise

    if arch != 'x86_64':
        platform = platform + '-' + arch

    return fetcher.resolve_resource_id(res_dir, tool['name'], tool['bottle_name'], formula, platform)


def _resolve_tool(tool: tools.ToolInfo, res_dir) -> graph_descr.GraphConfResourceConcreteInfo:
    if tool['params'].get('use_bundle', False):
        formula = fetcher.get_formula_value(tool['formula'])
        return platform_map.graph_json_from_resource_json(tool['params']['match_root'], json.dumps(formula))
    else:
        return {
            'resource': str(_resolve_tool_resid(tool, res_dir)),
            'pattern': tool['params']['match_root'],
            'name': tool.get('name', 'nameless tool'),
        }


def _split_gcc_node(n):
    pp = n.copy()
    cc = n.copy()

    cmd_args = n['cmd_args']
    common_args = cmd_args[7:]

    out = cmd_args[5]  # noqa
    inp = cmd_args[6]
    exe = cmd_args[2]

    cpp_out = os.path.dirname(inp).replace('SOURCE_ROOT', 'BUILD_ROOT') + '/pp_' + os.path.basename(inp)

    cpp_cmd = [exe, '-E', inp] + common_args

    pp['kv'] = pp['kv'].copy()
    pp['kv']['p'] = 'PP'
    pp['cmd_args'] = cpp_cmd
    pp['outputs'] = [cpp_out]
    pp['stdout'] = cpp_out
    pp['uid'] += '_pp'

    ccc_cmd = cmd_args[:6] + [cpp_out] + common_args

    filtered_cmds = []
    for x in ccc_cmd:
        if not (x.startswith('-D') or x.startswith('-I')):
            filtered_cmds.append(x)

    cc['cmd_args'] = filtered_cmds
    cc['inputs'] = [cpp_out]
    cc['deps'] = [pp['uid']]

    yield pp
    yield cc


def _split_gcc(g):
    for n in g:
        if n.get('kv', {}).get('p', '') == 'CC':
            yield from _split_gcc_node(n)
        else:
            yield n


def _substitute_uids(graph, tests, replaces, propagate=False):
    timer = exts.timer.Timer('substitude_uids')

    if propagate:
        nodes = {}

        for n in graph['graph']:
            nodes[n['uid']] = n

        seen = {}

        def traverse(uid):
            if uid in seen:
                return seen[uid]

            deps = nodes[uid].get('deps', ())
            affected = uid in replaces

            if affected:
                newdeps = deps[:]
            else:
                newdeps = None

            for i, x in enumerate(deps):
                if traverse(x):
                    affected = True
                    # materialize new deps only in case of processing affected node
                    if newdeps is None:
                        newdeps = deps[:]
                    newdeps[i] = replaces[x]

            if affected:
                if uid not in replaces:
                    if tconst.UID_PREFIX_DELIMITER in uid:
                        prefix = uid[: uid.rfind(tconst.UID_PREFIX_DELIMITER) + 1]
                    else:
                        prefix = ''
                    replaces[uid] = prefix + hashing.md5_value(" ".join([uid] + newdeps))
                nodes[uid]['deps'] = newdeps

            seen[uid] = affected
            return affected

        for x in graph['result']:
            traverse(x)

        for x in replaces:
            n = nodes[x]
            n['uid'] = replaces[x]

        timer.show_step("propagation")
    else:
        for node in graph['graph']:
            if node['uid'] in replaces:
                node['uid'] = replaces[node['uid']]
            node['deps'] = [replaces.get(dep_uid, dep_uid) for dep_uid in node['deps']]

    graph['result'] = [replaces.get(res_uid, res_uid) for res_uid in graph['result']]
    if 'context' in graph['conf'] and 'sandbox_run_test_result_uids' in graph['conf']['context']:
        graph['conf']['context']['sandbox_run_test_result_uids'] = [
            replaces.get(res_uid, res_uid) for res_uid in graph['conf']['context']['sandbox_run_test_result_uids']
        ]

    _substitute_test_uids(tests, replaces)

    timer.show_step('substitude_uids')


def _substitute_test_uids(tests, replaces):
    for test in tests:
        test.uid = replaces.get(test.uid, test.uid)
        test._result_uids = [replaces.get(dep_uid, dep_uid) for dep_uid in test._result_uids]
        test._output_uids = [replaces.get(dep_uid, dep_uid) for dep_uid in test._output_uids]
        prepare_uids = getattr(test, '_test_prepare_uids', None)
        if prepare_uids is not None:
            test._test_prepare_uids = {replaces.get(uid, uid) for uid in prepare_uids}
        test.dep_uids = [replaces.get(dep_uid, dep_uid) for dep_uid in test.dep_uids]
        test.change_build_dep_uids(replaces)


def _add_requirements(node, reqs):
    if not reqs:
        return False
    if 'requirements' not in node:
        node['requirements'] = {}
    requirements = node['requirements']
    modified = False
    for req, value in reqs.items():
        if req not in requirements:
            requirements[req] = value
            modified = True
    return modified


def _inject_default_requirements(graph, tests, reqs):
    old_to_new_uids = {}
    for node in graph['graph']:
        is_modified = _add_requirements(node, reqs)
        if is_modified:
            old_to_new_uids[node['uid']] = hashing.md5_value(str([sorted(node['requirements'].items()), node['uid']]))

    logger.debug('Updated requirements for %d nodes', len(old_to_new_uids))
    if old_to_new_uids:
        _substitute_uids(graph, tests, old_to_new_uids)


def _propagate_cache_false_from_kv(graph):
    for n in graph['graph']:
        if n.get('kv', {}).get('disable_cache'):
            n['cache'] = False


# This function removes all common tags (tags which present in all nodes)
# and assign the only tag "tool" to the host (tool) nodes.
# The former is to reduce length of a runner progress report (runner adds all tags to a report line)
# and the latter is somehow used in distbuild.
#
# TODO: do the common tag removing in the runner before start (not in graph generating like this).
# TODO: assign tool tag in _build_tools().
def _strip_tags(nodes):
    by_tag = collections.defaultdict(int)
    node_count = 0

    for node in nodes:
        if node_checks.is_host_platform(node):
            node['tags'] = ['tool']
        else:
            node_count += 1
            tags = node.get('tags')
            if tags:
                for t in tags:
                    by_tag[t] += 1

    bad_tags = frozenset(k for k, v in by_tag.items() if v == node_count)
    if bad_tags:
        for node in nodes:
            if not node_checks.is_host_platform(node):
                tags = node.get('tags')
                if tags:
                    node['tags'] = [tag for tag in tags if tag not in bad_tags]

    return nodes


# See build_graph_and_tests::iter_target_flags
def _remap_graph(graph, mapper):
    for node in graph.get('graph', []):
        node['uid'] = mapper(node['uid'])
        for i, dep_uid in enumerate(node.get('deps', [])):
            node['deps'][i] = mapper(dep_uid)
    for i, result_uid in enumerate(graph['result']):
        graph['result'][i] = mapper(result_uid)


def _transform_nodes_uids(graph, transformer):
    nodes_map, rehash_map = {}, {}
    for node in graph.get('graph', []):
        rehash_map[node['uid']] = transformer(node)
        nodes_map[node['uid']] = node

    dfs_map = {}

    def _dfs(uid):
        if dfs_map.get(uid, False) is None:
            raise Exception('Cycle detected in graph')
        if uid not in dfs_map:
            dfs_map[uid] = None
            new_uid = rehash_map[uid]
            for dep_uid in (_dfs(dep) for dep in sorted(nodes_map[uid].get('deps', []))):
                new_uid = hashing.fast_hash(new_uid + dep_uid)
            dfs_map[uid] = new_uid
        return dfs_map[uid]

    for uid in graph.get('result', []):
        _dfs(uid)
    return _remap_graph(graph, lambda x: dfs_map.get(x, x))


def _transformer_for_pgo(pgo_hash):
    def _transform_node(node):
        for cmd in node.get('cmds', []):
            for cmd_arg in cmd.get('cmd_args', []):
                if '$(PGO_PATH)' in cmd_arg:
                    return hashing.fast_hash(node['uid'] + pgo_hash)
        return node['uid']

    return _transform_node


def _add_pgo_profile_resource(graph, pgo_path):
    graph['conf']['resources'].append(
        {
            'name': 'pgo_profile',
            'pattern': 'PGO_PATH',
            'resource': 'file:' + pgo_path,
        },
    )
    return hashing.fast_filehash(os.path.abspath(pgo_path))


def _gen_filter_node(node: graph_descr.GraphNode, flt, python_binary_path: str) -> graph_descr.GraphNode:
    mapping = _get_node_out_names_map(node)

    inputs = []
    cmds = []
    outputs = []
    for inp in node.get('outputs'):
        outp, renamed = _apply_out_names_map(mapping, inp)
        if not outp.endswith(flt):
            continue
        inputs.append(inp)
        if renamed:
            cmd = {
                'cmd_args': [
                    python_binary_path,
                    '$(SOURCE_ROOT)/build/scripts/fs_tools.py',
                    'link_or_copy',
                    inp,
                    outp,
                ]
            }
            cmds.append(cmd)
        outputs.append(outp)

    uid = 'output_filter:' + hashing.md5_value(str([node['uid'], flt]))

    return {
        'uid': uid,
        'deps': [node['uid']],
        'inputs': inputs,
        'outputs': outputs,
        'priority': 0,
        'cmds': cmds,
        'kv': node.get('kv', {}),
        'cwd': '$(BUILD_ROOT)',
        'env': {},
        'cache': True,
        'type': 2,
    }


def _mining_python3_from_graph_and_options(graph: graph_descr.DictGraph, opts):
    # Try extract grom graph
    try:
        pattern = next(
            r['pattern']
            for r in graph.get('conf', {}).get('resources', {})
            if r.get('pattern', '').startswith('YMAKE_PYTHON3-')
        )
        return "$({})/bin/python3".format(pattern), False
    except StopIteration:
        # This may occur when the graph is not present or the Python3 resource is not available.
        # In this case, python3 will be added using HostToolResolver. See the code below.
        pass

    # Then try extract from host resolver
    try:
        host = getattr(opts, 'host_platform', None)
        if host:
            host = bg.mine_platform_name(host)
        if not host:
            host = bg.host_platform_name()
        res_dir = devtools.ya.core.config.tool_root(toolscache_version(opts))
        parsed_host_p = pm.parse_platform(host)
        host_tool_resolver = _HostToolResolver(parsed_host_p, res_dir)
        return host_tool_resolver.resolve('python3', 'YMAKE_PYTHON3'), True
    except Exception as err:
        msg = 'We cannot find a Python 3 resource for the host platform. '
        msg += 'Use the system Python 3 binary as fallback. '
        msg += 'Original exception error: ' + str(err)
        logger.warn(msg, exc_info=True)

    # Well, use system
    return "python3", False


def finalize_graph(graph: graph_descr.DictGraph, opts):
    if opts.add_result or opts.add_host_result or opts.add_binaries_to_results:
        assert 'result' in graph

        python_binary_path = None

        def iter_filter_nodes(filters, host=False):
            nonlocal python_binary_path
            promoted_renamed = set()
            result_uids = set(graph['result'])
            for flt in filters:
                for node, full_match in filter_nodes_by_output(
                    graph, flt, warn=False, host=host, any_match=opts.all_outputs_to_result
                ):
                    if node.get('uid') in result_uids:
                        continue
                    if full_match:
                        yield node, False
                    else:
                        if python_binary_path is None:
                            resolved_py3, should_add_resource = _mining_python3_from_graph_and_options(graph, opts)
                            if should_add_resource:
                                graph['conf']['resources'].append(resolved_py3)
                                python_binary_path = "$({})/bin/python3".format(resolved_py3['pattern'])
                            else:
                                python_binary_path = resolved_py3
                        yield _gen_filter_node(node, flt, python_binary_path), True
                        # A renamed-output wrapper has no self_uid and cannot be uploaded.
                        # Promote the underlying node only for a real output-name mapping;
                        # a non-full suffix match alone is insufficient.
                        uid = node.get('uid')
                        if (
                            not host
                            and opts.promote_renamed_result_deps
                            and node.get('self_uid')
                            and uid not in promoted_renamed
                        ):
                            out_names_map = _get_node_out_names_map(node)
                            for out in node.get('outputs') or ():
                                renamed_out, renamed = _apply_out_names_map(out_names_map, out)
                                if renamed and renamed_out.endswith(flt):
                                    promoted_renamed.add(uid)
                                    yield node, False
                                    break

        if opts.replace_result:
            graph['result'] = []

        # Add binary targets (bin/so) to results
        if opts.add_binaries_to_results:
            results = set(graph['result'])
            for node in graph['graph']:
                target_props = node.get('target_properties', {})
                if target_props.get('module_type') in ('bin', 'so'):
                    results.add(node['uid'])
            graph['result'] = list(results)

        for node, need_to_add in chain(
            list(iter_filter_nodes(opts.add_result, host=False)),
            list(iter_filter_nodes(opts.add_host_result, host=True)),
        ):
            if need_to_add:
                graph.get('graph').append(node)
            graph.get('result').append(node.get('uid'))

        if opts.replace_result:
            graph = strip_graph(graph)

    if opts.upload_to_remote_store and opts.download_artifacts and 'result' in graph:
        graph_result = set(graph['result'])  # TODO YA-316
        for node in graph['graph']:
            if node.get('uid') in graph_result:
                node['upload'] = True

    return graph


def _load_stat(graph_stat_path):
    load_graph_stat_stage = stager.start("load_graph_stat")

    try:
        with open(graph_stat_path) as f:
            return json.load(f)
    except Exception as e:
        logger.exception("Can not load statistics: %r", e)
        try:
            devtools.ya.core.report.telemetry.report(
                devtools.ya.core.report.ReportTypes.WTF_ERRORS, {"graph.load_stat": traceback.format_exc()}
            )
        except Exception as ee:
            logger.exception("Can not report error: %r", ee)
    finally:
        load_graph_stat_stage.finish()


def _add_stat_to_graph(graph, stat, path_filters=None):
    add_stat_to_graph_stage = stager.start("add_stat_to_graph")

    stat_version = (stat or {}).get("version")
    if stat_version != GRAPH_STAT_VERSION:
        logger.error(
            "Unable to load graph statistics: Graph statistics version %s, expected version is %s",
            stat_version,
            GRAPH_STAT_VERSION,
        )
        add_stat_to_graph_stage.finish()
        return

    path_filters = ["$(BUILD_ROOT)/{}".format(pf) for pf in (path_filters or [])]

    min_reqs_errors = 0
    for node in graph["graph"]:
        try:
            if not _node_matches_filter(node, path_filters):
                continue

            node_stat = stat["by_stats_uid"].get(node["stats_uid"])
            if node.get("kv") and node.get("kv").get("p"):
                node_stat = node_stat or stat["by_node_type"].get(node["kv"]["p"], {}).get(
                    _get_full_platform_name(node.get('platform'), node.get('tags'))
                )
            if node_stat and "skip" not in node_stat:
                node["min_reqs"] = node_stat
                _update_graph_execution_cost(node_stat, graph["conf"]["execution_cost"])

        except Exception as e:
            _handle_error("Can not apply statistics: %r", e)
            node["min_reqs_error"] = 1
            min_reqs_errors += 1

    graph["conf"]["min_reqs_errors"] = min_reqs_errors

    add_stat_to_graph_stage.finish()


def _get_full_platform_name(platform, tags):
    return "-".join([platform or ""] + sorted(tags or []))


def _handle_error(*msg):
    logger.exception(*msg)
    try:
        devtools.ya.core.report.telemetry.report(
            devtools.ya.core.report.ReportTypes.WTF_ERRORS, {"graph.add_stat_to_graph": traceback.format_exc()}
        )
    except Exception as e:
        logger.exception("Can not report error: %r", e)


def _node_matches_filter(n, path_filters):
    if not path_filters:
        return True

    for o in n["outputs"]:
        for path_filter in path_filters:
            if o.startswith(path_filter):
                return True

    return False


def _update_graph_execution_cost(stat, cost_info):
    from devtools.libs.parse_number.python import parse_number as pn

    cpu = cost_info.get("cpu", 0)
    try:
        # parse_human_readable_number does not expect concrete unit to be specified, only its' prefix needed.
        # but duration is in format 123.45ms, so we trim "s" standing for "seconds"
        cost_info["cpu"] = cpu + pn.parse_human_readable_number(stat["cpu"]) * (
            pn.parse_human_readable_number(stat["duration"][:-1]) if "duration" in stat else 0
        )
    except Exception as e:
        _handle_error("Can not get execution cost for node stat %s: %r", stat, e)
        cost_info["evaluation_errors"] = cost_info.get("evaluation_errors", 0) + 1


def _prepare_local_change_list_generator(opts):
    if not getattr(opts, "build_graph_cache_force_local_cl", False):
        return None

    try:
        import app_ctx
    except ImportError:
        return None

    if app_ctx.vcs_type != 'arc':
        return None

    if bg_cache:
        evlog = getattr(app_ctx, "evlog", None)
        store = getattr(app_ctx, "changelist_store", None)
        return bg_cache.BuildGraphCacheCLFromArc(evlog, opts, store=store)


class _AsyncContext:
    __slots__ = ('_future', '_done')

    def __init__(self, future):
        self._future = future
        self._done = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_details):
        if self._done:
            return False

        res = core_async.wrap(self._future)
        logger.debug("Running future at __exit__: %s, unwinding %s", str(res)[:200], exc_details)
        self._done = True

        return False

    def __call__(self):
        try:
            return self._future()
        finally:
            self._done = True


class _ToolTargetsQueue:
    def __init__(self):
        self._queue = queue.Queue()
        self._sources_ids = {}
        self.__app_ctx = sys.modules.get("app_ctx")
        self._logger = logging.getLogger(self.__class__.__name__)

    def add_source(self, func, debug_id):
        source_id = len(self._sources_ids)
        self._sources_ids[source_id] = debug_id

        def _putter(val, async_result=None):
            self._queue.put((source_id, val, async_result))

        def _wrapper(*args, **kwargs):
            async_result = core_async.wrap(func, *args, **kwargs)
            #  Notify getter about thread termination (normal or with error)
            _putter(None, async_result)
            return core_async.unwrap(async_result)

        return _wrapper, _putter

    def done(self):
        return not self._sources_ids

    def get(self):
        targets = set()
        while self._sources_ids:
            source_id, res, async_result = self._interruptable_queue_get()
            # Receives either res or async_result
            assert bool(res is None) != bool(async_result is None)
            if res is not None:
                assert source_id in self._sources_ids, "Unknown or already received source_id={}".format(source_id)
                self._logger.debug(
                    "Source_id={} ({}). Tool targets: {}".format(source_id, self._sources_ids[source_id], res)
                )
                targets |= res
                del self._sources_ids[source_id]
            elif async_result is not None and source_id in self._sources_ids:
                core_async.unwrap(async_result)  # does nothing or raises thread error
                raise RuntimeError("Thread has terminated before tool targets sending")
        return targets

    def _interruptable_queue_get(self):
        if not self.__app_ctx:
            return self._queue.get()
        while True:
            try:
                return self._queue.get(timeout=1)
            except queue.Empty:
                self.__app_ctx.state.check_cancel_state()


class _ToolEventsQueueServerMode(_ToolTargetsQueue):
    def __init__(self, marker):
        super().__init__()
        self.marker = marker
        self.__bypasses_received = 0
        self.__finals_received = set()

    def done(self):
        return self._queue.qsize() == 0 and len(self.__finals_received) == len(self._sources_ids)

    def add_source(self, func, debug_id):
        _wrapper, _putter = super().add_source(func, debug_id)
        self._logger.debug(
            'Added %s reporter %s. %d reporters remains',
            self.marker,
            debug_id,
            len(self._sources_ids) - len(self.__finals_received),
        )

        def __putter(val, async_result=None):
            if self.done():
                self._logger.warn(
                    'source_id=%d reports %s related event after queue is done.\nEvent:\n\t%s',
                    debug_id,
                    self.marker,
                    repr(val),
                )
            _putter(val, async_result)

        return _wrapper, __putter

    def get(self):
        source_id, res, async_result = self._interruptable_queue_get()
        assert bool(res is None) != bool(async_result is None)
        if res is not None:
            assert source_id in self._sources_ids, "Unknown source_id={}".format(source_id)
            typename = res["_typename"]
            if typename == "NEvent.TAllForeignPlatformsReported":
                self.__finals_received.add(source_id)
                self._logger.debug(
                    "%s finished reporting %s. %d reporters remains",
                    self._sources_ids[source_id],
                    self.marker,
                    len(self._sources_ids) - len(self.__finals_received),
                )
                if len(self.__finals_received) < len(self._sources_ids):
                    res = {}  # report AllForeignPlatformsReported only for last source (prone to races though)
            elif typename == "NEvent.TBypassConfigure":
                bypass_disabled = res["Enabled"] is False
                if self.__bypasses_received == len(self._sources_ids):
                    res = {}  # skip others if we already had False
                elif bypass_disabled:
                    self.__bypasses_received = len(self._sources_ids)
                else:
                    self.__bypasses_received += 1
                    if self.__bypasses_received < len(self._sources_ids):
                        res = {}  # report BypassConfigure only for last source when all was True
                self._logger.debug(
                    "%s bypass status %s for %s. %d bypass reporters remains",
                    self._sources_ids[source_id],
                    'Disabled' if bypass_disabled else 'Enabled',
                    self.marker,
                    len(self._sources_ids) - self.__bypasses_received,
                )
        elif async_result is not None:
            if source_id in self.__finals_received:
                res = {}
            else:
                try:
                    core_async.unwrap(async_result)  # does nothing or raises thread error
                except Exception:
                    # The thread is terminated with an error and hasn't sent TAllForeignPlatformsReported.
                    # So we must count thread termination as a final event too.
                    self.__finals_received.add(source_id)
                    self._logger.debug(
                        "%s %s reporting is terminated. %d tool reporters remains",
                        self._sources_ids[source_id],
                        self.marker,
                        len(self._sources_ids) - len(self.__finals_received),
                    )
                else:
                    # The thread is terminated w/o errors but hasn't sent TAllForeignPlatformsReported.
                    # This should not happen, let's tell the user about that.
                    raise RuntimeError("Thread has terminated before sending TAllForeignPlatformsReported")
        return res


def should_use_internal_servermode(opts):
    return opts.ymake_internal_servermode


def should_use_servermode_for_tools(opts):
    return opts.ymake_tool_servermode


def create_tool_event_queue(opts):
    if should_use_internal_servermode(opts):
        # it's enough for disabling external queues and listeners
        return None
    elif should_use_servermode_for_tools(opts):
        return _ToolEventsQueueServerMode('tools')
    else:
        return _ToolTargetsQueue()


def should_use_servermode_for_pic(opts):
    return opts.ymake_pic_servermode


class _ForeignEventListener:
    TOOL_PLATFORM = 0
    PIC_PLATFORM = 1

    def __init__(self, ev_listener, queue_putter):
        self.__prev_ev_listener = ev_listener
        self._queue_putter = queue_putter
        self.__done = False

    def _process_target_event(self, _):
        pass

    def _process_final_event(self, _):
        pass

    def __call__(self, event):
        typename = event["_typename"]
        if typename == "NEvent.TForeignPlatformTarget":
            if self.__done:
                logger.warning("NEvent.TForeignPlatformTarget event comes after NEvent.TAllForeignPlatformsReported")
            else:
                self._process_target_event(event)
        elif typename == "NEvent.TAllForeignPlatformsReported":
            if self.__done:
                logger.warning("Duplicate NEvent.TAllForeignPlatformsReported event")
            else:
                self._process_final_event(event)
                self.__done = True
        self.__prev_ev_listener(event)


class _ToolEventListener(_ForeignEventListener):
    def __init__(self, ev_listener, queue_putter):
        super().__init__(ev_listener, queue_putter)
        self.__tool_targets = set()

    def _process_target_event(self, event):
        if event["Reachable"] == 1 and event["Platform"] == self.TOOL_PLATFORM:
            self.__tool_targets.add(event["Dir"])

    def _process_final_event(self, _):
        self._queue_putter(self.__tool_targets)


class _ForeignEventListenerServerMode(_ForeignEventListener):
    def __init__(self, ev_listener, queue_putter):
        super().__init__(ev_listener, queue_putter)

    def _process_target_event(self, event):
        self._queue_putter(event)

    def _process_final_event(self, event):
        self._queue_putter(event)

    def _process_bypass_event(self, event):
        self._queue_putter(event)

    def __call__(self, event):
        super().__call__(event)
        if event["_typename"] == "NEvent.TBypassConfigure":
            self._process_bypass_event(event)


class _ToolEventListenerServerMode(_ForeignEventListenerServerMode):
    def __init__(self, ev_listener, queue_putter):
        super().__init__(ev_listener, queue_putter)

    def _process_target_event(self, event):
        if event["Platform"] == self.TOOL_PLATFORM:
            super()._process_target_event(event)


def create_tool_event_listener(opts, *args):
    if should_use_servermode_for_tools(opts):
        return _ToolEventListenerServerMode(*args)
    else:
        return _ToolEventListener(*args)


class _PicEventListenerServerMode(_ForeignEventListenerServerMode):
    def __init__(self, ev_listener, queue_putter):
        super().__init__(ev_listener, queue_putter)

    def _process_target_event(self, event):
        if event["Platform"] == self.PIC_PLATFORM:
            super()._process_target_event(event)


def build_graph_and_tests(opts, check, event_queue=None, display=None, *, recover_test_dart_errors: bool = False):
    if event_queue is None:
        try:
            import app_ctx

            event_queue = app_ctx.event_queue
        except ImportError:
            event_queue = devtools.ya.core.event_handling.EventQueue()

    with contextlib2.ExitStack() as exit_stack:
        try:
            return _build_graph_and_tests(
                opts=opts,
                check=check,
                event_queue=event_queue,
                exit_stack=exit_stack,
                display=display,
                recover_test_dart_errors=recover_test_dart_errors,
            )
        except AssertionError:
            ex_type, ex_val, ex_bt = sys.exc_info()
            raise GraphBuildError("{} from {} exception".format(ex_val, ex_type)).with_traceback(ex_bt)


def _static_analysis_strip_deps(plan, suites):
    from devtools.ya.test.test_node.semantic import strip_dependencies

    strip_dependencies(plan, suites)


def _shorten_debug_id(debug_id, limit=64):
    if len(debug_id) <= limit:
        return debug_id
    # Aligns length to the nearest separator ("-")
    delim_pos = debug_id.rfind("-", 0, limit + 1)
    if delim_pos < 0 or delim_pos == limit:
        return debug_id[:limit]
    else:
        return debug_id[:delim_pos]


class _ConfErrorReporter:
    def __init__(self, ev_listener):
        self.__ev_listener = ev_listener

    def __call__(self, msg, path, sub='YaConf'):
        event = {
            'Message': msg,
            'Mod': 'bad',
            'Sub': sub,
            'Type': 'Error',
            'Where': path,
            '_typename': 'NEvent.TDisplayMessage',
        }
        self.__ev_listener(event)


class _GraphMaker(configuration.ConfigurationPreparation):
    def __init__(
        self,
        opts,
        ymake_bin,
        real_ymake_bin,
        src_dir,
        bld_dir,
        res_dir,
        event_queue,
        test_target_platforms,
        check,
        exit_stack,
        print_status,
        cl_generator,
        *,
        test_dart_error_reporter: _ConfErrorReporter | None = None,
    ):
        super().__init__(
            opts=opts,
            source_root=src_dir,
            conf_dir=os.path.join(bld_dir, 'conf'),
            ymake_identity=ymake_bin,
            changelist_generator=cl_generator,
        )
        # In multiconfig mode, each task simply adds its options to a common list
        # and then waits for one multiconfig ymake to process all configurations at once.
        # For the large ymake to run at all, we first need to collect options from all configurations,
        # so we should not limit threads here.
        # We're safe to set high limit since threads are spawned lazily and reused if able.
        max_workers = 1000 if opts.ymake_multiconfig else getattr(opts, 'ya_threads')
        self._platform_threadpool = ThreadPoolExecutor(max_workers=max_workers)
        self._real_ymake_bin = real_ymake_bin
        self._res_dir = res_dir
        self._event_queue = event_queue
        self._test_dart_error_reporter = test_dart_error_reporter
        self._test_target_platforms = test_target_platforms
        self._check = check
        self._exit_stack = exit_stack
        self._print_status = print_status
        self.ymakes_scheduled = 0
        self.cmdline_generation_error = None

    def disable_changelist(self):
        self._allow_changelist = False

    def make_graphs(
        self,
        target_tc,
        abs_targets=None,
        graph_kind=_GraphKind.TARGET,
        debug_id=None,
        enabled_events=YmakeEvents.DEFAULT.value,
        extra_conf=None,
        tool_targets_queue=None,
        ymake_opts=None,
    ):
        is_global_tools = graph_kind == _GraphKind.GLOBAL_TOOLS

        flags = configuration.configuration_base_flags(self._opts, graph_kind)

        platform_name_override = None
        if node_checks.is_tools_tc(target_tc):
            platform_name_override = "TOOLS"
        elif is_global_tools:
            platform_name_override = "GTOOLS"

        cache_dir = bg_cache_target_tc.compute_cache_base_dir(
            self._opts,
            target_tc,
            platform_name_override=platform_name_override,
        )

        self._print_status("Configuring dependencies for platform {}".format(self._make_debug_id(debug_id, None)))

        variants = configuration.configuration_variants(self._opts, target_tc, flags, graph_kind)
        to_build_pic = 'pic' in variants
        to_build_no_pic = 'nopic' in variants

        if to_build_pic and not to_build_no_pic:
            logger.debug('Configuring only PIC for %s', self._make_debug_id(debug_id, None))
        elif to_build_no_pic and not to_build_pic:
            logger.debug('Configuring only non-PIC for %s', self._make_debug_id(debug_id, None))

        assert to_build_pic or to_build_no_pic

        pic_only = to_build_pic and not to_build_no_pic
        platform_id = self._make_debug_id(debug_id, None)
        pic = None
        no_pic = None
        pic_queue = None
        # The order of async tasks here is crucial when pic runs in servermode:
        # nopic MUST be scheduled before pic in case when both are presented.
        # This guarantees no deadlocks when there are more tasks than threads.
        if to_build_no_pic:
            no_pic_func = self._build_no_pic
            no_pic_tool_queue_putter = None
            no_pic_queue_putter = None
            if tool_targets_queue:
                no_pic_func, no_pic_tool_queue_putter = tool_targets_queue.add_source(
                    no_pic_func, self._make_debug_id(debug_id, 'nopic')
                )

            ymake_opts_nopic = dict(
                ymake_opts or {},
                order=self.ymakes_scheduled,
            )
            self.ymakes_scheduled += 1

            nopic_servermode_opts = dict(
                transition_source='nopic',
                report_pic_nopic=to_build_pic,
            )
            if should_use_internal_servermode(self._opts):
                ymake_opts_nopic.update(
                    configuration.internal_transition_options(graph_kind, 'nopic', platform_id, variants)
                )
            elif to_build_pic and should_use_servermode_for_pic(self._opts):
                pic_queue = _ToolEventsQueueServerMode('pic')
                no_pic_func, no_pic_queue_putter = pic_queue.add_source(
                    no_pic_func, self._make_debug_id(debug_id, 'nopic')
                )

                ymake_opts_nopic.update(**nopic_servermode_opts)

            def gen_no_pic():
                try:
                    return no_pic_func(
                        flags,
                        target_tc,
                        abs_targets,
                        debug_id=debug_id,
                        enabled_events=enabled_events,
                        extra_conf=extra_conf,
                        cache_dir=cache_dir,
                        change_list=self._opts.build_graph_cache_cl,
                        no_caches_on_retry=self._opts.no_caches_on_retry,
                        no_ymake_retry=self._opts.no_ymake_retry,
                        tool_targets_queue_putter=no_pic_tool_queue_putter,
                        pic_queue_putter=no_pic_queue_putter,
                        ymake_opts=ymake_opts_nopic,
                    )
                except Exception as e:
                    # this is merely a workaround to stop multiconfig if there is an error in ymake command generation
                    self.cmdline_generation_error = str(e)
                    raise

            no_pic = self._exit_stack.enter_context(_AsyncContext(self._platform_threadpool.submit(gen_no_pic).result))

        # The order of async tasks here is crucial when pic runs in servermode:
        # nopic MUST be scheduled before pic in case when both are presented.
        # This guarantees no deadlocks when there are more tasks than threads.
        if to_build_pic:
            pic_func = self._build_pic
            pic_queue_putter = None
            if tool_targets_queue:
                pic_func, pic_queue_putter = tool_targets_queue.add_source(
                    pic_func, self._make_debug_id(debug_id, 'pic')
                )

            ymake_opts_pic = dict(
                ymake_opts or {},
                order=self.ymakes_scheduled,
            )
            self.ymakes_scheduled += 1

            pic_servermode_opts = dict(
                targets_from_evlog=True,
                source_root=self._opts.arc_root,
                transition_source='pic',
                dont_check_transitive_requirements=True,  # FIXME YMAKE-1612: fix transitive checks in servermode and remove this flag
            )

            abs_targets_pic = abs_targets
            if should_use_internal_servermode(self._opts):
                ymake_opts_pic.update(
                    configuration.internal_transition_options(graph_kind, 'pic', platform_id, variants)
                )
                if graph_kind == _GraphKind.TARGET and to_build_no_pic:
                    ymake_opts_pic['source_root'] = self._opts.arc_root
                    abs_targets_pic = []
            elif pic_queue is not None:

                def stdin_line_provider():
                    # This is a workaround. TShellCommand pulls stdin anytime the child process tries to write to any of std{out,err}.
                    # So we must not block here if we know there wont be any new events in the queue.
                    # Returning an empty string effectively closes the stream.
                    # TODO: we should throw an exception here instead to make the user responsible of closing the stream.
                    if pic_queue.done():
                        return ''
                    return json.dumps(pic_queue.get()) + '\n'

                ymake_opts_pic.update(stdin_line_provider=stdin_line_provider, **pic_servermode_opts)
                abs_targets_pic = []

            def gen_pic():
                try:
                    return pic_func(
                        flags,
                        target_tc,
                        abs_targets_pic,
                        debug_id=debug_id,
                        enabled_events=enabled_events,
                        extra_conf=extra_conf,
                        cache_dir=cache_dir,
                        change_list=self._opts.build_graph_cache_cl,
                        no_caches_on_retry=self._opts.no_caches_on_retry,
                        no_ymake_retry=self._opts.no_ymake_retry,
                        tool_targets_queue_putter=pic_queue_putter,
                        ymake_opts=ymake_opts_pic,
                        pic_only=pic_only,
                    )
                except Exception as e:
                    # this is merely a workaround to stop multiconfig if there is an error in ymake command generation
                    self.cmdline_generation_error = str(e)
                    raise

            pic = self._exit_stack.enter_context(_AsyncContext(self._platform_threadpool.submit(gen_pic).result))

        # For compatibility with merge_graph() and all other similar code
        # Will be removed somewhen
        if pic is None:
            pic = no_pic
        elif no_pic is None:
            no_pic = pic

        return _TargetGraphsResult(pic, no_pic, target_tc)

    def _build_pic(
        self,
        flags,
        target_tc,
        abs_targets,
        debug_id=None,
        enabled_events=YmakeEvents.DEFAULT.value,
        cache_dir=None,
        change_list=None,
        extra_conf=None,
        no_caches_on_retry=False,
        no_ymake_retry=False,
        tool_targets_queue_putter=None,
        ymake_opts=None,
        pic_only=False,
    ):
        return self._prepare_graph(
            flags,
            target_tc,
            'pic',
            abs_targets,
            debug_id=self._make_debug_id(debug_id, 'pic'),
            enabled_events=enabled_events,
            cache_dir=cache_dir,
            change_list=change_list,
            extra_conf=extra_conf,
            no_caches_on_retry=no_caches_on_retry,
            no_ymake_retry=no_ymake_retry,
            tool_targets_queue_putter=tool_targets_queue_putter,
            ymake_opts=ymake_opts,
            pic_only=pic_only,
        )

    def _build_no_pic(
        self,
        flags,
        target_tc,
        abs_targets,
        debug_id=None,
        enabled_events=YmakeEvents.DEFAULT.value,
        cache_dir=None,
        change_list=None,
        extra_conf=None,
        no_caches_on_retry=False,
        no_ymake_retry=False,
        tool_targets_queue_putter=None,
        pic_queue_putter=None,
        ymake_opts=None,
    ):
        flags = configuration.variant_flags(flags, 'nopic')
        return self._prepare_graph(
            flags,
            target_tc,
            None,
            abs_targets,
            debug_id=self._make_debug_id(debug_id, 'nopic'),
            enabled_events=enabled_events,
            cache_dir=cache_dir,
            change_list=change_list,
            extra_conf=extra_conf,
            no_caches_on_retry=no_caches_on_retry,
            no_ymake_retry=no_ymake_retry,
            tool_targets_queue_putter=tool_targets_queue_putter,
            pic_queue_putter=pic_queue_putter,
            ymake_opts=ymake_opts,
        )

    def _prepare_graph(
        self,
        flags,
        target_tc,
        extra_tag,
        abs_targets,
        debug_id=None,
        enabled_events=YmakeEvents.DEFAULT.value,
        cache_dir=None,
        change_list=None,
        extra_conf=None,
        no_caches_on_retry=False,
        no_ymake_retry=False,
        tool_targets_queue_putter=None,
        pic_queue_putter=None,
        ymake_opts=None,
        pic_only=False,
    ):
        cache_subdir = None
        if cache_dir:
            cache_subdir = cache_dir if extra_tag is None else os.path.join(cache_dir, extra_tag)
            exts.fs.ensure_dir(cache_subdir)
        metadata = configuration.configuration_metadata(self._opts, target_tc, flags, extra_tag, pic_only)
        with stager.scope("gen-graph-{}".format(_shorten_debug_id(debug_id))):
            result = self._gen_graph(
                flags,
                target_tc,
                abs_targets,
                debug_id=debug_id,
                enabled_events=enabled_events,
                extra_conf=extra_conf,
                cache_dir=cache_subdir,
                change_list=change_list,
                no_caches_on_retry=no_caches_on_retry,
                no_ymake_retry=no_ymake_retry,
                tool_targets_queue_putter=tool_targets_queue_putter,
                pic_queue_putter=pic_queue_putter,
                ymake_opts=ymake_opts,
            )
        result.graph.set_tags(metadata['tags'])
        result.graph.set_platform(metadata['platform'])
        if 'platform_id' in metadata:
            result.graph.set_platform_id(metadata['platform_id'])
        return result

    def _gen_graph(
        self,
        flags,
        tc,
        abs_targets,
        debug_id=None,
        enabled_events=YmakeEvents.DEFAULT.value,
        cache_dir=None,
        change_list=None,
        extra_conf=None,
        no_caches_on_retry=False,
        no_ymake_retry=False,
        tool_targets_queue_putter=None,
        pic_queue_putter=None,
        ymake_opts=None,
    ) -> _GenGraphResult:
        flags = copy.deepcopy(flags)
        tc_tests = []
        should_run_tc_tests = _should_run_tests(self._opts, tc)

        tmp_dir = tempfile.mkdtemp(prefix='gen_graph.')

        test_dart_path = None
        if should_run_tc_tests:
            test_dart_path = os.path.join(tmp_dir, 'test.dart')

        java_dart_path = None
        if flags.get('YA_IDE_IDEA', 'no') == 'yes':
            java_dart_path = os.path.join(tmp_dir, 'java.dart')
        make_files_dart_path = os.path.join(tmp_dir, 'makefiles.dart')

        current_ev_listener = self._event_queue
        if tool_targets_queue_putter is not None:
            current_ev_listener = create_tool_event_listener(self._opts, self._event_queue, tool_targets_queue_putter)
            enabled_events += YmakeEvents.TOOLS.value
        if pic_queue_putter is not None:
            current_ev_listener = _PicEventListenerServerMode(current_ev_listener, pic_queue_putter)

        with stager.scope("gen-graph-gen-opts-{}".format(_shorten_debug_id(debug_id))):
            ymake_opts = dict(
                self.prepare(
                    flags,
                    tc,
                    test_dart_path,
                    java_dart_path,
                    make_files_dart_path,
                    current_ev_listener,
                    abs_targets,
                    debug_id=debug_id,
                    enabled_events=enabled_events,
                    extra_conf=extra_conf,
                    cache_dir=cache_dir,
                    change_list=change_list,
                    no_caches_on_retry=no_caches_on_retry,
                    no_ymake_retry=no_ymake_retry,
                ),
                **(ymake_opts or {}),
            )

        # return res, tc_tests, java_darts, make_files_map
        with stager.scope("gen-graph-json-{}".format(_shorten_debug_id(debug_id))):
            graph = self._gen_graph_json(ymake_opts, purpose=debug_id)

        if not bg.is_system(tc) and not bg.is_local(tc):
            tc_tool = _resolve_tool(tc, self._res_dir)
            graph.add_resource(tc_tool)

        if not graph.size():
            return _GenGraphResult(graph=graph, tc_tests=tc_tests, java_darts=[], make_files_map=[])

        if should_run_tc_tests:
            with stager.scope("gen-tests-{}".format(_shorten_debug_id(debug_id))):
                with open(test_dart_path) as dart:
                    tc_tests = self._gen_tests(dart.read(), tc)

        java_darts = []

        import devtools.ya.test.dartfile as td

        if java_dart_path is not None:
            with open(java_dart_path) as dart:
                for dart in td.parse_dart(dart.read().split('\n')):
                    java_dart_info = json.loads(base64.b64decode(dart['JAVA_DART']))
                    java_dart_info['_GLOBAL_RESOURCES_'] = []
                    for k, v in dart.items():
                        if k.endswith('_RESOURCE_GLOBAL'):
                            java_dart_info['_GLOBAL_RESOURCES_'].append([k, v])

                    peerdirs = java_dart_info.get('PEERDIR', '')
                    # FIXME(sidorovaa): remove isinstance check after plugins update (DEVTOOLS-5704)
                    if isinstance(peerdirs, str):
                        java_dart_info['PEERDIR'] = list(filter(bool, peerdirs.split(' ')))
                    java_darts.append(java_dart_info)

        with open(make_files_dart_path) as dart:
            make_files_map = bml.parse_make_files_dart(dart)

        if should_run_tc_tests:
            from devtools.ya.test.explore import configure_platform_runners

            configure_platform_runners(tc_tests, tc)

        return _GenGraphResult(graph=graph, tc_tests=tc_tests, java_darts=java_darts, make_files_map=make_files_map)

    def _gen_tests(self, dart, tc):
        import devtools.ya.test.explore as te

        timer = exts.timer.Timer('gen_tests')

        target_platform_descriptor = _get_target_platform_descriptor(tc, self._opts)
        if self._opts.test_diff:
            tests = te.generate_diff_tests(self._opts, target_platform_descriptor)
        else:
            multi_target_platform_run = len(self._test_target_platforms) > 1
            with_wine = None
            if self._needs_wine64_for_tests([tc]):
                with_wine = 'wine64'
            tests = te.generate_tests_by_dart(
                dart_content=dart,
                target_platform_descriptor=target_platform_descriptor,
                multi_target_platform_run=multi_target_platform_run,
                opts=self._opts,
                with_wine=with_wine,
                report_configure_error=self._test_dart_error_reporter,
            )
        logger.debug("Found %d tests", len(tests))
        timer.show_step('generate tests')
        return tests

    @staticmethod
    def _make_debug_id(text, ispic):
        assert text
        assert '-{ispic}' in text
        if ispic is None:
            return text.replace('-{ispic}', '')
        return text.format(ispic=ispic)

    def _gen_graph_json(self, ymake_opts, purpose) -> ccgraph.Graph:
        if self._heater:
            purpose = (purpose or '') + 'heater'
            diag_key = 'build-graph-cache-heater'
        else:
            diag_key = 'ymake-dump-graph'
        ymake_res, _ = ymake2.ymake_gen_graph(
            grab_stderr=True,
            mode='dist',
            dump_graph='json',
            check=self._check,
            _purpose=purpose,
            cpp=True,
            **ymake_opts,
        )
        if app_config.in_house:
            import yalibrary.diagnostics as diag

            if diag.is_active():
                logger.debug('Diag mode: additionally call dump graph.')
                dump_opts = ymake_opts.copy()
                dump_opts['debug_options'] = ['g'] + dump_opts.get('debug_options', [])
                dump, _ = ymake2.ymake_dump(grab_stderr=True, **dump_opts)
                diag.save(diag_key, graph=dump.stdout)

        try:
            with stager.scope('load-graph-from-json'):
                return ccgraph.Graph(ymake_output=ymake_res.stdout)
        except Exception as e:
            raise GraphMalformedException(str(e))

    @staticmethod
    def _needs_wine64_for_tests(test_target_platforms):
        return _needs_wine_for_tests(test_target_platforms, ('x86_64',))


def _build_graph_and_tests(
    opts, check, event_queue, exit_stack, display, *, recover_test_dart_errors: bool
):  # ?, True, devtools.ya.core.event_handling.event_queue.EventQueue, contextlib2.ExitStack, yalibrary.display.Display
    import devtools.ya.core.config

    build_graph_and_tests_stage = stager.start('build_graph_and_tests')

    cl_generator = _prepare_local_change_list_generator(opts)

    print_status = get_print_status_func(opts, display, logger)

    conf_error_reporter = _ConfErrorReporter(event_queue)

    if 'CC' in os.environ or 'CXX' in os.environ:
        logger.info(
            "Attention! CC and CXX env.vars are ignored: use --c(xx)-compiler/--target-platform-c(xx)-compiler options to specify user-defined compiler."
        )

    bld_dir = opts.bld_dir
    res_dir = devtools.ya.core.config.tool_root(toolscache_version(opts))
    src_dir = opts.arc_root

    vcs_info = exit_stack.enter_context(
        _AsyncContext(
            core_async.future(
                lambda: get_version_info(
                    src_dir,
                    bld_dir,
                    opts.vcs_file,
                    opts.flags,
                    custom_version=getattr(opts, 'custom_version', ''),
                    release_version=getattr(opts, 'release_version', ''),
                ),
                daemon=False,
            )
        )
    )

    host, host_tc, target_tcs = configuration.resolve_toolchains(
        opts, report_warning=display.emit_message if display is not None else None
    )
    parsed_host_p = pm.parse_platform(host)
    host_platform = parsed_host_p['os']
    test_target_platforms = [tpc for tpc in target_tcs if _should_run_tests(opts, tpc)]

    logger.debug('flags: %s', json.dumps(opts.flags, indent=4, sort_keys=True))
    logger.debug('host toolchain: %s', json.dumps(host_tc, indent=4, sort_keys=True))

    for tc in target_tcs:
        _validate_platform_id(tc, opts)
        logger.debug('target toolchain: %s', json.dumps(tc, indent=4, sort_keys=True))

    platforms_info = {
        'host': {
            'name': host_tc['name'],
            'platform': host_tc['platform'],
        },
        'targets': [
            {
                'name': target_tc['name'],
                'platform': target_tc['platform'],
            }
            for target_tc in target_tcs
        ],
    }
    devtools.ya.core.report.telemetry.report(devtools.ya.core.report.ReportTypes.PLATFORMS, platforms_info)
    yalibrary.debug_store.dump_debug['platforms'] = platforms_info

    timer = exts.timer.Timer(__name__)
    ymake_bin = opts.ymake_bin

    if ymake_bin:
        real_ymake_bin = ymake_bin
    else:
        # ensure gen_graph() will not fetch anything
        ymake_bin = '$(YMAKE)/ymake'
        real_ymake_bin = tools.tool('ymake')
        timer.show_step('fetch ymake')

    _enable_imprint_fs_cache(opts)

    graph_maker = _GraphMaker(
        opts=opts,
        ymake_bin=ymake_bin,
        real_ymake_bin=real_ymake_bin,
        src_dir=src_dir,
        bld_dir=bld_dir,
        res_dir=res_dir,
        event_queue=event_queue,
        test_target_platforms=test_target_platforms,
        check=check,
        exit_stack=exit_stack,
        print_status=print_status,
        cl_generator=cl_generator,
        test_dart_error_reporter=conf_error_reporter if recover_test_dart_errors else None,
    )

    host_tool_resolver = _HostToolResolver(parsed_host_p, res_dir)
    set_python_pattern(host_tool_resolver.resolve('python3', 'YMAKE_PYTHON3')['pattern'])

    graph_handles: list[_TargetGraphsResult] = []
    tool_targets_queue = create_tool_event_queue(opts)
    enabled_events = EVENTS_WITH_PROGRESS + YmakeEvents.PREFETCH.value if opts.prefetch else EVENTS_WITH_PROGRESS

    def cmdline_generation_error_fn():
        return graph_maker.cmdline_generation_error

    ymake_opts = {'multiconfig': opts.ymake_multiconfig, 'check_error_fn': cmdline_generation_error_fn}
    configure_cache_failure_detector = ymake2._make_multiconfig_configure_cache_failure_detector(
        opts.ymake_multiconfig,
        opts.fail_on_no_configure_cache,
    )
    if configure_cache_failure_detector is not None:
        ymake_opts['configure_cache_failure_detector'] = configure_cache_failure_detector
    for i, tc in enumerate(target_tcs, start=1):
        targets = []
        for target in tc.get('targets', []):
            targets.append(os.path.join(src_dir, target))
        if len(target_tcs) > 1:
            debug_id = 'target_tc%d-{ispic}-%s' % (i, _get_target_platform_descriptor(tc, opts))
        else:
            debug_id = _get_target_platform_descriptor(tc, opts) + '-{ispic}'
        target_graph = graph_maker.make_graphs(
            tc,
            targets or opts.abs_targets,
            debug_id=debug_id,
            extra_conf=opts.extra_conf,
            enabled_events=enabled_events,
            tool_targets_queue=tool_targets_queue,
            ymake_opts=ymake_opts,
        )
        graph_handles.append(target_graph)

    with stager.scope("get-tools"):
        graph_tools = _get_tools(
            tool_targets_queue,
            graph_maker,
            opts.arc_root,
            host_tc,
            opts,
            ymake_opts,
        )

    graph_maker.disable_changelist()

    any_tests = any([_should_run_tests(opts, tc) for tc in target_tcs])

    # Note: run merge_target_graphs() in parallel (in different threads) is unsafe because graph_tools is shared between target graphs.
    use_native_view = getattr(opts, 'native_graph_view', False)
    merged_target_graphs: list[_MergeTargetGraphResult] = []
    for num, target_graph in enumerate(graph_handles, start=1):
        try:
            graph = _merge_target_graphs(
                graph_maker,
                conf_error_reporter,
                opts,
                any_tests,
                graph_tools,
                target_graph,
                num,
                use_native_view=use_native_view,
            )
        except RuntimeError as e:
            raise GraphMergeError(e)
        merged_target_graphs.append(graph)

    with stager.scope('build-merged-graph'):
        graph, tests, stripped_tests, make_files = _build_merged_graph(
            host_tool_resolver,
            conf_error_reporter,
            opts,
            print_status,
            src_dir,
            any_tests,
            target_tcs,
            merged_target_graphs,
        )

    ctx = None
    if opts.flags.get('YA_IDE_IDEA') == 'yes':
        with stager.scope('ya-ide-idea'):
            graph, ctx = _prepare_for_ya_ide_idea(graph_maker, opts, event_queue, graph_handles[0], graph)

    with stager.scope('iter-extra-resources'):
        for pattern, name in _iter_extra_resources(graph):
            graph['conf']['resources'] = graph['conf'].get('resources', []) + [
                host_tool_resolver.resolve(name, pattern)
            ]

    timer.show_step('build and merge graphs')

    if opts.strip_packages_from_results:
        with stager.scope('strip_packages_from_results'):
            graph = _strip_graph_results(graph, node_checks.is_package, "package")

    if opts.strip_binary_from_results:
        with stager.scope('strip_binaries_from_results'):
            graph = _strip_graph_results(graph, node_checks.is_binary, "binary")

    with stager.scope('strip-graph'):
        graph = strip_graph(graph)
        timer.show_step('strip graph')

    if opts.gen_renamed_results:
        # TODO: this works incorrectly with tests outputs
        by_uid = {n['uid']: n for n in graph['graph']}
        graph = _gen_rename_nodes(graph, host_tool_resolver, by_uid, src_dir)
        timer.show_step('gen rename nodes')

    graph['result'] = list(sorted(set(graph['result'])))

    graph['conf']['resources'].extend(configuration.runtime_resources(host_tool_resolver))

    if not opts.ymake_bin:
        graph['conf']['resources'].append(host_tool_resolver.resolve('ymake', 'YMAKE'))

    graph['conf']['resources'].append(vcs_info())

    graph['conf'] |= {
        'keepon': opts.continue_on_fail,
        'cache': not opts.clear_build,
        'platform': host_platform.lower(),
        'graph_size': len(graph['graph']),
        'execution_cost': {'cpu': 0, 'evaluation_errors': 0},
        'min_reqs_errors': 0,
        'explicit_remote_store_upload': True,
    }

    if 0:
        graph['graph'] = list(_split_gcc(graph['graph']))

    if 0:
        graph = _optimize_graph(graph)

    if opts.yndexing:
        graph = _make_yndexing_graph(graph, opts, ymake_bin, host_tool_resolver)

    if opts.export_to_maven:
        graph = _add_global_pom(
            _clean_maven_deploy_from_run_java_program(graph),
            opts.arc_root,
            opts.rel_targets,
            opts.version,
            host_tool_resolver,
        )

    if opts.add_modules_to_results:
        graph = _add_modules_to_results(graph)

    json_prefix = opts.json_prefix

    if json_prefix:
        with stager.scope('change_uid_prefix'):
            _add_json_prefix(graph, tests, json_prefix)

    if opts.share_results:
        graph = _set_share_for_results(graph)

    if opts.default_node_requirements:
        with stager.scope('inject_default_requirements'):
            _inject_default_requirements(graph, tests, opts.default_node_requirements)

    _propagate_cache_false_from_kv(graph)

    timer.show_step('misc graph changes')
    # Temporary
    # Need to overclock
    if opts.pgo_path:
        pgo_hash = _add_pgo_profile_resource(graph, opts.pgo_path)
        _transform_nodes_uids(graph, _transformer_for_pgo(pgo_hash))

    with stager.scope("finalize-graph"):
        graph = finalize_graph(graph, opts)
    with stager.scope("imprint-store-and-stats"):
        imprint.store()
        imprint.stats()
    bg_cache.archive_cache_dir(opts)

    with stager.scope('inject_stats_and_static_uids'):
        gen_plan.inject_stats_and_static_uids(graph, opts.schedule_strategy is not None)

    with stager.scope("strip-tags"):
        graph['graph'] = _strip_tags(graph['graph'])
        timer.show_step('strip tags')

    if opts.graph_stat_path:
        stat = _load_stat(opts.graph_stat_path)

        nodes_stat_path_filters = opts.nodes_stat_path_filters.split(';') if opts.nodes_stat_path_filters else []
        _add_stat_to_graph(graph, stat, nodes_stat_path_filters)

    if opts.dump_graph_execution_cost:
        with open(opts.dump_graph_execution_cost, 'w') as f:
            f.write(json.dumps(graph['conf'].get('execution_cost', {})))

    graph = _OptimizableGraph(graph)
    graph.optimize_resources()
    # Temporary experimental option. TODO: remove when DISTBUILD-4438 is done.
    if getattr(opts, "force_build_root_cwd", None):
        logger.debug("Change cwd to $(BUILD_ROOT)")
        uid_map = {}
        for node in graph["graph"]:
            changed = False
            for cmd in node.get("cmds", ()):
                if "cwd" not in cmd:
                    changed = True
                    cmd["cwd"] = "$(BUILD_ROOT)"
            if changed:
                new_uid = node["uid"] + "-FBR"
                uid_map[node["uid"]] = new_uid
                node["uid"] = new_uid
        if uid_map:
            for node in graph["graph"]:
                node["deps"] = [uid_map.get(d, d) for d in node["deps"]]
            graph["result"] = [uid_map.get(r, r) for r in graph["result"]]

    if use_native_view:
        graph['graph'] = ccgraph.NodeListView(graph['graph'], threads=opts.ya_threads)

    with stager.scope('clean-intern-string-storage'):
        # A graph view can still need the native string pool during export.
        ccgraph.clean_intern_string_storage()

    build_graph_and_tests_stage.finish()

    return graph, tests, stripped_tests, ctx, make_files


def _enable_imprint_fs_cache(opts):
    if opts.cache_fs_read or opts.cache_fs_write:
        imprint_enable_fs_cache_stage = stager.start('imprint_enable_fs_cache')
        try:
            imprint.enable_fs(
                read=opts.cache_fs_read,
                write=opts.cache_fs_write,
                cache_source_path=bg_cache.configure_build_graph_cache_dir(opts),
                process_arcadia_clash=False,
                quiet=True,
                cache_aggregates=getattr(opts, 'cache_fs_aggregate', False),
            )

            imprint.use_change_list(opts.build_graph_cache_cl, quiet=True, trust=opts.build_graph_cache_trust_cl)
            logger.debug("imprint fs cache is enabled")
            YaMonEvent.send('EYaStats::ImprintFSCacheEnabled', True)
        except Exception:
            logger.exception("Something goes wrong while enabling fs cache / changelist")
            imprint.disable_fs()
        finally:
            imprint_enable_fs_cache_stage.finish()


# propagate some flags to all target platforms...


def _needs_wine_for_tests(test_target_platforms, archs=None):
    for test_target_platform in test_target_platforms:
        if (
            test_target_platform['platform']['host']['os'] == "LINUX"
            and test_target_platform['platform']['target']['os'] == "WIN"
        ):
            if not archs:
                return True
            if test_target_platform['platform']['target']['arch'] in archs:
                return True
    return False


def _validate_platform_id(tc, opts):
    if not tc.get('platform_id'):
        return
    try:
        gen_plan.prepare_tags(tc, {}, opts, validate_platform_id=True)
    except gen_plan.PlatformNameError as e:
        raise devtools.ya.core.yarg.ArgsBindingException(e)


# See build_graph_and_tests::iter_target_flags
def _get_target_platform_descriptor(target_tc, opts):
    tags, platform, platform_id = gen_plan.prepare_tags(target_tc, {}, opts)
    if platform_id:
        return platform_id
    return "-".join(tags) if tags else platform


def _add_global_pom(graph: graph_descr.DictGraph, arc_root, start_paths, ver, host_tool_resolver: "_HostToolResolver"):
    modules = [
        n['target_properties']['module_dir'] for n in graph['graph'] if n.get('kv', {}).get('mvn_export', 'no') == 'yes'
    ]
    if len(modules) == 0:
        return graph

    python3_pattern = host_tool_resolver.resolve('python3', 'YMAKE_PYTHON3')['pattern']
    inputs = [
        "build/scripts/fs_tools.py",
        "build/scripts/mkdir.py",
        "build/scripts/writer.py",
        "build/scripts/process_command_files.py",
    ]
    cmds = [
        [
            '$({})/bin/python3'.format(python3_pattern),
            '$(SOURCE_ROOT)/build/scripts/writer.py',
            '--file',
            '$(BUILD_ROOT)/modules_list.txt',
            '-m',
            '--ya-start-command-file',
        ]
        + [d for d in modules]
        + ['--ya-end-command-file'],
        [
            '$({})/bin/python3'.format(python3_pattern),
            '$(SOURCE_ROOT)/build/scripts/generate_pom.py',
            '--target',
            'ru.yandex:root-for-{}:{}'.format(
                '-'.join(root.strip('/').replace('/', '-') for root in start_paths),
                ver if ver is not None else '{vcs_revision}',
            ),
            '--pom-path',
            '$(BUILD_ROOT)/pom.xml',
            '--property',
            'arcadia.root=$(SOURCE_ROOT)',
            '--packaging',
            'pom',
            '--modules-path',
            '$(BUILD_ROOT)/modules_list.txt',
            '--vcs-info',
            '$(VCS)/vcs.json',
        ],
    ]

    node = graph_node.Node(
        path='',
        cmds=[graph_cmd.Cmd(cmd, None, []) for cmd in cmds],
        ins=[(os.path.join(graph_const.SOURCE_ROOT, f), graph_const.FILE) for f in inputs],
        outs=[(os.path.join(graph_const.BUILD_ROOT, 'pom.xml'), graph_const.FILE)],
        kv={'p': 'JV', 'pc': 'light-blue'},
    )
    node.calc_node_uid(arc_root)
    graph['graph'].append(node.to_serializable())
    graph['result'].append(node.uid)
    return graph


# TODO(YMAKE-216) remove this function when RUN_JAVA_PROGRAM node with its deps is taken from TOOL platform
def _clean_maven_deploy_from_run_java_program(graph):
    all_exported = {n['uid']: n for n in graph['graph'] if n.get('kv', {}).get('mvn_export', None) == 'yes'}

    reachable_exported = set()
    queue = collections.deque(res for res in graph['result'] if res in all_exported)
    reachable_exported.update(queue)
    while queue:
        uid = queue.popleft()
        deps = [
            dep for dep in all_exported[uid].get('deps', []) if dep in all_exported and dep not in reachable_exported
        ]
        reachable_exported.update(deps)
        queue.extend(deps)

    for uid, node in all_exported.items():
        if uid in reachable_exported:
            continue
        node['kv']['mvn_export'] = 'no'
        node['cmds'] = [cmd for cmd in node['cmds'] if not node_checks.is_maven_deploy(cmd)]
        logging.debug(
            'Disable maven export of TOOL only java module "{}" uid: {}'.format(
                node.get('target_properties', {}).get('module_dir', 'NOT A MODULE'), uid
            )
        )
    return graph


def _make_yndexing_graph(graph: graph_descr.DictGraph, opts, ymake_bin, host_tool_resolver: "_HostToolResolver"):
    py_yndexing = opts.py_yndexing
    py3_yndexing = opts.py3_yndexing

    graph['conf']['resources'].append(host_tool_resolver.resolve('ytyndexer', 'YTYNDEXER'))
    graph['conf']['resources'].extend(configuration.runtime_resources(host_tool_resolver))

    if opts.flags.get('YMAKE_YNDEXING', 'no') == 'yes':
        _gen_ymake_yndex_node(graph, opts, ymake_bin, host_tool_resolver)
    if py_yndexing:
        _gen_pyndex_nodes(graph, host_tool_resolver)  # TODO: Remove?
    if py3_yndexing:
        _gen_py3_yndexer_nodes(graph)

    yndexing_nodes = sorted([n for n in graph['graph'] if _find_yndex_file(n)], key=lambda z: z['outputs'])
    merging_nodes, alone_nodes = _gen_merge_nodes(yndexing_nodes)
    graph['result'] = [n['uid'] for n in merging_nodes + alone_nodes]
    graph['graph'].extend(merging_nodes)

    if opts.yt_cluster and opts.yt_root:
        uploading_nodes = [_gen_upload_node(opts, n) for n in merging_nodes + alone_nodes]
        graph['result'].extend([n['uid'] for n in uploading_nodes])
        graph['graph'].extend(uploading_nodes)

    for node in yndexing_nodes:
        node['timeout'] = 30 * 60

    graph = strip_graph(graph)

    return graph


def _gen_upload_node(opts, nd):
    yndex_file = _find_yndex_file(nd)
    output_file = yndex_file + '.yt'
    cmd = [
        '$(YTYNDEXER)/ytyndexer',
        'upload',
        '-y',
        '$(BUILD_ROOT)',
        '-r',
        opts.yt_root,
        '-c',
        opts.yt_cluster,
        '--dump-statistics',
        output_file,
    ]
    node_tag = 'yt_upload'
    opts_that_do_not_affect_uid = []
    if opts.yt_codenav_extra_opts is not None:
        yt_codenav_extra_opts = list(filter(None, opts.yt_codenav_extra_opts.split(' ')))
        if yt_codenav_extra_opts != ['no']:
            # Note: it is assumed that the upload options do not affect the uid
            opts_that_do_not_affect_uid.extend(yt_codenav_extra_opts)
        if '--use-yt-dynamic-tables' in yt_codenav_extra_opts:
            node_tag = 'yt_upload_dynamic'
    uid = 'yy-upload-{}'.format(hashing.md5_value(nd['uid'] + '##' + ' '.join(cmd)))
    cmd.extend(opts_that_do_not_affect_uid)
    if not opts.yt_readonly:
        cmd += ['-u', uid]
    node = {
        'cmds': [{'cmd_args': cmd}],
        'kv': {'p': 'YU', 'pc': 'magenta'},
        'outputs': [output_file],
        'inputs': [yndex_file],
        'deps': [nd['uid']],
        'tag': node_tag,
        'cache': nd.get('cache', True),
        'backup': True,
        'requirements': {'network': 'full'},
        'secrets': ['YT_YNDEXER_YT_TOKEN'],
        'timeout': 60 * 60,
        'uid': uid,
        'type': 2,
    }

    if opts.default_node_requirements:
        _add_requirements(node, opts.default_node_requirements)

    return node


def _gen_merge_node(nodes):
    deps = [n['uid'] for n in nodes]
    output_file = '$(BUILD_ROOT)/{}.ydx.pb2'.format(hashing.md5_value(' '.join(deps)))
    cmd = ['$(YTYNDEXER)/ytyndexer', 'merge', '-y', '$(BUILD_ROOT)', '-t', output_file]
    uid = 'yy-merge-{}'.format(hashing.md5_value(' '.join(deps) + '#' + ' '.join(cmd)))
    return {
        'cmds': [{'cmd_args': cmd}],
        'kv': {'p': 'YM', 'pc': 'magenta'},
        'outputs': [output_file],
        'timeout': 40 * 60,
        'inputs': [],
        'deps': deps,
        'uid': uid,
        'type': 2,
    }


def _gen_ymake_yndex_node(graph, opts, ymake_bin, host_tool_resolver: "_HostToolResolver"):
    tc = bg.gen_host_tc(getattr(opts, 'c_compiler', None), getattr(opts, 'cxx_compiler', None))
    tc_params = six.ensure_str(base64.b64encode(six.ensure_binary(json.dumps(tc, sort_keys=True))))
    conf_flags = []
    for f in ('RECURSE_PARTITIONS_COUNT', 'RECURSE_PARTITION_INDEX'):
        val = opts.flags.get(f)
        if val is not None:
            conf_flags += ['-D', '{}={}'.format(f, val)]

    ymakeyndexer_cmd = None
    if ymakeyndexer_override := opts.flags.get('TOOL_YMAKEYNDEXER'):
        ymakeyndexer_cmd = ymakeyndexer_override
    else:
        resource_json = host_tool_resolver.resolve('ymakeyndexer', 'YMAKEYNDEXER')
        graph['conf']['resources'].append(resource_json)
        ymakeyndexer_cmd = '$({})/ymakeyndexer'.format(resource_json['pattern'])

    python3_pattern = host_tool_resolver.resolve('python3', 'YMAKE_PYTHON3')['pattern']
    cmds = [
        {
            'cmd_args': [
                "$({})/bin/python3".format(python3_pattern),
                '$(SOURCE_ROOT)/build/ymake_conf.py',
                '$(SOURCE_ROOT)',
                'nobuild',
                'no',
                '--toolchain-params',
                tc_params,
            ]
            + conf_flags,
            'stdout': '$(BUILD_ROOT)/ymake.conf',
        },
        {
            'cmd_args': [
                ymake_bin,
                '-B',
                '$(BUILD_ROOT)',
                '-y',
                '$(SOURCE_ROOT)/build/plugins',
                '-y',
                '$(SOURCE_ROOT)/build/internal/plugins',
                '-c',
                '$(BUILD_ROOT)/ymake.conf',
                '-Y',
                '$(BUILD_ROOT)/ymake.ydx.json',
            ]
            + [os.path.join('$(SOURCE_ROOT)', rel_target) for rel_target in opts.rel_targets]
        },
        {
            'cmd_args': [
                ymakeyndexer_cmd,
                '-i',
                '$(BUILD_ROOT)/ymake.ydx.json',
                '-o',
                '$(BUILD_ROOT)/ymake.ydx.pb2',
            ]
        },
    ]

    uid: graph_descr.GraphNodeUid = 'yy-yndex-{}'.format(unique_id.gen16())
    yndexing_node = {
        'cmds': cmds,
        'kv': {'p': 'YY', 'pc': 'magenta'},
        'outputs': ['$(BUILD_ROOT)/ymake.ydx.pb2'],
        'timeout': 60 * 60,
        'inputs': ['$(SOURCE_ROOT)/build/ymake_conf.py'],
        'deps': [],
        'uid': uid,
        'type': 2,
        'cache': False,
    }

    graph['graph'].extend([yndexing_node])


def _gen_pyndex_nodes(graph: graph_descr.DictGraph, host_tool_resolver: "_HostToolResolver", num_partitions: int = 10):
    python3_pattern = host_tool_resolver.resolve('python3', 'YMAKE_PYTHON3')['pattern']
    yndexer_script = '$(SOURCE_ROOT)/build/scripts/python_yndexer.py'
    pyxref = next(
        os.path.join('$(' + r['pattern'] + ')', 'pyxref')
        for r in graph['conf']['resources']
        if r['pattern'].startswith('PYNDEXER-')
    )

    pyndex_nodes = []
    for node in graph['graph']:
        target = node.get('kv', {}).get('pyndex')
        if not target:
            continue
        for part_id in range(num_partitions):
            ydx_output = "{}.{}.ydx.pb2".format(target, part_id)
            cmd = [
                "$({})/bin/python3".format(python3_pattern),
                yndexer_script,
                pyxref,
                '1500',
                ydx_output,
                target,
                str(num_partitions),
                str(part_id),
            ]
            deps = [node['uid']]
            uid = 'yy-pyndex-{}'.format(hashing.md5_value(' '.join(deps) + '#' + ' '.join(cmd)))
            part_node = {
                'cmds': [{'cmd_args': cmd}],
                'kv': {'p': 'YPY', 'pc': 'magenta'},
                'outputs': [ydx_output],
                'timeout': 15 * 60,
                'inputs': [yndexer_script, target],
                'deps': deps,
                'uid': uid,
                'type': 2,
            }
            pyndex_nodes.append(part_node)
    graph['graph'].extend(pyndex_nodes)


def _gen_py3_yndexer_nodes(graph):
    py3_indexer = next(
        os.path.join('$(' + r['pattern'] + ')', 'py3yndexer')
        for r in graph['conf']['resources']
        if r['pattern'].startswith('PY3YNDEXER-')
    )

    pyndex_nodes = []
    for node in graph['graph']:
        target = node.get('kv', {}).get('py3yndex')

        if not target:
            continue

        ydx_output = "{}.ydx.pb2".format(target)

        cmd = [
            py3_indexer,
            "--yndex-file",
            ydx_output,
            "--program-file",
            target,
        ]

        deps = [node['uid']]
        uid = 'yy-py3yndex-{}'.format(hashing.md5_value(' '.join(deps) + '#' + ' '.join(cmd)))
        node = {
            'cmds': [{'cmd_args': cmd}],
            'kv': {'p': 'YPY3', 'pc': 'magenta'},
            'outputs': [ydx_output],
            'timeout': 15 * 60,
            'inputs': [target],
            'deps': deps,
            'uid': uid,
            'type': 2,
        }
        pyndex_nodes.append(node)

    graph['graph'].extend(pyndex_nodes)


def _find_yndex_file(node):
    files = list([o for o in node['outputs'] if o.endswith('.ydx.pb2')])
    return files[0] if files else None


def _gen_merge_nodes(nodes):
    alone_nodes = []
    merging_nodes = []
    nodes_by_dir = collections.defaultdict(list)

    for node in nodes:
        yndex_file = _find_yndex_file(node)
        if yndex_file:
            nodes_by_dir[os.path.dirname(yndex_file)].append(node)

    for deps in nodes_by_dir.values():
        if len(deps) == 1:
            alone_nodes.append(deps[0])
        else:
            merging_nodes.append(_gen_merge_node(deps))
    return merging_nodes, alone_nodes


def _get_tools(tool_targets_queue, graph_maker: _GraphMaker, arc_root, host_tc, opts, ymake_opts):
    if should_use_internal_servermode(opts):
        kwargs = {
            'abs_targets': [],
            'ymake_opts': {
                'targets_from_evlog': True,
                'source_root': arc_root,
                **ymake_opts,
            },
        }
    elif should_use_servermode_for_tools(opts):

        def stdin_line_provider():
            # This is a workaround. TShellCommand pulls stdin anytime the child process tries to write to any of std{out,err}.
            # So we must not block here if we know there wont be any new events in the queue.
            # Returning an empty string effectively closes the stream.
            # TODO: we should throw an exception here instead to make the user responsible of closing the stream.
            if tool_targets_queue.done():
                return ''
            return json.dumps(tool_targets_queue.get()) + '\n'

        kwargs = {
            'abs_targets': [],
            'ymake_opts': {
                'targets_from_evlog': True,
                'source_root': arc_root,
                'stdin_line_provider': stdin_line_provider,
                **ymake_opts,
            },
        }
    else:
        with stager.scope("waiting-tool-targets"):
            tools_targets = tool_targets_queue.get()
        abs_targets = [os.path.join(arc_root, tt) for tt in tools_targets]

        if not abs_targets:
            logger.debug("Empty tool targets list")
            return ccgraph.get_empty_graph()

        kwargs = {
            'abs_targets': abs_targets,
            'ymake_opts': ymake_opts,
        }

    with stager.scope('build-tool-graphs'):
        tg = graph_maker.make_graphs(
            host_tc,
            graph_kind=_GraphKind.TOOLS,
            debug_id='tools-{ispic}',
            enabled_events=EVENTS_WITH_PROGRESS,
            extra_conf=opts.extra_conf,
            **kwargs,
        )
        if opts.ymake_multiconfig:
            ymake2.run_ymake_scheduled(
                graph_maker.ymakes_scheduled, opts.ya_threads, lambda: graph_maker.cmdline_generation_error
            )
        graph_tools = tg.pic().graph

    graph_tools.add_host_mark(strtobool(host_tc['flags'].get('SANDBOXING', "no")))
    graph_tools.add_tool_deps()

    hid = getattr(opts, 'host_platform_id', None)
    if hid:
        graph_tools.set_platform_id(hid)

    return graph_tools


class _HostToolResolver:
    def __init__(self, parsed_host_p, res_dir):
        self._host_tool = self.generate_host_platform_str(parsed_host_p)
        self._res_dir = res_dir

    @staticmethod
    def generate_host_platform_str(parsed_host_p):
        host_tool = parsed_host_p.copy()
        host_tool['toolchain'] = 'default'
        return pm.stringize_platform(host_tool)

    @functools.cache
    def resolve(self, name: str, pattern: str) -> graph_descr.GraphConfResourceInfo:
        tc = tools.resolve_tool(name, self._host_tool, self._host_tool)
        tc['params'] = {'match_root': pattern}
        return _resolve_tool(tc, self._res_dir)


def _resolve_test_tools(graph_maker, toolchain, debug_id, opts):
    from devtools.ya.test.util.tools import get_test_resource_requirements

    targets, resources = get_test_resource_requirements(opts)

    if _needs_wine_for_tests([toolchain]):
        targets += [os.path.join('build', 'platform', 'wine')]
        resources += [
            tconst.WINE_TOOL,
            tconst.WINE32_TOOL,
        ]

    return _resolve_global_tools(graph_maker, toolchain, opts, targets, resources, debug_id)


def _resolve_test_tool_only(graph_maker, toolchain, debug_id, opts):
    targets = [os.path.join('build', 'platform', 'test_tool')]
    resources = [tconst.TEST_TOOL_HOST]
    return _resolve_global_tools(graph_maker, toolchain, opts, targets, resources, debug_id)


def _resolve_global_tools(graph_maker, toolchain, opts, targets, resources, debug_id):
    debug_id = (debug_id or "") + "-global"
    tg = graph_maker.make_graphs(
        toolchain,
        [os.path.join(opts.arc_root, t) for t in targets],
        graph_kind=_GraphKind.GLOBAL_TOOLS,
        debug_id=debug_id,
        # Cache snapshots need run boundaries (U) and cache commit messages (D) for global tools too.
        enabled_events=YmakeEvents.DEFAULT.value + YmakeEvents.PROGRESS.value,
    )
    no_pic = tg.no_pic
    graph = no_pic().graph
    extern_resources = {}
    prefix_map = {i[: -len('_RESOURCE_GLOBAL')] + '-': i for i in resources if i.endswith('_RESOURCE_GLOBAL')}
    tool_resources = graph.get_resources()
    for resource in tool_resources:
        for p, r in prefix_map.items():
            if resource['pattern'].startswith(p):
                extern_resources[r] = '$({})'.format(resource['pattern'])
    return extern_resources, tool_resources


def _merge_target_graphs(
    graph_maker: _GraphMaker,
    conf_error_reporter: _ConfErrorReporter,
    opts,
    any_tests,
    graph_tools,
    target_graph: _TargetGraphsResult,
    graph_handles_num: int,
    *,
    use_native_view: bool,
) -> _MergeTargetGraphResult:
    # merge target graphs for single target platform: tools + pic + no_pic

    with stager.scope('merge-target-graphs-{}'.format(graph_handles_num)):
        tpc = target_graph.target_tc
        tp_desc = _get_target_platform_descriptor(tpc, opts)
        tr = exts.timer.Timer('merge_target_graphs')

        with stager.scope('wait-target-graphs-{}'.format(graph_handles_num)):
            pic_tg = target_graph.pic()
            no_pic_tg = target_graph.no_pic()
            pic, mf_pic = pic_tg.graph, pic_tg.make_files_map
            no_pic, no_pic_tests, mf_no_pic = no_pic_tg.graph, no_pic_tg.tc_tests, no_pic_tg.make_files_map
            tr.show_step('waiting_graphs for {}'.format(tp_desc))

        with stager.scope('union-make-files-{}'.format(graph_handles_num)):
            make_files = bml.union_make_files(mf_pic, mf_no_pic)
            tr.show_step('union make files for {}'.format(tp_desc))

        with stager.scope('merge-graphs-{}'.format(graph_handles_num)):
            clang_tidy_mode = strtobool(opts.flags.get('TIDY', '0')) or strtobool(tpc.get('flags', {}).get('TIDY', '0'))
            graph = ccgraph.merge_graphs(graph_tools, pic, no_pic, conf_error_reporter)
            tr.show_step('merge_graphs for {}'.format(tp_desc))
            logger.debug('Graph size is %s after merge_graphs', graph.size())

        with stager.scope('strip-graph-{}'.format(graph_handles_num)):
            graph.strip()
            tr.show_step('strip_graph for {}'.format(tp_desc))
            logger.debug('Graph size is %s after strip_graph', graph.size())

        if clang_tidy_mode or any_tests and opts.drop_graph_result_before_tests:
            # Scrub result to avoid building irrelevant targets from RECURSE.
            # All required results will be added later while injecting tests.
            logger.debug("Drop graph's result (%d)", len(graph.get_result()))
            graph.set_result([])

        if _should_run_tests(opts, tpc):
            debug_id = 'test_tool_tc%s-{ispic}' % graph_handles_num
            extern_resources, test_tool_resources = _resolve_test_tools(graph_maker, tpc, debug_id, opts)
            if tconst.TEST_TOOL_HOST in extern_resources:
                graph.add_resources(test_tool_resources)

            for test in no_pic_tests:
                if tconst.TEST_TOOL_HOST in extern_resources:
                    test.global_resources.update(extern_resources)
            test_bundle = (no_pic_tests, tpc)
        else:
            test_bundle = None

        # TODO: mark node as sandboxing node during its creation
        if tpc.get('flags', {}).get('SANDBOXING') == 'yes':
            graph.add_sandboxing_mark()

        with stager.scope('get-graph-{}'.format(graph_handles_num)):
            graph_dict = graph.view() if use_native_view else graph.get()

        return _MergeTargetGraphResult(graph_dict, test_bundle, make_files)


def _get_tools_from_suites(suites, ytexec_required):
    tools_from_suites = set()
    for suite in suites:
        if suite.special_runner == 'yt' and ytexec_required:
            tools_from_suites.add("ytexec")
        tools_from_suites.update(suite.get_resource_tools())
    return tools_from_suites


def _build_merged_graph(
    host_tool_resolver: "_HostToolResolver",
    conf_error_reporter: _ConfErrorReporter,
    opts,
    print_status,
    src_dir,
    any_tests,
    target_tcs,
    merged_target_graphs: list[_MergeTargetGraphResult],
):
    merged_graph: graph_descr.DictGraph | None = None
    ytexec_required = False
    stripped_tests = suite_storage.Suites()
    injected_tests = suite_storage.Suites()
    sandboxing_test_uids = set()

    if any_tests:
        test_opts = _get_test_opts(opts)
    else:
        test_opts = None

    united_make_files = []
    for target_graph_num, target_graph in enumerate(merged_target_graphs, start=1):
        graph, test_bundle, make_files_by_platform = (
            target_graph.graph,
            target_graph.test_bundle,
            target_graph.make_files,
        )
        graph: graph_descr.DictGraph

        if test_bundle:
            tests, tpc = test_bundle
            tpc_test_opts = _get_tpc_test_opts(test_opts, tpc)

            with stager.scope('insert-tests-{}'.format(target_graph_num)):
                requested, stripped = _inject_tests(  # need pass host_tools_resolver nechda
                    opts,
                    print_status,
                    src_dir,
                    conf_error_reporter,
                    graph,
                    tests,
                    tpc,
                    tpc_test_opts,
                    host_tool_resolver,
                )
                injected_tests += requested
                stripped_tests += stripped

                if tpc.get('flags', {}).get('SANDBOXING') == 'yes':
                    sandboxing_test_uids |= {test.uid for test in requested}
                ytexec_required |= tpc_test_opts.run_tagged_tests_on_yt

        with stager.scope('merge-target-graphs-{}'.format(target_graph_num)):
            merged_graph: graph_descr.DictGraph = _naive_merge(merged_graph, graph)

        united_make_files = bml.union_make_files(united_make_files, make_files_by_platform)

    test_scope = injected_tests + stripped_tests

    if any_tests:
        _inject_tests_result_node(src_dir, merged_graph, test_scope, test_opts)

        tools_from_suites = _get_tools_from_suites(injected_tests, ytexec_required)
        merged_graph['conf']['resources'].extend(
            configuration.test_runtime_resources(host_tool_resolver, opts, target_tcs, suite_tools=tools_from_suites)
        )

    # TODO: mark node as sandboxing node during its creation
    if sandboxing_test_uids:
        for n in merged_graph['graph']:
            if n['uid'] in sandboxing_test_uids:
                n['sandboxing'] = True

    if opts.use_distbuild:
        conf = gen_plan.gen_extra_dict_by_opts(opts, repository_type=opts.repository_type)
        merged_graph['conf'].update(conf)

    return merged_graph, injected_tests, stripped_tests, united_make_files


def _inject_tests(
    opts,
    print_status,
    src_dir,
    conf_error_reporter,
    graph,
    tests,
    tpc,
    test_opts,
    host_tool_resolver: "_HostToolResolver",
):
    assert test_opts is not None
    import devtools.ya.test.filter as test_filter
    import devtools.ya.test.test_node
    import devtools.ya.build.build_plan

    timer = exts.timer.Timer('inject_tests')
    print_status("Configuring tests execution")

    def trace(name):
        return stager.scope(name) if getattr(opts, '_buids_graph_progress', False) else nullcontext()

    with trace('filter-test-suites'):
        tests = test_filter.filter_suites(tests, test_opts, tpc)
        suite_to_recipes = {}
        uniq_recipes = set()
        for suite in tests:
            if suite.recipes and (recipe_cmds := devtools.ya.test.dartfile.decode_recipe_cmdline(suite.recipes)):
                recipe_bins = {cmd[0] for cmd in recipe_cmds}
                suite_to_recipes.setdefault(suite.project_path, []).extend(recipe_bins)
                uniq_recipes |= recipe_bins
        if suite_to_recipes:
            devtools.ya.core.report.telemetry.report(
                devtools.ya.core.report.ReportTypes.RECIPES_USAGE,
                {
                    'suite_to_recipes': suite_to_recipes,
                    'count': len(uniq_recipes),
                    'uniq_recipes': list(uniq_recipes),
                },
            )
        tests = devtools.ya.test.test_node.filter_test_cases(tests, opts, test_opts)

    logger.debug("Generating build plan")
    plan = devtools.ya.build.build_plan.BuildPlan(graph)

    logger.debug("Preparing test suites")
    test_framer = devtools.ya.test.test_node.TestFramer(src_dir, plan, tpc, conf_error_reporter, test_opts)
    with trace('prepare-test-suites'):
        tests = test_framer.prepare_suites(tests)

    logger.debug("Stripping static analysis irrelevant deps")
    _static_analysis_strip_deps(plan, tests)

    # split after filtering
    requested, stripped = _split_stripped_tests(tests, test_opts)
    # Some tests may have unmet dependencies, so they won't be injected into the graph.
    # Thus the returned set can be lesser than input one. (See DEVTOOLS-6384 for additional details).
    with trace('inject-test-nodes'):
        requested = devtools.ya.test.test_node.inject_tests(
            src_dir, plan, requested, test_opts, tpc, host_tool_resolver
        )
    timer.show_step('inject tests for {}'.format(_get_target_platform_descriptor(tpc, opts)))
    logger.debug('injected %s tests for %s', len(requested), _get_target_platform_descriptor(tpc, opts))

    return requested, stripped


def _split_stripped_tests(tests, opts):
    import devtools.ya.test.test_node

    return devtools.ya.test.test_node.split_stripped_tests(tests, opts)


def _inject_tests_result_node(src_dir, graph: graph_descr.DictGraph, tests, opts) -> None:
    import devtools.ya.test.test_node
    import devtools.ya.build.build_plan

    buildplan = devtools.ya.build.build_plan.BuildPlan(graph)

    if opts.strip_idle_build_results:
        _strip_idle_build_results(graph, buildplan, tests)
    if opts.strip_skipped_test_deps:
        _strip_skipped_results(graph, buildplan, tests)

    devtools.ya.test.test_node.inject_tests_result_node(src_dir, buildplan, tests, opts)


def _strip_idle_build_results(graph, plan, tests):
    # Remove all result nodes (including build nodes) that are not required for tests run
    strip_idle_build_results_stage = stager.start('tests_strip_idle_build_results')

    results = set(graph['result'])
    required = set()
    for suite in tests:
        required.add(suite.uid)
        if not suite.is_skipped():
            required.update(suite.get_build_dep_uids())

    required = required & results
    seen = {}

    def test_dependent(uid):
        if uid in seen:
            return seen[uid]
        seen[uid] = False

        node = plan.get_node_by_uid(uid)
        # XXX Early stopping case to avoid traversing entire graph
        # Test node doesn't contain target_properties
        if not node.get("node-type") in [
            test_consts.NodeType.TEST,
            test_consts.NodeType.TEST_RESULTS,
            test_consts.NodeType.TEST_AUX,
        ]:
            return False

        deps = set(node.get("deps", []))
        if required & deps:
            seen[uid] = True
            return True

        for u in deps:
            if test_dependent(u):
                seen[uid] = True
                return True
        return False

    unused = results - required
    # retain results that depends on test nodes
    for uid in unused:
        if test_dependent(uid):
            required.add(uid)

    unused = results - required

    logger.debug("Removed %d nodes from results as unused by injected tests", len(unused))
    graph['result'] = list(required)

    strip_idle_build_results_stage.finish()


def _strip_skipped_results(graph, plan, tests):
    # remove test binaries from results for stripped test nodes
    # to avoid building targets which wouldn't be used
    tests_strip_skipped_results_stage = stager.start('tests_strip_skipped_results')

    from devtools.ya.test.test_node.semantic import strip_skipped_result_uids

    graph['result'] = strip_skipped_result_uids(graph['result'], plan, tests)

    tests_strip_skipped_results_stage.finish()


def _get_test_opts(opts):
    import devtools.ya.test.filter as test_filter

    test_opts = copy.deepcopy(opts)
    project_path_filters = test_filter.get_project_path_filters(test_opts)
    # XXX modifying opts
    test_opts.tests_filters = [f for f in test_opts.tests_filters if f not in project_path_filters]
    test_opts.tests_path_filters = project_path_filters
    return test_opts


def _get_tpc_test_opts(opts, tpc):
    new_vals = {}

    # propagate target platform flags
    if tpc.get('flags'):
        new_vals['flags'] = dict(tpc['flags'])
        new_vals['flags'].update(opts.flags)

    if (
        opts.use_distbuild
        or strtobool(opts.flags.get('RUN_TAGGED_TESTS_ON_YT', '0'))
        or strtobool(tpc.get('flags', {}).get('RUN_TAGGED_TESTS_ON_YT', '0'))
    ):
        new_vals['run_tagged_tests_on_yt'] = True

    if new_vals:
        test_opts = copy.deepcopy(opts)
        for k, v in new_vals.items():
            setattr(test_opts, k, v)
        return test_opts
    return opts


def _prepare_for_ya_ide_idea(graph_maker, opts, ev_listener, first_target_graph, graph):
    import devtools.ya.jbuild.gen.gen as jb

    pic, no_pic, target_tc = first_target_graph.pic, first_target_graph.no_pic, first_target_graph.target_tc
    java_darts = pic().java_darts + no_pic().java_darts
    # test tool is required for DATA(sbr://) downloading
    extern_resources, test_tool_resources = _resolve_test_tool_only(
        graph_maker, target_tc, 'test_tool_only-{ispic}', opts
    )
    jgraph, _, ctx = jb.gen_jbuild_graph(
        opts.arc_root,
        java_darts,
        opts,
        cpp_graph=graph,
        ev_listener=ev_listener,
        extern_global_resources=extern_resources,
    )
    if jgraph["graph"]:
        jgraph = _add_resources(test_tool_resources, jgraph)
        graph = _naive_merge(jgraph, graph)
    return graph, ctx


def _strip_graph_results(
    graph: graph_descr.DictGraph, node_checker: tp.Callable[[graph_descr.GraphNode], bool], node_type_name: str
) -> graph_descr.DictGraph:
    results = set(graph['result'])
    stripped = {node['uid'] for node in graph['graph'] if node['uid'] in results and node_checker(node)}
    logger.debug("Going to remove %d nodes from results as %s node results", len(stripped), node_type_name)
    graph['result'] = list(results - stripped)
    return graph


LITE_GRAPH_NODE_KEYS = (
    'deps',
    'self_uid',
    'uid',
    'target_properties',
    'node-type',
    'platform',
    'platform_id',
    'tags',
    'java_tags',
    'inputs',
    'outputs',
    'kv',
    'host_platform',
    'tared_outputs',
)


def build_lite_graph(graph):
    lite_graph = {'inputs': graph.get('inputs', {}), 'result': graph['result'], 'graph': [], 'conf': graph['conf']}

    missing = object()
    for node in graph['graph']:
        lite_node = {}
        for key in LITE_GRAPH_NODE_KEYS:
            value = node.get(key, missing)
            if value is not missing:
                lite_node[key] = value
        lite_graph['graph'].append(lite_node)

    return lite_graph


def get_version_info(arc_root, bld_root, outer_file=None, flags=None, custom_version='', release_version=''):
    flags = flags or {}
    logger.debug('Collect vcs info')
    timer = exts.timer.Timer('get_version_info')
    fake_data = strtobool(flags.get('NO_VCS_DEPENDS', 'no'))
    fake_build_info = strtobool(flags.get('CONSISTENT_BUILD', 'no'))
    force_vcs_info_update = strtobool(flags.get('FORCE_VCS_INFO_UPDATE', 'no'))

    if outer_file:
        with open(outer_file) as f:
            json_str = f.read()
    else:
        from yalibrary.vcs import vcsversion

        vcs_info = vcsversion.VcsInfo(arc_root)
        info_data = vcs_info.get_info(
            wait_for=True,
            require_slow=force_vcs_info_update,
            raise_on_failure=force_vcs_info_update,
        )

        json_str = vcsversion.dump_vcs_json(
            arc_root,
            info_data,
            other_data=vcsversion._SystemInfo.get_other_data(
                src_dir=arc_root,
                build_dir=bld_root,
                fake_build_info=fake_build_info,
            ),
            build_user=vcsversion._SystemInfo.get_user(fake_build_info=fake_build_info),
            build_host=vcsversion._SystemInfo.get_hostname(fake_build_info=fake_build_info),
            build_date=vcsversion._SystemInfo.get_date(0 if fake_build_info else None),
            build_timestamp=vcsversion._SystemInfo.get_timestamp(fake_build_info=fake_build_info),
            custom_version=custom_version,
            release_version=release_version,
        )

    logger.debug("Got version json  %s", json.dumps(json_str, sort_keys=True))

    if not fake_data:
        report_json = json.loads(json_str)
        report_json.pop('PROGRAM_VERSION', None)
        report_json.pop('SCM_DATA', None)
        report_json.pop('BUILD_DATE', None)
        report_json.pop('BUILD_TIMESTAMP', None)
        devtools.ya.core.report.telemetry.report(devtools.ya.core.report.ReportTypes.VCS_INFO, report_json)
        yalibrary.debug_store.dump_debug['vcs_info'] = report_json

    timer.show_step('vcs info')
    return {
        'resource': 'base64:vcs.json:{}'.format(six.ensure_str(base64.b64encode(six.ensure_binary(json_str)))),
        'pattern': 'VCS',
        'name': 'vcs',
    }
