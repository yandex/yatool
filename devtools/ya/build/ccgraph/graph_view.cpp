#include "graph_view.h"

#include <devtools/ya/cpp/lib/edl/json/to_json.h>
#include <devtools/ya/cpp/lib/edl/python/to_python.h>
#include <library/cpp/threading/future/async.h>
#include <util/stream/str.h>

#include <algorithm>

#include <util/generic/deque.h>

#include <type_traits>

namespace NYa::NCCGraph {
    namespace {
        using NGraph::TGraphString;
        using NPyBind::TPyObjectPtr;

        class TViewStrings {
        public:
            PyObject* Box(TGraphString value) {
                const size_t index = value.Index();
                if (index >= Interned_.size()) {
                    Interned_.resize(index + 1);
                }
                auto& item = Interned_[index];
                if (!item) {
                    const TStringBuf text{value};
                    // The native index already canonicalizes values throughout
                    // this view. Only schema names need the global Python pool.
                    item = TPyObjectPtr{NEdl::CheckNewObject(PyUnicode_FromStringAndSize(text.data(), text.size())), BORROW};
                }
                return item.Get();
            }

            PyObject* Box(const TString& value) {
                auto [it, inserted] = Keys_.try_emplace(value);
                if (inserted) {
                    it->second = TPyObjectPtr{NEdl::BuildString(value), BORROW};
                }
                return it->second.Get();
            }

        private:
            TVector<TPyObjectPtr> Interned_;
            THashMap<TString, TPyObjectPtr> Keys_;
        };

        class TViewExporter {
        public:
            explicit TViewExporter(TViewStrings& strings, PyObject* overrides = nullptr)
                : Strings_(strings)
                , Overrides_(overrides)
            {
            }

            void OpenMap() {
                Value_ = TPyObjectPtr{NEdl::CheckNewObject(PyDict_New()), BORROW};
            }

            void CloseMap() {
            }

            template <class K, class V>
            void AddMapItem(const K& key, const V& value) {
                auto* const pyKey = Strings_.Box(key);
                PyObject* overrideValue = nullptr;
                if (Overrides_) {
                    overrideValue = PyDict_GetItemWithError(Overrides_, pyKey);
                    Y_ENSURE(overrideValue || !PyErr_Occurred());
                }
                Y_ENSURE(PyDict_SetItem(Value_.Get(), pyKey, overrideValue ? overrideValue : Box(value).Get()) == 0);
            }

            template <class M>
            void ExportInnerValue(const M& map) {
                for (const auto& [key, value] : map) {
                    AddMapItem(key, value);
                }
            }

            void ExportNullValue() {
                Value_ = TPyObjectPtr{Py_None};
            }

            template <class T>
            void ExportValue(const T& value) {
                Value_ = Box(value);
            }

            template <class I>
            void ExportRange(I first, I last) {
                Value_ = TPyObjectPtr{NEdl::CheckNewObject(PyList_New(last - first)), BORROW};
                for (size_t i = 0; first != last; ++first, ++i) {
                    if constexpr (std::same_as<std::remove_cvref_t<decltype(*first)>, TGraphString>) {
                        PyList_SET_ITEM(Value_.Get(), i, Py_NewRef(Strings_.Box(*first)));
                    } else {
                        PyList_SET_ITEM(Value_.Get(), i, Box(*first).RefGet());
                    }
                }
            }

            PyObject* Get() {
                return Value_.RefGet();
            }

            template <class T>
            TPyObjectPtr Box(const T& value) {
                if constexpr (std::same_as<T, TGraphString>) {
                    return TPyObjectPtr{Strings_.Box(value)};
                } else if constexpr (std::same_as<T, NGraph::TConf> || std::is_arithmetic_v<T> || std::is_constructible_v<TStringBuf, T>) {
                    return TPyObjectPtr{NEdl::ToPyObject(value), BORROW};
                } else {
                    TViewExporter nested{Strings_};
                    NEdl::Export(nested, value);
                    return std::move(nested.Value_);
                }
            }

        private:
            TViewStrings& Strings_;
            PyObject* Overrides_;
            TPyObjectPtr Value_;
        };

        using NGraph::TNode;

        template <class T>
        bool HasOriginalStrings(const T& value, PyObject* python, TViewStrings& strings) {
            if constexpr (std::same_as<T, TGraphString>) {
                return PyUnicode_CheckExact(python) && strings.Box(value) == python;
            } else if constexpr (std::same_as<T, TVector<TGraphString>>) {
                if (!PyList_CheckExact(python) || static_cast<size_t>(PyList_GET_SIZE(python)) != value.size()) {
                    return false;
                }
                for (size_t i = 0; i < value.size(); ++i) {
                    if (strings.Box(value[i]) != PyList_GET_ITEM(python, i)) {
                        return false;
                    }
                }
                return true;
            }
            return false;
        }

        struct TField {
            TString Name;
            size_t Index;
            bool (*Present)(const TNodeView&);
            TPyObjectPtr (*Box)(TViewExporter&, const TNodeView&);
            bool (*SameStrings)(const TNodeView&, PyObject*, TViewStrings&);
        };

        template <size_t I>
        TField MakeField() {
            using TMember = TNodeView::EdlMemberInfo<I>;
            return {
                TMember::GetExportName(),
                I,
                [](const TNodeView& node) {
                    return TMember::ExportPolicy == NEdl::EMemberExportPolicy::ALWAYS ||
                        !NEdl::IsEmpty(TMember::GetRef(node));
                },
                [](TViewExporter& exporter, const TNodeView& node) {
                    return exporter.Box(TMember::GetRef(node));
                },
                [](const TNodeView& node, PyObject* python, TViewStrings& strings) {
                    return HasOriginalStrings(TMember::GetRef(node), python, strings);
                },
            };
        }

        template <size_t... I>
        auto MakeFields(std::index_sequence<I...>) {
            return std::array{MakeField<I>()...};
        }

        const auto& Fields() {
            static const auto fields = MakeFields(std::make_index_sequence<TNodeView::EdlMemberCount>{});
            return fields;
        }

        const TField* FindField(TStringBuf name) {
            static const auto byName = [] {
                THashMap<TStringBuf, const TField*> index;
                for (const auto& field : Fields()) {
                    index.emplace(field.Name, &field);
                }
                return index;
            }();
            const auto found = byName.find(name);
            return found == byName.end() ? nullptr : found->second;
        }

        const NJson::TJsonValue* FindOtherAttribute(const TNode& node, TStringBuf name) {
            for (const auto& [key, value] : node.OtherAttrs) {
                if (TStringBuf{key} == name) {
                    return &value;
                }
            }
            return nullptr;
        }

        TStringBuf AsName(PyObject* key) {
            Py_ssize_t length;
            const char* text = PyUnicode_AsUTF8AndSize(key, &length);
            Y_ENSURE(text);
            return {text, static_cast<size_t>(length)};
        }
    }

    namespace {
        struct TExportNode {
            TNodeView Native;
            ui64 OverrideMask = 0;
            TVector<TString> ExtraOverrides;
            TString Json;
        };

        // Produce only native fields that still belong to the view. Python
        // edits are already encoded by sjson, including additional attributes.
        class TNativeNodeFields : public NEdl::TJsonExporter {
        public:
            using NEdl::TJsonExporter::TJsonExporter;

            template <class T>
            void AddMapItem(TStringBuf key, const T& value) {
                HasFields = true;
                NEdl::TJsonExporter::AddMapItem(key, value);
            }

            bool HasFields = false;
        };

        template <size_t... I>
        void WriteNativeFields(TNativeNodeFields& writer, const TExportNode& node, std::index_sequence<I...>) {
            static_assert(sizeof...(I) <= 64);
            const auto write = [&]<size_t Index>() {
                if (!(node.OverrideMask & (ui64{1} << Index))) {
                    NEdl::AddStructMember<TNativeNodeFields&, TNodeView, Index>(writer, node.Native);
                }
            };
            (write.template operator()<I>(), ...);
            for (const auto& [key, value] : node.Native.Node->OtherAttrs) {
                const TStringBuf name{key};
                if (std::find(node.ExtraOverrides.begin(), node.ExtraOverrides.end(), name) == node.ExtraOverrides.end()) {
                    writer.AddMapItem(name, value);
                }
            }
        }

        TString SerializeBatch(const TVector<TExportNode>& nodes) {
            TString result;
            TStringOutput output{result};
            NJson::TJsonWriterConfig config;
            config.Unbuffered = true;
            config.FloatToStringMode = PREC_AUTO_KEEP_FLOAT;
            NJson::TJsonWriter writer{&output, config};
            writer.OpenArray();
            for (const auto& node : nodes) {
                if (!node.Native.Node) {
                    writer.UnsafeWrite(TStringBuf{node.Json});
                    continue;
                }
                writer.OpenMap();
                TNativeNodeFields fields{writer};
                WriteNativeFields(fields, node, std::make_index_sequence<TNodeView::EdlMemberCount>{});
                if (node.Json.size() > 2) {
                    if (fields.HasFields) {
                        output.Write(',');
                    }
                    // SJSON encoded a dict. Its members belong inside the
                    // native writer's currently open, unbuffered JSON object.
                    output.Write(TStringBuf{node.Json}.SubStr(1, node.Json.size() - 2));
                }
                writer.CloseMap();
            }
            writer.CloseArray();
            return result;
        }

        TString CopyBytes(PyObject* value) {
            char* bytes;
            Py_ssize_t size;
            Y_ENSURE(PyBytes_AsStringAndSize(value, &bytes, &size) == 0);
            return TString{bytes, static_cast<size_t>(size)};
        }
    }

    class TViewExport::TImpl {
    public:
        TImpl(PyObject* stream, size_t threads)
            : Write_{NEdl::CheckNewObject(PyObject_GetAttrString(stream, "write")), BORROW}
            , Threads_(threads)
        {
            Y_ENSURE(threads > 0);
            if (threads > 1) {
                Pool_.Start(threads - 1, threads);
            }
            Emit("[");
        }

        void Emit(TStringBuf text) {
            TPyObjectPtr bytes{NEdl::CheckNewObject(PyBytes_FromStringAndSize(text.data(), text.size())), BORROW};
            TPyObjectPtr result{NEdl::CheckNewObject(PyObject_CallOneArg(Write_.Get(), bytes.Get())), BORROW};
        }

        void Add(TExportNode node) {
            Batch_.push_back(std::move(node));
            if (Batch_.size() == 256) {
                Submit();
            }
        }

        void Finish() {
            if (Batch_) {
                Submit();
            }
            while (!Pending_.empty()) {
                EmitNext();
            }
            Emit("]");
        }

    private:
        void Submit() {
            auto batch = std::move(Batch_);
            Batch_.clear();
            if (Threads_ == 1) {
                EmitBatch(SerializeBatch(batch));
                return;
            }
            if (Pending_.size() == Threads_) {
                EmitNext();
            }
            Pending_.push_back(NThreading::Async([batch = std::move(batch)] { return SerializeBatch(batch); }, Pool_));
        }

        void EmitNext() {
            const auto bytes = Pending_.front().ExtractValueSync();
            Pending_.pop_front();
            EmitBatch(bytes);
        }

        void EmitBatch(TStringBuf text) {
            if (HasBatch_) {
                Emit(",");
            }
            Emit(text.SubStr(1, text.size() - 2));
            HasBatch_ = true;
        }

        TPyObjectPtr Write_;
        size_t Threads_;
        bool HasBatch_ = false;
        TVector<TExportNode> Batch_;
        TDeque<NThreading::TFuture<TString>> Pending_;
        TThreadPool Pool_;
    };

    TViewExport::TViewExport(PyObject* stream, size_t threads)
        : Impl_(MakeHolder<TImpl>(stream, threads))
    {
    }

    TViewExport::~TViewExport() = default;

    void TViewExport::AddNative(const TNodeView& node, PyObject* overrides, PyObject* json) {
        TExportNode entry{.Native = node, .Json = CopyBytes(json)};
        if (overrides && overrides != Py_None) {
            PyObject* key;
            PyObject* value;
            Py_ssize_t pos = 0;
            while (PyDict_Next(overrides, &pos, &key, &value)) {
                const auto name = AsName(key);
                if (const auto* field = FindField(name)) {
                    entry.OverrideMask |= ui64{1} << field->Index;
                } else {
                    entry.ExtraOverrides.emplace_back(name);
                }
            }
        }
        Impl_->Add(std::move(entry));
    }

    void TViewExport::AddPython(PyObject* json) {
        Impl_->Add(TExportNode{.Json = CopyBytes(json)});
    }

    void TViewExport::Finish() {
        Impl_->Finish();
    }

    void TResourceCommandStrings::Add(TGraphString value) {
        const auto index = value.Index();
        if (!Seen_.Test(index)) {
            Seen_.Set(index);
            Values_.push_back(value);
        }
    }

    void TResourceCommandStrings::Collect(const TNodeView& node, bool readEnvironment, bool readCommands) {
        const auto addEnvironment = [this](const NGraph::TEnv& env) {
            for (const auto& [key, value] : env) {
                Add(value);
            }
        };
        if (readEnvironment) {
            addEnvironment(node.Node->Env);
        }
        if (readCommands) {
            for (const auto& cmd : node.Node->Cmds) {
                for (auto arg : cmd.CmdArgs) {
                    Add(arg);
                }
                addEnvironment(cmd.Env);
            }
        }
    }

    void TResourceCommandStrings::AddTo(PyObject* values) const {
        for (auto value : Values_) {
            const TStringBuf text{value};
            if (!text.Contains("$(")) {
                continue;
            }
            TPyObjectPtr repr{NEdl::CheckNewObject(PyUnicode_FromStringAndSize(text.data(), text.size())), BORROW};
            Y_ENSURE(PySet_Add(values, repr.Get()) == 0);
        }
    }

    class TGraphView::TImpl {
    public:
        TViewStrings Strings;
    };

    TGraphView::TGraphView()
        : Impl_(MakeHolder<TImpl>())
    {
    }

    TGraphView::~TGraphView() = default;

    size_t TGraphView::Size(const NGraph::TGraphPtr& graph) const {
        Y_ENSURE(graph, "Native graph is uninitialized");
        return graph->Graph.size();
    }

    TNodeView TGraphView::Node(const NGraph::TGraphPtr& graph, size_t index) const {
        const auto& node = graph->Graph.at(index);
        return {node, node->Cache};
    }

    PyObject* TGraphView::Build(const NGraph::TGraphPtr& graph, PyObject* nodes) {
        TPyObjectPtr overrides{NEdl::CheckNewObject(PyDict_New()), BORROW};
        Y_ENSURE(PyDict_SetItemString(overrides.Get(), "graph", nodes) == 0);
        TViewExporter exporter{Impl_->Strings, overrides.Get()};
        NEdl::Export(exporter, *graph);
        return exporter.Get();
    }

    PyObject* TGraphView::Read(const TNodeView& node, PyObject* key, PyObject* fallback) {
        const auto name = AsName(key);
        TViewExporter exporter{Impl_->Strings};
        if (const auto* field = FindField(name); field && field->Present(node)) {
            return field->Box(exporter, node).RefGet();
        }
        if (const auto* value = FindOtherAttribute(*node.Node, name)) {
            return exporter.Box(*value).RefGet();
        }
        return Py_NewRef(fallback);
    }

    bool TGraphView::Contains(const TNodeView& node, PyObject* key) const {
        const auto name = AsName(key);
        const auto* field = FindField(name);
        return (field && field->Present(node)) || FindOtherAttribute(*node.Node, name);
    }

    PyObject* TGraphView::Keys(const TNodeView& node) const {
        TPyObjectPtr keys{NEdl::CheckNewObject(PyList_New(0)), BORROW};
        for (const auto& field : Fields()) {
            if (field.Present(node)) {
                Y_ENSURE(PyList_Append(keys.Get(), Impl_->Strings.Box(field.Name)) == 0);
            }
        }
        for (const auto& [key, _] : node.Node->OtherAttrs) {
            Y_ENSURE(PyList_Append(keys.Get(), Impl_->Strings.Box(key)) == 0);
        }
        return keys.RefGet();
    }

    PyObject* TGraphView::Materialize(const TNodeView& node, PyObject* values) {
        TViewExporter exporter{Impl_->Strings, values};
        NEdl::Export(exporter, node);
        TPyObjectPtr result{exporter.Get(), BORROW};
        if (values) {
            Y_ENSURE(PyDict_Update(result.Get(), values) == 0);
        }
        return result.RefGet();
    }

    PyObject* TGraphView::ExportOverrides(const TNodeView& node, PyObject* values) {
        TPyObjectPtr result{NEdl::CheckNewObject(PyDict_New()), BORROW};
        PyObject* key;
        PyObject* value;
        Py_ssize_t pos = 0;
        while (PyDict_Next(values, &pos, &key, &value)) {
            const auto* field = PyUnicode_Check(key) ? FindField(AsName(key)) : nullptr;
            // Keep the native payload when every element is the same Python
            // string that the view boxed. Preserve other values as edits.
            if (!field || !field->Present(node) || !field->SameStrings(node, value, Impl_->Strings)) {
                Y_ENSURE(PyDict_SetItem(result.Get(), key, value) == 0);
            }
        }
        return result.RefGet();
    }

}
