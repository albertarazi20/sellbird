# Minimal stubs for PyObjC's PyObjCTools.AppHelper (pyobjc-core ships no
# types): only what sellbird/desktop/tray.py uses.
from collections.abc import Callable

def callAfter(func: Callable[..., object], *args: object, **kwargs: object) -> None: ...
