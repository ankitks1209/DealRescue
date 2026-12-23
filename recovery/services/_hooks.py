"""Named checkpoints inside critical sections, used only by concurrency tests
to pause a thread while it holds specific locks. No hooks are registered in
normal operation, so ``checkpoint`` is a dictionary lookup."""
import contextlib

_hooks = {}


def checkpoint(name):
    fn = _hooks.get(name)
    if fn is not None:
        fn(name)


@contextlib.contextmanager
def installed(**hooks):
    _hooks.update(hooks)
    try:
        yield
    finally:
        for name in hooks:
            _hooks.pop(name, None)
