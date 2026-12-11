# Minimal stubs for PyObjC's Foundation bridge (pyobjc-framework-Cocoa ships
# no types): only what sellbird/desktop/tray.py uses.

class NSData:
    def __new__(cls, data: bytes) -> NSData: ...
