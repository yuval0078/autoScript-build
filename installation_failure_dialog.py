"""Native Windows support dialog, including Copy details, independent of Qt."""

import ctypes
from ctypes import wintypes
import os
import time
import uuid


COPY_BUTTON_ID = 1001
CLOSE_BUTTON_ID = 1002
DETAILS_CONTROL_ID = 1003


def copy_text_to_clipboard(text, owner=None):
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    content = (text + "\0").encode("utf-16-le")
    memory = kernel32.GlobalAlloc(0x2, len(content))
    if not memory:
        raise OSError("Windows could not allocate clipboard memory.")
    transferred = False
    try:
        address = kernel32.GlobalLock(memory)
        if not address:
            raise OSError("Windows could not lock clipboard memory.")
        ctypes.memmove(address, content, len(content))
        kernel32.GlobalUnlock(memory)
        for _ in range(5):
            if user32.OpenClipboard(owner):
                break
            time.sleep(0.05)
        else:
            raise OSError("The clipboard is busy. Close other clipboard tools and try Copy details again.")
        try:
            if not user32.EmptyClipboard() or not user32.SetClipboardData(13, memory):
                raise OSError("Windows could not copy the diagnostic details.")
            transferred = True
        finally:
            user32.CloseClipboard()
    finally:
        if not transferred:
            kernel32.GlobalFree(memory)


def show_native_failure_dialog(message, details, *, test_copy=False):
    if os.name != "nt":
        return False
    user32, kernel32, gdi32 = ctypes.windll.user32, ctypes.windll.kernel32, ctypes.windll.gdi32
    result_type = ctypes.c_ssize_t
    window_proc_type = ctypes.WINFUNCTYPE(result_type, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WindowClass(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("procedure", window_proc_type),
                    ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
                    ("instance", wintypes.HINSTANCE), ("icon", wintypes.HICON),
                    ("cursor", wintypes.HANDLE), ("background", wintypes.HBRUSH),
                    ("menu_name", wintypes.LPCWSTR), ("class_name", wintypes.LPCWSTR)]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = result_type
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = result_type
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.IsDialogMessageW.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.MSG)]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = result_type
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    gdi32.GetStockObject.argtypes = [ctypes.c_int]
    gdi32.GetStockObject.restype = wintypes.HGDIOBJ
    instance = kernel32.GetModuleHandleW(None)
    controls = {}
    callback_errors = []
    result = {"backend": "native", "copy_button_created": False, "copy_succeeded": False}

    def layout(hwnd):
        rectangle = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rectangle))
        width, height = max(rectangle.right, 450), max(rectangle.bottom, 350)
        positions = {"summary": (16, 12, width - 32, 102),
                     "label": (16, 120, width - 32, 22),
                     "details": (16, 146, width - 32, height - 222),
                     "status": (16, height - 66, width - 252, 48),
                     "copy": (width - 228, height - 56, 112, 32),
                     "close": (width - 106, height - 56, 90, 32)}
        for name, position in positions.items():
            if name in controls:
                user32.MoveWindow(controls[name], *position, True)

    @window_proc_type
    def procedure(hwnd, message_id, wparam, lparam):
        try:
            if message_id == 0x111:  # WM_COMMAND
                if (wparam & 0xFFFF) == COPY_BUTTON_ID:
                    try:
                        copy_text_to_clipboard(details, hwnd)
                        result["copy_succeeded"] = True
                        user32.SetWindowTextW(controls["status"], "Details copied. Paste them into a message or file to share with support.")
                    except Exception as error:
                        result["copy_error"] = str(error)
                        user32.SetWindowTextW(controls["status"], f"Copy failed: {error}")
                    if test_copy:
                        user32.PostMessageW(hwnd, 0x111, CLOSE_BUTTON_ID, 0)
                    return 0
                if (wparam & 0xFFFF) == CLOSE_BUTTON_ID:
                    user32.DestroyWindow(hwnd)
                    return 0
            elif message_id == 0x5:  # WM_SIZE
                layout(hwnd)
                return 0
            elif message_id == 0x10:  # WM_CLOSE
                user32.DestroyWindow(hwnd)
                return 0
            elif message_id == 0x2:  # WM_DESTROY
                user32.PostQuitMessage(0)
                return 0
        except Exception as error:
            callback_errors.append(error)
        return user32.DefWindowProcW(hwnd, message_id, wparam, lparam)

    class_name = "AutoScript.InstallationDiagnostics." + uuid.uuid4().hex
    definition = WindowClass(0, procedure, 0, 0, instance, None, None, 6, None, class_name)
    if not user32.RegisterClassW(ctypes.byref(definition)):
        raise OSError("Windows could not register the diagnostic window.")
    hwnd = None
    try:
        hwnd = user32.CreateWindowExW(0x10000, class_name, "AutoScript Installation Failed",
                                      0x00CF0000, -2147483648, -2147483648, 900, 680,
                                      None, None, instance, None)
        if not hwnd:
            raise OSError("Windows could not open the diagnostic window.")
        font = gdi32.GetStockObject(17)

        def control(name, kind, title, style=0, identity=0):
            value = user32.CreateWindowExW(0, kind, title, 0x50000000 | style, 0, 0, 1, 1,
                                          hwnd, identity or None, instance, None)
            if not value:
                raise OSError(f"Windows could not create diagnostic control: {name}")
            controls[name] = value
            user32.SendMessageW(value, 0x30, font, 1)
            return value

        control("summary", "STATIC", message)
        control("label", "STATIC", "Diagnostic details (you can copy and share these details):")
        edit = control("details", "EDIT", "", 0x00200000 | 0x00100000 | 0x00800000 | 0x10000 | 0x4 | 0x40 | 0x800, DETAILS_CONTROL_ID)
        user32.SendMessageW(edit, 0xC5, len(details) + 1, 0)
        user32.SetWindowTextW(edit, details.replace("\n", "\r\n"))
        control("status", "STATIC", "You choose whether and how to share the report. Nothing is sent automatically.")
        control("copy", "BUTTON", "Copy details", 0x10000, COPY_BUTTON_ID)
        result["copy_button_created"] = True
        control("close", "BUTTON", "Close", 0x10000 | 0x1, CLOSE_BUTTON_ID)
        layout(hwnd)
        user32.ShowWindow(hwnd, 5)
        user32.UpdateWindow(hwnd)
        if test_copy:
            # Explicit integration-test mode routes the same control command
            # as a Copy details click through the real native window procedure.
            user32.PostMessageW(hwnd, 0x111, COPY_BUTTON_ID, 0)
        message = wintypes.MSG()
        while True:
            status = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if status == 0:
                break
            if status == -1:
                raise OSError("Windows diagnostic message processing failed.")
            if not user32.IsDialogMessageW(hwnd, ctypes.byref(message)):
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        if callback_errors:
            raise callback_errors[0]
        return result
    finally:
        if hwnd:
            user32.DestroyWindow(hwnd)
        user32.UnregisterClassW(class_name, instance)
