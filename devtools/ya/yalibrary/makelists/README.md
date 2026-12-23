## Библиотека для манипуляции с ya.make

### Прочитать, изменить и записать ya.make.

```python
from yalibrary.makelists import from_file

PATH_TO_YA_MAKE = '/some/path/to/ya/make/here/ya.make'

make_list = from_file(PATH_TO_YA_MAKE)
make_list.project.srcs.add('foo/bar.cpp')
make_list.project.py_srcs().add('baz/qux.py')
strange_macros_list = make_list.project.find_nodes('SOME_STRANGE_MACRO')
strange_macros_list[0].add_value('asd')
strange_macros_list[0].sort_values()
make_list.write(PATH_TO_YA_MAKE)
```

`CRATE`, `CRATE_PROC_MACRO`, `RUST_BUILD_SCRIPT`, and `RUST_RUNTIME` are projects and support the same `LICENSE` edits as C++ and Python modules.

### Создать ya.make руками

```python
from yalibrary.makelists.macro_definitions import Project, MakeList

make_list = MakeList()
make_list.append_child(Project.create_program())
make_list.write('somewhere')

```

### Форматирование аргументов

Для форматирования файл нужно прочитать с `preserve_comment_positions=True`:

```python
formatted = from_file(PATH_TO_YA_MAKE, preserve_comment_positions=True).dump()
```

В этом режиме `dump()` учитывает контракт макроса, сохраняя последовательность аргументов,
комментариев и дерево значений. Арности именованных параметров генерируются из
конфигурации при сборке библиотеки; списки печатаются с вложенным отступом.
Неизвестные макросы используют общую раскладку. API редактирования по умолчанию
сохраняет нормализацию типизированных моделей, включая сортировку `OWNER`.

Правила раскладки и проверки: [форматирование исходного кода](../../docs/agents/02-code-and-tests/STYLE.md).
