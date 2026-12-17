"""Optional right-PC Ctrl+S registration on the Qt UI thread."""

import ctypes
from ctypes import wintypes
import sys

from PySide6.QtCore import QAbstractNativeEventFilter, QTimer


class BenignHotkey(QAbstractNativeEventFilter):
    HOTKEY_ID = 0x4D42
    WM_HOTKEY = 0x0312

    def __init__(self, app, callback):
        super().__init__()
        self.callback = callback
        self.registered = False
        app.installNativeEventFilter(self)
        app.aboutToQuit.connect(self.close)

    def set_enabled(self, enabled: bool) -> bool:
        if enabled == self.registered:
            return True
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        if enabled:
            # MOD_NOREPEAT | MOD_CONTROL
            ok = user32.RegisterHotKey(None, self.HOTKEY_ID, 0x4002, ord("S"))
        else:
            ok = user32.UnregisterHotKey(None, self.HOTKEY_ID)
        if ok:
            self.registered = enabled
        return bool(ok)

    def close(self):
        self.set_enabled(False)

    def nativeEventFilter(self, event_type, message):
        if self.registered and bytes(event_type) in (b'windows_generic_MSG', b'windows_dispatcher_MSG'):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                QTimer.singleShot(0, self.callback)
                return True, 0
        return False, 0
