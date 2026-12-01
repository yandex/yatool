from devtools.ya.build.build_handler import do_ya_make
from devtools.ya.build.build_opts import ya_make_options

import devtools.ya.core.yarg

import devtools.ya.app


class MakeYaHandler(devtools.ya.core.yarg.OptsHandler):
    description = (
        'Build targets and run tests. By default, build-result symlinks are created in target module directories.\n'
        'To see more help use [[imp]]-hh[[rst]]/[[imp]]-hhh[[rst]]'
    )
    stderr_help = '[[alt1]]To see more help use [[imp]]-hh[[rst]]/[[imp]]-hhh[[rst]]'

    def __init__(self):
        devtools.ya.core.yarg.OptsHandler.__init__(
            self,
            action=devtools.ya.app.execute(action=do_ya_make),
            examples=[
                devtools.ya.core.yarg.UsageExample('{prefix} -r', 'Build current directory in release mode'),
                devtools.ya.core.yarg.UsageExample(
                    '{prefix} -t -j16 library', 'Build and test library with 16 threads'
                ),
                devtools.ya.core.yarg.UsageExample('{prefix} -k', 'Continue independent build tasks after errors'),
            ],
            stderr_help=self.stderr_help,
            description=self.description,
            opts=ya_make_options(
                free_build_targets=True,
                strip_idle_build_results=True,
                enable_locking=True,
                include_link_priority_options=True,
            ),
            visible=True,
        )
