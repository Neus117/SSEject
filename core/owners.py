"""谁在占用这个卷：枚举系统句柄，把"设备正在使用中"变成具体进程名。

**为什么需要这个**：系统拒绝安全移除时只告诉你"设备仍在使用中"（veto 名字是设备路径，
不是进程），用户拿不到任何可操作的信息。Windows 没有公开"谁占用了这个卷"的 API，
资源管理器自己也不说明 —— Sysinternals `handle.exe` 的做法是枚举**全部系统句柄**，
挑出指向该卷设备对象（``\\Device\\HarddiskVolumeN``）的句柄，再反查 PID。

做法（两趟，避免对上万个句柄逐个查名字）：

1. 先打开一个自己知道的文件句柄（``C:\\``），在句柄表里找到它，**学出 File 类型的
   ObjectTypeIndex**；
2. 再扫一遍：只对 ``ObjectTypeIndex == File`` 的句柄做 ``DuplicateHandle`` + ``NtQueryObject``
   —— 这一步很关键，对管道/同步对象的 ``NtQueryObject`` 会**卡死**，而文件对象一定秒回。

权限：``NtQuerySystemInformation`` 本身不需要管理员，但 ``OpenProcess(PROCESS_DUP_HANDLE)``
对**其他用户的提权进程**会被拒绝 —— 那就跳过它，报告能找到的那些。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from . import i18n

IS_WINDOWS = os.name == "nt"

#: ``NtQuerySystemInformation`` 的 SystemInformationClass
SYSTEM_EXTENDED_HANDLE_INFORMATION = 64

STATUS_SUCCESS = 0
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
STATUS_BUFFER_OVERFLOW = 0x80000005

PROCESS_DUP_HANDLE = 0x0040
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
DUPLICATE_SAME_ACCESS = 0x0002
FILE_TYPE_ANY = 0

#: ``SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX`` 在 x64 上的字段偏移（结构稳定，Win8~Win11 相同）
_OFF_OBJECT = 0
_OFF_PID = 8
_OFF_HANDLE = 16
_OFF_TYPE_INDEX = 30
_ENTRY_SIZE = 40
_HEADER_SIZE = 16  # 两个 ULONG_PTR：NumberOfHandles / Reserved


def _ntdll():
    return ctypes.WinDLL("ntdll", use_last_error=True)


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


_QUERY_INFO = None


def _query_info():
    global _QUERY_INFO
    if _QUERY_INFO is None:
        ntdll = _ntdll()
        fn = ntdll.NtQuerySystemInformation
        fn.argtypes = [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                       ctypes.POINTER(wintypes.ULONG)]
        fn.restype = wintypes.LONG
        _QUERY_INFO = fn
    return _QUERY_INFO


_QUERY_OBJECT = None


def _query_object():
    global _QUERY_OBJECT
    if _QUERY_OBJECT is None:
        ntdll = _ntdll()
        fn = ntdll.NtQueryObject
        fn.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                       wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
        fn.restype = wintypes.LONG
        _QUERY_OBJECT = fn
    return _QUERY_OBJECT


def _snapshot() -> Optional[bytes]:
    """整份句柄表快照；失败返回 None。缓冲区从 1 MB 起按需翻倍。"""
    size = 1 << 20
    while size <= (96 << 20):
        buffer = ctypes.create_string_buffer(size)
        returned = wintypes.ULONG(0)
        status = _query_info()(SYSTEM_EXTENDED_HANDLE_INFORMATION, buffer, size,
                               ctypes.byref(returned))
        if status == STATUS_SUCCESS:
            return buffer.raw[:int(returned.value) or size]
        if status & 0xFFFFFFFF != STATUS_INFO_LENGTH_MISMATCH:
            return None
        size <<= 1
    return None


def _entries(raw: bytes):
    """逐个产出 (pid, handle_value, type_index)；只解析，不碰句柄。"""
    count = int.from_bytes(raw[0:8], "little")
    pid_off = _HEADER_SIZE + _OFF_PID
    handle_off = _HEADER_SIZE + _OFF_HANDLE
    type_off = _HEADER_SIZE + _OFF_TYPE_INDEX
    limit = min(len(raw) - _ENTRY_SIZE, _HEADER_SIZE + count * _ENTRY_SIZE)
    offset = _HEADER_SIZE
    while offset <= limit:
        pid = int.from_bytes(raw[pid_off:pid_off + 8], "little")
        handle = int.from_bytes(raw[handle_off:handle_off + 8], "little")
        type_index = int.from_bytes(raw[type_off:type_off + 2], "little")
        if pid:
            yield pid, handle, type_index
        offset += _ENTRY_SIZE
        pid_off += _ENTRY_SIZE
        handle_off += _ENTRY_SIZE
        type_off += _ENTRY_SIZE


def _open_probe_handle() -> int:
    """打开 ``C:\\`` 的空句柄（不需要访问权限），用来学出 File 类型的索引。"""
    kernel32 = _kernel32()
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW("C:\\", 0, 0x7, None, 3, 0x02000000, None)
    invalid = ctypes.c_void_p(-1).value
    if not handle or int(handle) == invalid:
        return 0
    return int(handle)


def _close_handle(handle: int) -> None:
    if handle:
        _kernel32().CloseHandle(wintypes.HANDLE(handle))


def _file_type_index(raw: bytes, probe_handle: int) -> Optional[int]:
    """在快照里找到自己的探针句柄，返回它的 ``ObjectTypeIndex``（即 File 类型）。"""
    if not probe_handle:
        return None
    me = os.getpid()
    for pid, handle_value, type_index in _entries(raw):
        if pid == me and handle_value == probe_handle:
            return type_index
    return None


FILE_TYPE_DISK = 1
FILE_TYPE_CHAR = 2
FILE_TYPE_PIPE = 3


def _get_file_type(handle: int) -> int:
    """``GetFileType``：管道是 3，磁盘/卷/目录是 1。**它永不阻塞**，用来挡掉管道。"""
    kernel32 = _kernel32()
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    try:
        return int(kernel32.GetFileType(wintypes.HANDLE(handle)))
    except Exception:  # pragma: no cover
        return 0


def _object_name(handle: int) -> str:
    """``NtQueryObject(ObjectNameInformation)``；只对文件句柄调用（不会卡）。"""
    size = 1024
    for _ in range(4):
        buffer = ctypes.create_string_buffer(size)
        returned = wintypes.ULONG(0)
        status = _query_object()(wintypes.HANDLE(handle), 1, buffer, size,
                                 ctypes.byref(returned))
        if status == STATUS_SUCCESS or status == STATUS_BUFFER_OVERFLOW:
            # UNICODE_STRING { USHORT Length; USHORT Maximum; PWSTR Buffer; }
            length = int.from_bytes(buffer.raw[0:2], "little")
            if not length:
                return ""
            pointer = int.from_bytes(buffer.raw[8:16], "little")
            if pointer:
                return ctypes.wstring_at(pointer, length // 2)
            return ""
        if status & 0xFFFFFFFF != STATUS_INFO_LENGTH_MISMATCH:
            return ""
        size <<= 1
    return ""


def volume_devices(letters: Iterable[str]) -> Dict[str, str]:
    """盘符 → 设备对象路径（``H:`` → ``\\\\Device\\\\HarddiskVolume6``）。"""
    kernel32 = _kernel32()
    kernel32.QueryDosDeviceW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.QueryDosDeviceW.restype = wintypes.DWORD
    result: Dict[str, str] = {}
    for raw in letters:
        letter = (raw or "").strip(":\\").upper()[:1]
        if not letter.isalpha():
            continue
        buffer = ctypes.create_unicode_buffer(260)
        if kernel32.QueryDosDeviceW(f"{letter}:", buffer, 260):
            target = (buffer.value or "").strip()
            if target.upper().startswith("\\DEVICE\\"):
                result[letter] = target
    return result


def _process_path(pid: int) -> str:
    kernel32 = _kernel32()
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                    wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return buffer.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class Holder:
    """一个占用者：进程名、PID、可执行文件全路径（拿不到路径时为空串）。"""

    pid: int
    name: str
    path: str


#: 这些进程不该建议用户强杀：杀 csrss/lsass 会直接重启，杀 svchost 会拖垮一批服务
CRITICAL_PROCESSES = {
    "system", "system idle process", "registry", "smss.exe", "csrss.exe",
    "wininit.exe", "services.exe", "lsass.exe", "winlogon.exe", "svchost.exe",
}


def _is_critical(holder: Holder) -> bool:
    return holder.pid <= 4 or holder.name.lower() in CRITICAL_PROCESSES


def holders(device_paths: Iterable[str], timeout: float = 1.5) -> List[Holder]:
    """返回占用这些设备对象的进程 ``[(pid, exe 名)]``（共享同一卷的句柄也算）。

    ``timeout`` 是硬预算：句柄表可能有十万条，超时就带着已找到的结果返回。
    """
    if not IS_WINDOWS:
        return []
    prefixes = tuple(path.upper() for path in device_paths if path)
    if not prefixes:
        return []
    # 探针句柄必须先开、再拍快照 —— 否则快照里没有它，学不出 File 类型索引
    probe_handle = _open_probe_handle()
    try:
        raw = _snapshot()
        if not raw:
            return []
        file_type = _file_type_index(raw, probe_handle)
    finally:
        _close_handle(probe_handle)
    if file_type is None:
        return []

    kernel32 = _kernel32()
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                         ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                         wintypes.BOOL, wintypes.DWORD]
    kernel32.DuplicateHandle.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    current = kernel32.GetCurrentProcess()
    me = os.getpid()

    opened: Dict[int, int] = {}
    found: Dict[int, str] = {}
    deadline = time.monotonic() + timeout
    scanned = 0
    try:
        for pid, handle_value, type_index in _entries(raw):
            if type_index != file_type or pid == me:
                continue
            # 句柄表可能有十万条：每 256 条看一次预算，不能只在开进程时看
            scanned += 1
            if scanned & 0xFF == 0 and time.monotonic() >= deadline:
                break
            if pid not in opened:
                process = kernel32.OpenProcess(PROCESS_DUP_HANDLE, False, pid)
                opened[pid] = int(process or 0)
            process = opened.get(pid) or 0
            if not process:
                continue
            duplicate = wintypes.HANDLE()
            if not kernel32.DuplicateHandle(wintypes.HANDLE(process),
                                            wintypes.HANDLE(handle_value), current,
                                            ctypes.byref(duplicate), 0, False,
                                            DUPLICATE_SAME_ACCESS):
                continue
            try:
                # NtQueryObject 在管道句柄上会**永久阻塞**（管道也是 File 类型），
                # 先用 GetFileType 挡掉：不是磁盘（卷/目录）就不查名字
                if _get_file_type(int(duplicate.value)) != FILE_TYPE_DISK:
                    continue
                name = _object_name(int(duplicate.value))
            finally:
                kernel32.CloseHandle(duplicate)
            if name and name.upper().startswith(prefixes):
                found.setdefault(pid, name)
    finally:
        for process in opened.values():
            if process:
                kernel32.CloseHandle(wintypes.HANDLE(process))

    result: List[Holder] = []
    for pid in found:
        path = _process_path(pid)
        name = os.path.basename(path) if path else f"PID {pid}"
        result.append(Holder(pid=pid, name=name, path=path))
    result.sort(key=lambda item: (item.name.lower(), item.pid))
    return result


#: 最多点名几个进程（再多用户也读不完）
MAX_LISTED = 6


def _line_zh(holder: Holder) -> str:
    path = holder.path or "路径不可用（权限不足）"
    return f"{holder.name}（PID {holder.pid}）\n  {path}"


def _line_en(holder: Holder) -> str:
    path = holder.path or "path unavailable (insufficient rights)"
    return f"{holder.name} (PID {holder.pid})\n  {path}"


def _render(owners: List[Holder]) -> str:
    """多行文本：每个占用者一行名字 + 一行完整路径，末尾给可直接粘贴的结束命令。"""
    listed = owners[:MAX_LISTED]
    extra = len(owners) - len(listed)
    killable = [holder for holder in listed if not _is_critical(holder)]
    critical = [holder for holder in listed if _is_critical(holder)]
    zh = i18n.language() == "zh"
    parts: List[str] = []
    head = "占用者：" if zh else "Held by:"
    body = "\n".join((_line_zh if zh else _line_en)(holder) for holder in listed)
    if extra > 0:
        body += (f"\n…… 另有 {extra} 个进程" if zh else f"\n... and {extra} more")
    parts.append(head + "\n" + body)
    if killable:
        ids = ",".join(str(holder.pid) for holder in killable)
        if zh:
            parts.append("关闭它们的 PowerShell 命令（强制结束会丢失未保存的数据）：\n"
                         f"Stop-Process -Id {ids} -Force")
        else:
            parts.append("PowerShell command to close them "
                         "(force-quitting loses unsaved data):\n"
                         f"Stop-Process -Id {ids} -Force")
    if critical:
        names = "、".join(sorted({holder.name for holder in critical})) if zh else \
            ", ".join(sorted({holder.name for holder in critical}))
        parts.append(f"{names} 是系统进程，不建议强制结束：等它自己释放，或重启后再弹。"
                     if zh else
                     f"{names} is a system process; do not force-quit it. Wait for it to "
                     f"release the volume, or reboot and eject again.")
    return "\n\n".join(parts)


def find(letters: Iterable[str], timeout: float = 1.5) -> List[Holder]:
    """查出占着这些盘符的进程；查不到返回空列表（任何异常都吃掉）。"""
    devices = volume_devices(letters)
    if not devices:
        return []
    # 句柄枚举里任何一次系统调用都不允许拖住弹出流程：整体再套一层线程超时
    box: Dict[str, List[Holder]] = {}

    def run() -> None:
        try:
            box["owners"] = holders(devices.values(), timeout=timeout)
        except Exception:  # noqa: BLE001 - 查占用失败绝不能影响弹出流程本身
            box["owners"] = []

    worker = threading.Thread(target=run, name="qfe-owners", daemon=True)
    worker.start()
    worker.join(timeout + 0.5)
    return list(box.get("owners") or [])


def describe(letters: Iterable[str], timeout: float = 1.5) -> str:
    """说清谁占着这些盘符（可整段复制）；查不到返回空串（调用方退回通用文案）。"""
    found = find(letters, timeout=timeout)
    return _render(found) if found else ""


def is_critical(holder: Holder) -> bool:
    return _is_critical(holder)


def killable(found: Iterable[Holder]) -> List[Holder]:
    """能安全建议结束的那些（排除系统/自身进程）。"""
    me = os.getpid()
    return [holder for holder in found if holder.pid != me and not _is_critical(holder)]


def terminate(found: Iterable[Holder]) -> Tuple[List[Holder], List[Holder]]:
    """结束这些进程；返回 (已结束, 失败)。**调用方必须已经过用户确认。**"""
    killed: List[Holder] = []
    failed: List[Holder] = []
    if not IS_WINDOWS:
        return killed, list(found)
    kernel32 = _kernel32()
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    for holder in found:
        if _is_critical(holder) or holder.pid == os.getpid():
            failed.append(holder)
            continue
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, holder.pid)
        if not handle:
            failed.append(holder)
            continue
        try:
            if kernel32.TerminateProcess(handle, 1):
                killed.append(holder)
            else:
                failed.append(holder)
        finally:
            kernel32.CloseHandle(handle)
    return killed, failed
