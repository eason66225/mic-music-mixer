"""
只錄「指定程式」的聲音（Windows 10 2004+ / Windows 11 內建的 Process Loopback）。
不需要改任何音效設定，使用者照常從喇叭/耳機聽到該程式的聲音。
純 ctypes 實作，不需要額外套件。
"""

import ctypes
import threading
import time
from ctypes import wintypes, POINTER, byref, c_void_p, c_uint32, c_uint64, c_long

import numpy as np

ole32 = ctypes.OleDLL("ole32")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
mmdevapi = ctypes.OleDLL("Mmdevapi")

HRESULT = c_long


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, s):
        super().__init__()
        ole32.CLSIDFromString(s, byref(self))

    def __eq__(self, o):
        return bytes(self) == bytes(o)


IID_IUnknown = GUID("{00000000-0000-0000-C000-000000000046}")
IID_IAgileObject = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
IID_IActivateHandler = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
IID_IAudioClient = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
IID_IAudioCaptureClient = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD)]


class ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [("ActivationType", wintypes.DWORD),     # 1 = PROCESS_LOOPBACK
                ("TargetProcessId", wintypes.DWORD),
                ("ProcessLoopbackMode", wintypes.DWORD)]  # 0 = 包含子程序


class BLOB(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", c_void_p)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", wintypes.WORD), ("r1", wintypes.WORD), ("r2", wintypes.WORD),
                ("r3", wintypes.WORD), ("blob", BLOB)]


def _method(obj, index, restype, *argtypes):
    """取得 COM 介面第 index 個方法"""
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    fn = proto(vtbl[index])
    return lambda *a: fn(obj, *a)


def _check(hr, what):
    if hr < 0:
        raise OSError(f"{what} 失敗 (0x{hr & 0xFFFFFFFF:08X})")


# ---- 完成通知物件 (IActivateAudioInterfaceCompletionHandler + IAgileObject)
_QI = ctypes.WINFUNCTYPE(HRESULT, c_void_p, POINTER(GUID), POINTER(c_void_p))
_ADDREF = ctypes.WINFUNCTYPE(wintypes.ULONG, c_void_p)
_DONE = ctypes.WINFUNCTYPE(HRESULT, c_void_p, c_void_p)


class _Handler:
    def __init__(self):
        self.event = threading.Event()

        def qi(this, riid, ppv):
            if riid.contents in (IID_IUnknown, IID_IAgileObject, IID_IActivateHandler):
                ppv[0] = this
                return 0
            ppv[0] = None
            return 0x80004002 - 0x100000000   # E_NOINTERFACE

        self._fns = (_QI(qi), _ADDREF(lambda t: 1), _ADDREF(lambda t: 1),
                     _DONE(lambda t, op: (self.event.set(), 0)[1]))
        self._vtbl = (c_void_p * 4)(*[ctypes.cast(f, c_void_p) for f in self._fns])
        self._obj = ctypes.pointer(ctypes.cast(self._vtbl, c_void_p))

    @property
    def ptr(self):
        return ctypes.cast(self._obj, c_void_p)


# ---- 找程式
class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", c_void_p),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, POINTER(PROCESSENTRY32W)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]


def list_processes():
    snap = kernel32.CreateToolhelp32Snapshot(2, 0)
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    procs = []
    ok = kernel32.Process32FirstW(snap, byref(entry))
    while ok:
        procs.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile.lower()))
        ok = kernel32.Process32NextW(snap, byref(entry))
    kernel32.CloseHandle(snap)
    return procs


def find_root_pid(exe_name):
    """找到某程式的主程序（父程序不是同一個 exe 的那個；有多個時選子程序最多的）"""
    exe_name = exe_name.lower()
    procs = list_processes()
    pids = {p for p, _, n in procs if n == exe_name}
    roots = [p for p, pp, n in procs if n == exe_name and pp not in pids]
    if not roots:
        return None
    count = {r: sum(1 for _, pp, _ in procs if pp == r) for r in roots}
    return max(roots, key=count.get)


# ---- 擷取
_KEEP_ALIVE = []


class ProcessCapture:
    """持續錄某個程式的聲音；程式沒開會一直等，重開也會自動接上。
    callback(float32 mono 44.1kHz 陣列)"""

    RATE = 44100

    def __init__(self, exe_name, callback):
        self.exe_name = exe_name
        self.callback = callback
        self.running = False
        self.status = "等待中"
        self.glitches = 0          # 漏音次數
        self.reconnects = 0        # 自動重新連線次數
        self.thread = None
        self.current_pid = None
        self.latest_pid = None

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        threading.Thread(target=self._watch, daemon=True).start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)

    def _watch(self):
        """另一個執行緒負責找程式（掃描程式清單很慢，不能卡住錄音）"""
        while self.running:
            self.latest_pid = find_root_pid(self.exe_name)
            time.sleep(2)

    def _run(self):
        ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        first = True
        while self.running:
            pid = find_root_pid(self.exe_name)
            self.latest_pid = pid
            if pid is None:
                self.status = f"找不到 {self.exe_name}（請打開它）"
                time.sleep(1.5)
                continue
            if not first:
                self.reconnects += 1
            first = False
            try:
                self.current_pid = pid
                self._capture(pid)
            except Exception as e:
                self.status = f"擷取錯誤，重新連線中：{e}"
                time.sleep(0.5)

    def _capture(self, pid):
        params = ACTIVATION_PARAMS(1, pid, 0)
        pv = PROPVARIANT()
        pv.vt = 65  # VT_BLOB
        pv.blob.cbSize = ctypes.sizeof(params)
        pv.blob.pBlobData = ctypes.cast(byref(params), c_void_p)

        handler = _Handler()
        _KEEP_ALIVE.append(handler)    # Windows 之後可能還會呼叫它，不能被回收（否則閃退）
        del _KEEP_ALIVE[:-8]
        op = c_void_p()
        mmdevapi.ActivateAudioInterfaceAsync(
            ctypes.c_wchar_p("VAD\\Process_Loopback"), byref(IID_IAudioClient),
            byref(pv), handler.ptr, byref(op))
        if not handler.event.wait(5):
            raise OSError("啟用逾時")
        hr_act, client = HRESULT(), c_void_p()
        _check(_method(op, 3, HRESULT, POINTER(HRESULT), POINTER(c_void_p))(byref(hr_act), byref(client)),
               "GetActivateResult")
        _check(hr_act.value, "啟用程式音訊擷取")
        _method(op, 2, wintypes.ULONG)()

        wfx = WAVEFORMATEX(1, 2, self.RATE, self.RATE * 4, 4, 16, 0)
        flags = 0x00020000 | 0x00040000 | 0x80000000 | 0x08000000  # LOOPBACK|EVENT|AUTOCONVERT|SRC_DEFAULT_QUALITY
        _check(_method(client, 3, HRESULT, ctypes.c_int, wintypes.DWORD, ctypes.c_longlong,
                       ctypes.c_longlong, POINTER(WAVEFORMATEX), c_void_p)(0, flags, 2000000, 0, byref(wfx), None),
               "Initialize")
        event = kernel32.CreateEventW(None, False, False, None)
        _check(_method(client, 13, HRESULT, wintypes.HANDLE)(event), "SetEventHandle")
        cap = c_void_p()
        _check(_method(client, 14, HRESULT, POINTER(GUID), POINTER(c_void_p))(
            byref(IID_IAudioCaptureClient), byref(cap)), "GetService")

        get_buf = _method(cap, 3, HRESULT, POINTER(c_void_p), POINTER(c_uint32), POINTER(wintypes.DWORD),
                          POINTER(c_uint64), POINTER(c_uint64))
        rel_buf = _method(cap, 4, HRESULT, c_uint32)
        next_size = _method(cap, 5, HRESULT, POINTER(c_uint32))
        _check(_method(client, 10, HRESULT)(), "Start")
        self.status = f"正在擷取 {self.exe_name} 的聲音"

        last_packet = time.time()
        try:
            while self.running:
                kernel32.WaitForSingleObject(event, 100)
                n = c_uint32()
                while True:
                    _check(next_size(byref(n)), "讀取")       # 裝置變動等錯誤 → 丟出例外 → 自動重新連線
                    if not n.value:
                        break
                    data, frames, fl = c_void_p(), c_uint32(), wintypes.DWORD()
                    _check(get_buf(byref(data), byref(frames), byref(fl), None, None), "讀取")
                    last_packet = time.time()
                    cnt = frames.value
                    if fl.value & 1:                     # DATA_DISCONTINUITY = 漏音
                        self.glitches += 1
                    if fl.value & 2 or not data.value:   # SILENT
                        mono = np.zeros(cnt, np.float32)
                    else:
                        raw = np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_int16)), (cnt * 2,))
                        mono = raw.reshape(-1, 2).astype(np.float32).mean(axis=1) / 32768.0
                    rel_buf(cnt)
                    self.callback(mono)
                if self.latest_pid != pid:                # 程式關掉/重開 → 重新接上
                    break
                if time.time() - last_packet > 1.5:       # 太久沒資料（卡住了）→ 重新接上
                    break
        finally:
            _method(client, 11, HRESULT)()
            _method(cap, 2, wintypes.ULONG)()
            _method(client, 2, wintypes.ULONG)()
            kernel32.CloseHandle(event)
