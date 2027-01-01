#pragma once

#include <util/generic/yexception.h>

namespace NACCache {
    /// The destination shard could not be prepared before publishing a blob.
    class TShardCreationError: public TIoException {
    public:
        using TIoException::TIoException;
    };

    class TRestoreError: public TIoException {
    public:
        using TIoException::TIoException;
    };

    /// Stored blob is damaged: unlike a restore error, the entry must go.
    class TCorruptedBlobError: public TIoException {
    public:
        using TIoException::TIoException;
    };
} // namespace NACCache
