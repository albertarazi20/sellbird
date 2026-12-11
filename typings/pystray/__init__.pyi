# Minimal stubs for pystray 0.19 (it ships no types and has no stubs package):
# only what sellbird/desktop/tray.py uses.
from collections.abc import Callable, Iterable

from PIL.Image import Image

class Icon:
    def __init__(
        self,
        name: str,
        icon: Image | None = None,
        title: str | None = None,
        menu: Menu | Iterable[MenuItem] | None = None,
        **kwargs: object,
    ) -> None: ...
    @property
    def icon(self) -> Image | None: ...
    @icon.setter
    def icon(self, value: Image | None) -> None: ...
    @property
    def visible(self) -> bool: ...
    @visible.setter
    def visible(self, value: bool) -> None: ...
    def run(self, setup: Callable[[Icon], object] | None = None) -> None: ...
    def stop(self) -> None: ...
    def update_menu(self) -> None: ...
    def notify(self, message: str, title: str | None = None) -> None: ...

class MenuItem:
    def __init__(
        self,
        text: str | Callable[[MenuItem], str],
        action: Callable[..., object] | Menu | None,
        checked: Callable[[MenuItem], bool | None] | None = None,
        radio: bool | Callable[[MenuItem], bool] = False,
        default: bool | Callable[[MenuItem], bool] = False,
        visible: bool | Callable[[MenuItem], bool] = True,
        enabled: bool | Callable[[MenuItem], bool] = True,
    ) -> None: ...

class Menu:
    def __init__(self, *items: MenuItem | Callable[[], Iterable[MenuItem]]) -> None: ...
