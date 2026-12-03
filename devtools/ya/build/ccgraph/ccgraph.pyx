from cpython.ref cimport PyObject
from libcpp cimport bool
from libcpp.utility cimport move as std_move

from devtools.ya.build.ccgraph.cpp_string_wrapper cimport CppStringWrapper
from util.generic.string cimport TStringBuf, TString
from util.generic.vector cimport TVector

import itertools

from collections import UserList
from collections.abc import ItemsView, KeysView, Mapping, MutableMapping, ValuesView

from devtools.ya.yalibrary import sjson


cdef extern from "devtools/ya/cpp/graph/graph.h" namespace "NYa::NGraph":
    cdef cppclass TGlobalResource:
        pass

    cdef cppclass TGraphString:
        pass

    cdef cppclass TUid:
        pass

    cdef cppclass TConf:
        pass

    cdef cppclass TGraphMergingResult:
        TGraphPtr Merged
        TVector[TString] UnmatchedTargetToolDirs

    TGraphPtr CreateGraph()
    void CleanStorage()


cdef extern from "devtools/ya/cpp/lib/edl/python/to_python.h" namespace "NYa::NEdl":
    object ToPyObject[T](const T& val) except+


cdef extern from "devtools/ya/cpp/lib/edl/python/from_python.h" namespace "NYa::NEdl":
    void FromPyObject[T](object obj, T& val) except+


cdef extern from "devtools/ya/build/ccgraph/ccgraph.h" namespace "NYa::NCCGraph" nogil:
    void InitFromJson(TGraphPtr graph, TStringBuf s, bool compressed) except+
    void AddGlobalResources(TGraphPtr graph, const TVector[TGlobalResource]& resources) except+
    TVector[TGlobalResource] GetGlobalResources(TGraphPtr graph) except+
    void SetTags(TGraphPtr graph, const TVector[TGraphString]& tags) except+
    void SetPlatform(TGraphPtr graph, TGraphString platform) except+
    void SetPlatformId(TGraphPtr graph, TGraphString platformId) except+
    void AddHostMark(TGraphPtr graph, bool sandboxing) except+
    void AddToolDeps(TGraphPtr graph) except+
    void AddSandboxingMark(TGraphPtr graph) except+
    void SetResult(TGraphPtr graph, const TVector[TUid]& result) except+
    TVector[TUid] GetResult(TGraphPtr graph) except+
    void UpdateConf(TGraphPtr graph, TConf conf) except+
    size_t GraphSize(TGraphPtr graph) except+
    void StripGraph(TGraphPtr graph) except+

    TGraphMergingResult MergeGraphs(TGraphPtr tools, TGraphPtr pic, TGraphPtr noPic)


cdef extern from "devtools/ya/build/ccgraph/graph_view.h" namespace "NYa::NCCGraph":
    cdef cppclass TNodeView:
        TNodeView()

    cdef cppclass TViewExport:
        TViewExport(object stream, size_t threads) except+
        void AddNative(const TNodeView& node, object overrides, bytes encoded) except+
        void AddPython(bytes encoded) except+
        void Finish() except+

    cdef cppclass TResourceCommandStrings:
        void Collect(const TNodeView& node, bool read_environment, bool read_commands) except+
        void AddTo(set values) except+

    cdef cppclass TGraphView:
        TGraphView() except+
        size_t Size(const TGraphPtr& graph) except+
        TNodeView Node(const TGraphPtr& graph, size_t index) except+
        object Build(const TGraphPtr& graph, list nodes) except+
        object Read(const TNodeView& node, object key, object fallback) except+
        bool Contains(const TNodeView& node, object key) except+
        object Keys(const TNodeView& node) except+
        object Materialize(const TNodeView& node, PyObject* values) except+
        dict ExportOverrides(const TNodeView& node, dict values) except+


cdef size_t _native_owners = 0
cdef bool _cleanup_pending = False
cdef object _missing = object()


cdef void _retain_intern_storage() noexcept:
    global _native_owners
    _native_owners += 1


cdef void _release_intern_storage() noexcept:
    global _native_owners, _cleanup_pending
    _native_owners -= 1
    if _cleanup_pending and not _native_owners:
        CleanStorage()
        _cleanup_pending = False


cdef class _GraphView:
    cdef TGraphView* native

    def __cinit__(self):
        # Individual views own their nodes. They only share the string pool
        # and Python string cache, so stripped nodes and inputs can be freed.
        _retain_intern_storage()
        self.native = new TGraphView()

    def __dealloc__(self):
        del self.native
        _release_intern_storage()


cdef class _NodeView:
    cdef _GraphView graph
    cdef TNodeView node
    cdef dict _values

    cdef object _get(self, object key, object default):
        if self._values is not None:
            value = self._values.get(key, _missing)
            if value is not _missing:
                return value
        if self.graph is None or not isinstance(key, str):
            # A mapping still rejects an unhashable key when no values are cached.
            hash(key)
            return default
        value = self.graph.native.Read(self.node, key, _missing)
        if value is _missing:
            return default
        self._remember(key, value)
        return value

    def get(self, key, default=None):
        return self._get(key, default)

    def __getitem__(self, key):
        value = self._get(key, _missing)
        if value is _missing:
            raise KeyError(key)
        return value

    def __contains__(self, key):
        if self._values is not None and key in self._values:
            return True
        if self.graph is None or not isinstance(key, str):
            hash(key)
            return False
        return self.graph.native.Contains(self.node, key)

    def __setitem__(self, key, value):
        self._remember(key, value)

    cdef void _remember(self, object key, object value) except *:
        if self._values is None:
            self._values = {}
        self._values[key] = value

    def __delitem__(self, key):
        # Deletion can change key order. Detach just this node and let dict
        # handle subsequent deletions and insertions.
        if self.graph is not None:
            values = self._snapshot()
            del values[key]
            self._detach(values)
        else:
            del self._values[key]

    cdef void _detach(self, dict values) noexcept:
        self.node = TNodeView()
        self.graph = None
        self._values = values

    def clear(self):
        self._detach({})

    def __iter__(self):
        if self.graph is None:
            return iter(self._values)
        keys = self.graph.native.Keys(self.node)
        if self._values:
            return iter(dict.fromkeys(keys) | self._values)
        return iter(keys)

    def __bool__(self):
        # The EDL schema always exports fields such as outputs and deps.
        return self.graph is not None or (self._values is not None and len(self._values) != 0)

    def __len__(self):
        if self.graph is None:
            return len(self._values)
        return sum(1 for _ in self)

    def keys(self):
        return KeysView(self)

    def items(self):
        return ItemsView(self)

    def values(self):
        return ValuesView(self)

    def setdefault(self, key, default=None):
        return MutableMapping.setdefault(self, key, default)

    def update(self, *args, **kwargs):
        MutableMapping.update(self, *args, **kwargs)

    def pop(self, key, *args):
        return MutableMapping.pop(self, key, *args)

    cdef dict _snapshot(self):
        if self.graph is None:
            return self._values.copy()
        cdef PyObject* overrides = NULL
        if self._values is not None:
            overrides = <PyObject*>self._values
        return self.graph.native.Materialize(self.node, overrides)

    def copy(self):
        if self.graph is not None:
            self._detach(self._snapshot())
        return self._values.copy()

    def __deepcopy__(self, memo):
        from copy import deepcopy

        values = {}
        memo[id(self)] = values
        values.update((deepcopy(key, memo), deepcopy(value, memo)) for key, value in self.items())
        return values

    def __eq__(self, other):
        if not isinstance(other, Mapping):
            return NotImplemented
        return self._snapshot() == dict(other)

    def __call__(self, stream):
        sjson.dump(self._snapshot(), stream)


MutableMapping.register(_NodeView)


def collect_resource_commands(nodes):
    cdef TResourceCommandStrings native
    cdef _NodeView view
    cdef set commands = set()

    for item in nodes:
        if isinstance(item, _NodeView) and (<_NodeView>item).graph is not None:
            view = <_NodeView>item
            env = _missing
            cmds = _missing
            if view._values is not None:
                env = view._values.get('env', _missing)
                cmds = view._values.get('cmds', _missing)
            native.Collect(view.node, env is _missing, cmds is _missing)
        else:
            env = item.get('env')
            cmds = item.get('cmds', ())

        if env is not _missing and env:
            commands.update(env.values())
        if cmds is not _missing:
            for cmd in cmds:
                commands.update(cmd.get('cmd_args', ()))
                env = cmd.get('env')
                if env:
                    commands.update(env.values())

    native.AddTo(commands)
    return commands


class NodeListView(UserList):
    """Expose the regular list protocol and stream node batches to the serializer."""

    def __init__(self, nodes: list, *, threads=None):
        self.data = nodes
        self._threads = max(1, min(threads or 1, 3))

    def with_nodes(self, nodes: list):
        return NodeListView(nodes, threads=self._threads)

    def __call__(self, stream):
        cdef _NodeView view
        cdef TViewExport* writer = NULL
        _retain_intern_storage()
        try:
            writer = new TViewExport(stream, self._threads if len(self.data) >= 256 else 1)
            for node in self.data:
                if isinstance(node, _NodeView):
                    view = <_NodeView>node
                    if view.graph is not None:
                        overrides = view.graph.native.ExportOverrides(view.node, view._values) if view._values else None
                        writer.AddNative(view.node, overrides, sjson.dumps(overrides) if overrides else b'{}')
                        continue
                writer.AddPython(sjson.dumps(node))
            writer.Finish()
        finally:
            del writer
            _release_intern_storage()


def graph_json_default(value):
    if isinstance(value, _NodeView):
        return (<_NodeView>value)._snapshot()
    if isinstance(value, NodeListView):
        return value.data
    return str(value)


cdef class Graph:
    def __cinit__(self, init_graph=True, *args, **kwargs):
        _retain_intern_storage()
        if init_graph:
            self.graph = CreateGraph()

    def __dealloc__(self):
        self.graph = TGraphPtr()
        _release_intern_storage()

    def __init__(self, CppStringWrapper ymake_output=None, init_graph=True):
        cdef TStringBuf s
        cdef bool compressed
        if ymake_output:
            s = ymake_output.output
            compressed = ymake_output.compressed
            with nogil:
                InitFromJson(self.graph, s, compressed)

    def get(self):
        return ToPyObject(self.graph)

    def view(self):
        cdef _GraphView view = _GraphView()
        cdef _NodeView node
        cdef Py_ssize_t index, size = view.native.Size(self.graph)
        nodes = [None] * size
        for index in range(size):
            node = _NodeView.__new__(_NodeView)
            node.graph = view
            node.node = view.native.Node(self.graph, index)
            nodes[index] = node
        return view.native.Build(self.graph, nodes)

    def add_resource(self, resource):
        self.add_resources([resource])

    def add_resources(self, resources):
        cdef TVector[TGlobalResource] ccresources
        FromPyObject(resources, ccresources)
        AddGlobalResources(self.graph, ccresources)

    def get_resources(self):
        cdef TVector[TGlobalResource] ccresources
        ccresources = GetGlobalResources(self.graph)
        return ToPyObject(ccresources)

    def set_tags(self, tags):
        cdef TVector[TGraphString] cctags
        FromPyObject(tags, cctags)
        SetTags(self.graph, cctags)

    def set_platform(self, platform):
        cdef TGraphString ccplatform
        FromPyObject(platform, ccplatform)
        SetPlatform(self.graph, ccplatform)

    def set_platform_id(self, platform_id):
        cdef TGraphString cc_platform_id
        FromPyObject(platform_id, cc_platform_id)
        SetPlatformId(self.graph, cc_platform_id)

    def add_host_mark(self, sandboxing):
        AddHostMark(self.graph, sandboxing)

    def add_tool_deps(self):
        AddToolDeps(self.graph)

    def add_sandboxing_mark(self):
        AddSandboxingMark(self.graph)

    def set_result(self, result):
        cdef TVector[TUid] ccresult
        FromPyObject(result, ccresult)
        SetResult(self.graph, ccresult)

    def get_result(self):
        cdef TVector[TUid] ccresult
        ccresult = GetResult(self.graph)
        return ToPyObject(ccresult)

    def update_conf(self, conf):
        cdef TConf ccconf
        FromPyObject(conf, ccconf)
        UpdateConf(self.graph, ccconf)

    def size(self):
        return GraphSize(self.graph)

    def strip(self):
        with nogil:
            StripGraph(self.graph)


def get_empty_graph():
    return Graph()


def _report_unmatched_target_tool_dirs(unmatched_target_tool_dirs, conf_error_reporter):
    limit = 10
    if len(unmatched_target_tool_dirs) > limit:
        conf_error_reporter(msg="Many tools are not found in host graph. Only first {} will be reported".format(limit), path="", sub="ToolConf")
    for tool_dir in itertools.islice(unmatched_target_tool_dirs, limit):
        conf_error_reporter(msg="Tool is not found in a host graph", path=tool_dir, sub="ToolConf")


def merge_graphs(Graph tools, Graph pic, Graph no_pic, object conf_error_reporter) -> Graph:
    cdef TGraphMergingResult merging_result
    cdef TGraphPtr pic_graph
    cdef TGraphPtr no_pic_graph

    if pic:
        pic_graph = pic.graph
    if no_pic:
        no_pic_graph = no_pic.graph

    with nogil:
        merging_result = MergeGraphs(tools.graph, pic_graph, no_pic_graph)

    if merging_result.UnmatchedTargetToolDirs.size():
        dirs = ToPyObject(merging_result.UnmatchedTargetToolDirs)
        _report_unmatched_target_tool_dirs(dirs, conf_error_reporter)

    merged = Graph(init_graph=False)
    merged.graph = merging_result.Merged

    return merged


def clean_intern_string_storage():
    global _cleanup_pending
    # Graph owners pin the common string pool, including when a native
    # graph operation is running without the GIL.
    if _native_owners:
        _cleanup_pending = True
    else:
        CleanStorage()
