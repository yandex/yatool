"""Снимок плана до HEAD/strip и итоги PUT до освобождения build root."""

from dataclasses import replace
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading

from yalibrary.bazel_warming.manifest import model

from .fileio import encoded_stream

# -----------------------------------------------------------------------------
# Атомарная запись приватного файла
# -----------------------------------------------------------------------------


def write_manifest(path, manifest):
    """Атомарно записать приватный JSON; суффикс .gz включает сжатие."""
    path = Path(path)
    data = manifest.to_dict()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as raw:
            with encoded_stream(raw, path.suffix == '.gz') as destination:
                output = io.TextIOWrapper(destination, encoding='utf-8')
                try:
                    json.dump(data, output, ensure_ascii=False, indent=2, allow_nan=False)
                    output.write('\n')
                finally:
                    output.detach()  # flush, но gzip trailer должен записаться до fsync raw.
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


# -----------------------------------------------------------------------------
# Один writer на сборку; обращения upload workers сериализуются
# -----------------------------------------------------------------------------


class ManifestWriter:
    def __init__(self, path, run_id, max_file_size=0, *, require_larry_observations: bool = False):
        """Сразу заменить старый результат незавершённым документом нового запуска."""
        self.path = Path(path).absolute()
        self.run_id = run_id
        self.max_file_size = max_file_size
        self._lock = threading.Lock()
        self._nodes = {}
        self._selected = False
        self._require_larry_observations = require_larry_observations
        self._larry_unbuilt: dict[str, str] | None = None
        self._finished = False
        self._error = None
        write_manifest(self.path, self._snapshot())

    def _snapshot(self, complete=False, build_exit_code=None):
        return model.Manifest(
            run_id=self.run_id,
            nodes=tuple(self._nodes.values()),
            max_file_size=self.max_file_size,
            complete=complete,
            build_exit_code=build_exit_code,
        )

    def select(self, nodes):
        """Сохранить исходные выбранные UID ровно один раз, до удаления найденного AC."""
        with self._lock:
            if self._selected or self._finished:
                raise model.ManifestError('План прогрева уже зафиксирован.')
            snapshot = model.Manifest(run_id=self.run_id, nodes=tuple(nodes), max_file_size=self.max_file_size)
            snapshot.validate()
            if any(node.put_status != 'not_attempted' for node in snapshot.nodes):
                raise model.ManifestError('Начальный план не должен содержать итоги PUT.')
            self._nodes = {node.uid: node for node in snapshot.nodes}
            try:
                write_manifest(self.path, snapshot)
            except Exception as error:
                self._error = error
                raise
            self._selected = True

    def record_put(self, uid, status, root_dir, files):
        """Сохранить реальный размер каждого выхода, пока upload task держит build root."""
        with self._lock:
            if not self._selected or self._finished:
                raise model.ManifestError('Итог PUT получен вне исполнения зафиксированного плана.')
            if uid not in self._nodes:
                return  # Зависимости вне выбранных результатов не расширяют план.
            try:
                if status not in ('ok', 'failed', 'skipped'):
                    raise model.ManifestError(f'Неизвестный статус PUT: {status!r}.')
                root = Path(root_dir).absolute()
                resolved_root = root.resolve(strict=True)
                written = []
                for filename in sorted(files):
                    path = Path(filename).absolute()
                    try:
                        relative = path.relative_to(root).as_posix()
                        path.resolve(strict=True).relative_to(resolved_root)
                    except ValueError as error:
                        raise model.ManifestError('Выход PUT находится вне build root.') from error
                    mode = path.lstat().st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)) or not path.is_file():
                        raise model.ManifestError('Выход PUT должен быть обычным файлом или симлинком на файл.')
                    # Размер содержимого сохраняет общий лимит DistStore; цель ссылки проверяется отдельно.
                    written.append(
                        model.WrittenFile(
                            path=model.artifact_path(relative),
                            size=path.stat().st_size,
                            symlink=os.readlink(path) if stat.S_ISLNK(mode) else None,
                        )
                    )
                node = replace(
                    self._nodes[uid],
                    put_status='skipped_size' if status == 'skipped' else status,
                    written_files=tuple(written),
                )
                node.validate(self.max_file_size)
                self._nodes[uid] = node
            except Exception as error:
                self._error = error
                raise

    def selected_node(self, uid):
        """Return only a node from the original plan to warming observers."""
        with self._lock:
            return self._nodes.get(uid)

    def apply_larry_journal(self, path: Path, dispatched_uids: set[str]) -> None:
        """Add validated observations while retaining the original warming selection."""
        from yalibrary.bazel_warming.manifest import larry_journal

        with self._lock:
            if (
                not self._selected
                or self._finished
                or self._larry_unbuilt is not None
                or not self._require_larry_observations
            ):
                raise model.ManifestError('The Larry journal does not belong to an active warming plan.')
            observations = larry_journal.read_larry_warming_journal(
                path=path, dispatched_uids=dispatched_uids, selected_uids=self._nodes.keys()
            )
            put_statuses = {
                'published': 'ok',
                'skipped_size': 'skipped_size',
                'failed': 'failed',
                'cancelled': 'failed',
            }
            updated = {}
            unbuilt = {}
            for uid, node in self._nodes.items():
                status = observations.nodes.get(uid)
                publication = observations.publications.get(uid)
                if status not in ('executed', 'restored'):
                    unbuilt[uid] = (
                        'Сборочный узел завершился с ошибкой.' if status == 'failed' else 'Узел не был собран.'
                    )
                elif node.cacheable and publication is not None and publication.status in put_statuses:
                    put_status = put_statuses[publication.status]
                    files = publication.files
                    # Manifest v1 requires all declared outputs for every recorded PUT outcome.
                    if put_status != 'failed' or set(node.outputs).issubset(item.path for item in files):
                        node = replace(node, put_status=put_status, written_files=files)
                node.validate(self.max_file_size)
                updated[uid] = node
            self._nodes = updated
            self._larry_unbuilt = unbuilt

    def record_empty_larry_graph(self) -> None:
        """Confirm the runner was skipped because the prepared graph has no nodes."""
        with self._lock:
            if self._require_larry_observations and self._selected and not self._nodes and not self._finished:
                self._larry_unbuilt = {}

    def checkpoint(self):
        """Сохранить весь выбранный план и накопленные итоги PUT без завершения запуска."""
        with self._lock:
            if not self._selected or self._finished:
                raise model.ManifestError('Нельзя сохранить снимок незафиксированного или уже завершённого manifest.')
            write_manifest(self.path, self._snapshot())

    def finish(self, build_exit_code):
        """Завершить manifest после ожидания runner; ни один потерянный итог не допускается."""
        with self._lock:
            if not self._selected or self._finished:
                raise model.ManifestError('Нельзя завершить незафиксированный или уже завершённый manifest.')
            if self._error is not None:
                raise model.ManifestError('Не удалось сохранить план или один из итогов PUT.') from self._error
            if self._require_larry_observations and self._larry_unbuilt is None:
                # The tasklet requires a complete manifest independently of the build result.
                return
            if build_exit_code and self._larry_unbuilt:
                for uid, reason in self._larry_unbuilt.items():
                    self._nodes[uid] = replace(self._nodes[uid], build_error=reason)
            write_manifest(self.path, self._snapshot(complete=True, build_exit_code=build_exit_code))
            self._finished = True
