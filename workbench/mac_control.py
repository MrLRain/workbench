"""macOS 本地控制。按应用进程和控件名操作，不读取输入框内容或剪贴板。"""
from __future__ import annotations

import ctypes as c
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from urllib.parse import urlencode


@lru_cache(maxsize=1)
def _ax():
    lib = c.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    ptr, num, err = c.c_void_p, c.c_long, c.c_int
    signatures = {
        "CFRetain": (ptr, ptr), "CFRelease": (None, ptr), "CFGetTypeID": (num, ptr),
        "CFStringCreateWithCString": (ptr, ptr, c.c_char_p, c.c_uint),
        "CFStringGetTypeID": (num,), "CFStringGetCString": (c.c_bool, ptr, c.c_char_p, num, c.c_uint),
        "CFArrayGetTypeID": (num,), "CFArrayGetCount": (num, ptr),
        "CFArrayGetValueAtIndex": (ptr, ptr, num),
        "AXUIElementCreateApplication": (ptr, err),
        "AXUIElementSetMessagingTimeout": (err, ptr, c.c_float),
        "AXUIElementCopyAttributeValue": (err, ptr, ptr, c.POINTER(ptr)),
        "AXUIElementSetAttributeValue": (err, ptr, ptr, ptr),
        "AXUIElementPerformAction": (err, ptr, ptr),
        "AXIsProcessTrusted": (c.c_bool,),
    }
    for name, (result, *args) in signatures.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    return lib


@contextmanager
def _owned(obj):
    try:
        yield obj
    finally:
        if obj:
            _ax().CFRelease(obj)


def _string(text):
    return _owned(_ax().CFStringCreateWithCString(None, text.encode(), 0x08000100))


def _attr(node, name):
    value = c.c_void_p()
    with _string(name) as key:
        if _ax().AXUIElementCopyAttributeValue(node, key, c.byref(value)):
            return _owned(None)
    return _owned(value.value)


def _text(node, name):
    lib = _ax()
    with _attr(node, name) as value:
        if value and lib.CFGetTypeID(value) == lib.CFStringGetTypeID():
            buf = c.create_string_buffer(1024)
            if lib.CFStringGetCString(value, buf, len(buf), 0x08000100):
                return buf.value.decode().strip()
    return ""


def _controls(node, budget, deadline, depth=0):
    """生成器暂停期间父级 CFArray 保持存活，借用的子节点只在循环内使用。"""
    lib = _ax()
    if depth > 30 or not budget[0] or time.monotonic() >= deadline:
        return
    budget[0] -= 1
    role = _text(node, "AXRole")
    if role in ("AXButton", "AXLink", "AXCheckBox", "AXRadioButton", "AXMenuButton",
                "AXPopUpButton", "AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"):
        if _text(node, "AXSubrole") == "AXSecureTextField":
            return
        label = _text(node, "AXTitle") or _text(node, "AXDescription") or _text(node, "AXPlaceholderValue")
        if label:
            yield node, role, label
    with _attr(node, "AXChildren") as children:
        if children and lib.CFGetTypeID(children) == lib.CFArrayGetTypeID():
            for i in range(lib.CFArrayGetCount(children)):
                if not budget[0] or time.monotonic() >= deadline:
                    break
                child = lib.CFArrayGetValueAtIndex(children, i)
                if child:
                    yield from _controls(child, budget, deadline, depth + 1)


def _front_pid():
    from AppKit import NSWorkspace
    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(front.processIdentifier()) if front else 0


def _focus(pid):
    if not pid or _front_pid() != pid:
        raise ValueError("前台应用已切换，停止输入。")


def _operate(pid, a):
    lib = _ax()
    with _owned(lib.AXUIElementCreateApplication(pid)) as app:
        lib.AXUIElementSetMessagingTimeout(app, 0.6)
        with _attr(app, "AXFocusedWindow") as window, ExitStack() as refs:
            if not window:
                raise ValueError("未找到当前窗口，请先打开目标页面。")
            labels = []
            match = None
            fields = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}
            for node, role, label in _controls(window, [500], time.monotonic() + 4):
                if a.op == "inspect":
                    labels.append(("输入框" if role in fields else "控件") + " · " + label[:80])
                    if len(labels) == 50:
                        break
                elif (role in fields) == (a.op == "fill") and label == (a.target or a.value):
                    if match is not None:
                        raise ValueError("发现多个同名控件，已停止。")
                    match = refs.enter_context(_owned(lib.CFRetain(node)))
            if a.op == "inspect":
                return f"{a.app} 当前窗口（最多 50 个）\n" + ("\n".join(labels) or "未找到有名称的控件。")
            if match is None:
                raise ValueError("没有匹配到唯一控件，请先用「查看控件」核对名称。")
            _focus(pid)
            if a.op == "click":
                with _string("AXPress") as key:
                    code = lib.AXUIElementPerformAction(match, key)
            else:
                with _string("AXValue") as key, _string(a.value) as value:
                    code = lib.AXUIElementSetAttributeValue(match, key, value)
            if code:
                raise ValueError("目标控件不支持该操作。")
            return f"{a.app} 已{'点击' if a.op == 'click' else '填写'}「{a.target or a.value}」"


def _keyboard(pid, a, keys):
    import Quartz as q
    if a.op == "type":
        lib = _ax()
        with _owned(lib.AXUIElementCreateApplication(pid)) as app, _attr(app, "AXFocusedUIElement") as field:
            if (not field or _text(field, "AXRole") not in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox")
                    or _text(field, "AXSubrole") == "AXSecureTextField"):
                raise ValueError("焦点不在可编辑的普通文本框内，已停止输入。")
    chunks = [a.value[i:i+10] for i in range(0, len(a.value), 10)] if a.op == "type" else [""]
    for part in chunks:
        _focus(pid)
        for down in (True, False):
            event = q.CGEventCreateKeyboardEvent(None, 0 if part else keys[a.value], down)
            if part:
                q.CGEventKeyboardSetUnicodeString(event, len(part.encode("utf-16-le")) // 2, part)
            else:
                flags = q.kCGEventFlagMaskCommand if a.value.startswith("cmd+") else (
                    q.kCGEventFlagMaskShift if a.value.startswith("shift+") else 0)
                q.CGEventSetFlags(event, flags)
            q.CGEventPostToPid(pid, event)
        time.sleep(0.035)
    return f"{a.app} 已发送" + (f" {len(a.value)} 个字符" if a.op == "type" else f" {a.value}")


def windows():
    import Quartz as q
    rows = q.CGWindowListCopyWindowInfo(
        q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements, 0) or []
    titles = []
    for row in rows:
        if row.get("kCGWindowLayer") != 0 or not row.get("kCGWindowOwnerName"):
            continue
        title = row.get("kCGWindowName")
        titles.append(str(row["kCGWindowOwnerName"]) + (" · " + str(title)[:100] if title else ""))
    return "当前桌面窗口（系统可能隐藏标题）\n" + ("\n".join(titles[:40]) or "未获取到窗口。")


def perform(a, apps, keys, previous=""):
    import Quartz as q
    from AppKit import NSWorkspace

    if a.op == "windows":
        return windows()
    bundle = apps[a.app]
    cmd = ["/usr/bin/open", "-b", bundle]
    if a.op == "browse":
        cmd.append(a.value)
    elif a.op == "search":
        cmd.append("https://www.bing.com/search?" + urlencode({"q": a.value}))
    elif a.op != "open" and (not _ax().AXIsProcessTrusted() or
                              (a.op in ("type", "key") and not q.CGPreflightPostEventAccess())):
        raise ValueError("请在「系统设置 → 隐私与安全性 → 辅助功能」允许 Workbench，然后重新打开应用。")

    space = NSWorkspace.sharedWorkspace()
    front = space.frontmostApplication()
    if previous == a.app and a.op not in ("open", "browse", "search") and (
            not front or front.bundleIdentifier() != bundle):
        raise ValueError("前台应用已切换，停止后续操作。")
    if a.op in ("open", "browse", "search") or not front or front.bundleIdentifier() != bundle:
        if subprocess.run(cmd, capture_output=True, timeout=8).returncode:
            raise ValueError(f"未能打开 {a.app}，请确认应用已安装。")
        for _ in range(60):
            front = space.frontmostApplication()
            if front and front.bundleIdentifier() == bundle:
                break
            time.sleep(0.1)
        else:
            raise ValueError(f"{a.app} 未切换到前台，已停止。")
    pid = int(front.processIdentifier())
    time.sleep(0.35)
    _focus(pid)
    if a.op in ("open", "browse", "search"):
        return f"已打开 {a.app}" if a.op == "open" else f"已在 {a.app} 发起{'搜索' if a.op == 'search' else '网页访问'}"
    if a.op in ("type", "key"):
        return _keyboard(pid, a, keys)
    return _operate(pid, a)


def screen_capture_jpeg(max_width: int = 1280, quality: int = 55) -> bytes | None:
    """全屏截屏 → JPEG bytes（画中画监看用）。

    只读操作，不影响当前桌面：不抢焦点、不改任何窗口状态。
    未授予「屏幕录制」权限时返回 None（调用方降级为授权指引，不硬推黑图）；
    任何失败也返回 None——截屏失败绝不能影响正在执行的电脑操作。
    """
    import Quartz as q
    import AppKit as ak

    if sys.platform != "darwin":
        return None
    try:
        if not q.CGPreflightScreenCaptureAccess():
            return None
        cgimg = q.CGWindowListCreateImage(
            q.CGRectNull, q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID
        )
        if not cgimg:
            return None
        width = int(q.CGImageGetWidth(cgimg))
        scale = min(1.0, max_width / width) if width else 1.0
        rep = ak.NSBitmapImageRep.alloc().initWithCGImage_(cgimg)
        if scale < 1.0:
            # Retina 2x 截屏先按比例缩到 max_width，再编码
            target = ak.NSImage.alloc().initWithSize_((width, int(q.CGImageGetHeight(cgimg))))
            target.addRepresentation_(rep)
            new_w, new_h = int(width * scale), int(q.CGImageGetHeight(cgimg) * scale)
            scaled = ak.NSImage.alloc().initWithSize_((new_w, new_h))
            scaled.lockFocus()
            target.drawInRect_fromRect_operation_fraction_(
                ak.NSMakeRect(0, 0, new_w, new_h), ak.NSZeroRect,
                ak.NSCompositingOperationCopy, 1.0)
            scaled.unlockFocus()
            rep = ak.NSBitmapImageRep.imageRepWithData_(scaled.TIFFRepresentation())
        jpeg = rep.representationUsingType_properties_(
            ak.NSBitmapImageFileTypeJPEG, {ak.NSImageCompressionFactor: quality / 100.0}
        )
        return bytes(jpeg) if jpeg else None
    except Exception:
        return None


def screen_capture_permitted() -> bool:
    """屏幕录制权限预检（PiP 面板据此显示授权指引而非黑图）。"""
    if sys.platform != "darwin":
        return False
    try:
        import Quartz as q

        return bool(q.CGPreflightScreenCaptureAccess())
    except Exception:
        return False
