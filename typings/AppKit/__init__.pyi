# Minimal stubs for PyObjC's AppKit bridge (pyobjc-framework-Cocoa ships no
# types): only what sellbird/desktop/tray.py uses.
from typing import Self

from Foundation import NSData

class NSImage:
    @classmethod
    def alloc(cls) -> Self: ...
    # nil (None) when the data isn't an image AppKit can read.
    def initWithData_(self, data: NSData) -> NSImage | None: ...
    def setSize_(self, size: tuple[float, float]) -> None: ...

class NSApplication:
    @classmethod
    def sharedApplication(cls) -> NSApplication: ...
    def setActivationPolicy_(self, policy: int) -> bool: ...
