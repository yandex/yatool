#pragma once

#include <devtools/ya/cpp/graph/graph.h>

#include <Python.h>

#include <util/generic/bitmap.h>

#include <utility>

namespace NYa::NCCGraph {
    struct TNodeView {
        NGraph::TNodePtr Node;
        // A later target merge can change Cache on a shared host node.
        TMaybe<bool> Cache;

        static constexpr size_t EdlMemberCount = NGraph::TNode::EdlMemberCount;

        template <size_t I>
        struct EdlMemberInfo : NGraph::TNode::EdlMemberInfo<I> {
            using TNativeMember = NGraph::TNode::EdlMemberInfo<I>;

            static decltype(auto) GetRef(const TNodeView& view) {
                if constexpr (TNativeMember::Name == TStringBuf{"Cache"}) {
                    return (view.Cache);
                } else {
                    return TNativeMember::GetRef(std::as_const(*view.Node));
                }
            }
        };

        template <class T>
        static const auto& GetDefaultMemberRef(const T& view) {
            return NGraph::TNode::GetDefaultMemberRef(*view.Node);
        }
    };

    class TResourceCommandStrings {
    public:
        void Collect(const TNodeView& node, bool readEnvironment, bool readCommands);
        void AddTo(PyObject* values) const;

    private:
        void Add(NGraph::TGraphString value);

        TDynBitMap Seen_;
        TVector<NGraph::TGraphString> Values_;
    };

    class TGraphView {
    public:
        TGraphView();
        ~TGraphView();

        size_t Size(const NGraph::TGraphPtr& graph) const;
        TNodeView Node(const NGraph::TGraphPtr& graph, size_t index) const;
        PyObject* Build(const NGraph::TGraphPtr& graph, PyObject* nodes);
        PyObject* Read(const TNodeView& node, PyObject* key, PyObject* fallback);
        bool Contains(const TNodeView& node, PyObject* key) const;
        PyObject* Keys(const TNodeView& node) const;
        PyObject* Materialize(const TNodeView& node, PyObject* values);
        PyObject* ExportOverrides(const TNodeView& node, PyObject* values);

    private:
        class TImpl;
        THolder<TImpl> Impl_;
    };

    class TViewExport {
    public:
        TViewExport(PyObject* stream, size_t threads);
        ~TViewExport();

        void AddNative(const TNodeView& node, PyObject* overrides, PyObject* json);
        void AddPython(PyObject* json);
        void Finish();

    private:
        class TImpl;
        THolder<TImpl> Impl_;
    };

}
