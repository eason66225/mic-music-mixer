"""
麥克風音樂混音器 Mic Music Mixer（全自動 + 快捷鍵版）

開啟就自動運作，不用改任何 Windows 音效設定：
  • 直接錄「瀏覽器」這個程式的聲音（你照常從耳機聽 YouTube）
  • 混上你的麥克風，送到 Steam 內建的虛擬麥克風
  • Discord / 遊戲把麥克風選成「Steam Streaming Microphone」即可

  你的麥克風 ──┐
  YouTube ─────┼─► 混音 ─► Steam Streaming Microphone ─► Discord / 遊戲
  音樂檔 ──────┘

快捷鍵（在遊戲中也能用）:
  按住 V + F1～F10  播放你拖到 F1～F10 格子裡的歌（每首只播一次；再按＝從頭重播）
  按住 V + F12      即時變聲 開 / 關
  （單按 F 鍵不受影響，照常給遊戲 / 其他程式用）
"""

import os
import json
import socket
import struct
import subprocess
import queue
import ctypes
import threading
import time
import winsound
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from ctypes import wintypes

import numpy as np
import sounddevice as sd
import soundfile as sf

from process_loopback import ProcessCapture, find_root_pid

RATE = 44100          # Steam 虛擬麥克風的正確格式：44.1kHz 單聲道
BLOCK = 441
AUDIO_EXT = (".mp3", ".wav", ".flac", ".ogg", ".aiff", ".aif")
STEAM_MIC_SINK = "Speakers (Steam Streaming Microphone Wave)"   # 必須用 WDM-KS 直寫，否則會變音
SETTINGS = os.path.join(os.path.expanduser("~"), ".mic_music_mixer.json")
VOICE_DIR = os.path.join(os.path.expanduser("~"), "Documents", "MicMixerVoice")   # 變聲模型與執行環境
VOICES = [("習主席", "xi"), ("女聲 kiki", "kiki")]          # （顯示名稱, 模型名稱：xi＝rvc/model.pth，其他＝rvc/voices/<名稱>/）
VOICE_PITCH = {"xi": 0, "kiki": 12}                         # 各聲音預設變調（男生用女聲要升約 12 個半音）

SOURCES = [("Google Chrome", "chrome.exe"), ("Microsoft Edge", "msedge.exe"),
           ("Firefox", "firefox.exe"), ("Brave", "brave.exe"), ("Opera", "opera.exe"),
           ("Opera GX", "opera_gx.exe"), ("Vivaldi", "vivaldi.exe"), ("Spotify", "spotify.exe")]


# ---------------------------------------------------------------- 工具
class Fifo:
    def __init__(self, target=RATE * 80 // 1000, cap=RATE * 3 // 10):
        self.buf = np.zeros(0, np.float32)
        self.lock = threading.Lock()
        self.target, self.cap = target, cap
        self.primed = False
        self.underruns = 0

    def push(self, x):
        with self.lock:
            self.buf = np.concatenate([self.buf, x.astype(np.float32)])
            if len(self.buf) > self.cap:
                self.buf = self.buf[-self.target:]

    def pull(self, n):
        with self.lock:
            out = np.zeros(n, np.float32)
            if not self.primed:
                if len(self.buf) < self.target:
                    return out
                self.primed = True
            k = min(n, len(self.buf))
            out[:k] = self.buf[:k]
            self.buf = self.buf[k:]
            if k < n:
                self.primed = False
                self.underruns += 1
            return out

    def clear(self):
        with self.lock:
            self.buf = np.zeros(0, np.float32)
            self.primed = False


def load_audio(path):
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if sr != RATE:
        n = int(len(mono) * RATE / sr)
        mono = np.interp(np.linspace(0, len(mono) - 1, n), np.arange(len(mono)), mono)
    return np.ascontiguousarray(mono, dtype=np.float32)


def find_device(name, kind, api="Windows WDM-KS"):
    apis = sd.query_hostapis()
    key = "max_output_channels" if kind == "out" else "max_input_channels"
    for i, d in enumerate(sd.query_devices()):
        if d["name"] == name and d[key] > 0 and apis[d["hostapi"]]["name"] == api:
            return i
    return None


def mme_devices(kind):
    apis = sd.query_hostapis()
    key = "max_output_channels" if kind == "out" else "max_input_channels"
    return [(d["name"], i) for i, d in enumerate(sd.query_devices())
            if d[key] > 0 and apis[d["hostapi"]]["name"] == "MME" and "Steam Streaming" not in d["name"]
            and "對應表" not in d["name"] and "Mapper" not in d["name"]]


# ---------------------------------------------------------------- 全域快捷鍵
class Hotkeys(threading.Thread):
    """按住 V 再按 F1～F10 觸發（用低階鍵盤掛鉤，因為 RegisterHotKey 不能拿 V 當組合鍵）"""
    VK_V = 0x56
    VK_F1, VK_F10, VK_F12 = 0x70, 0x79, 0x7B

    def __init__(self, out_queue):
        super().__init__(daemon=True)
        self.q = out_queue
        self.failed = []
        self.v_held = False
        self.f_down = set()

    def on_key(self, vk, is_down, is_up):
        """回傳 True 表示這個按鍵要吞掉（不傳給遊戲）"""
        if vk == self.VK_V:
            if is_down:
                self.v_held = True
            elif is_up:
                self.v_held = False
            return False                          # V 本身照常傳出去
        if self.VK_F1 <= vk <= self.VK_F10 or vk == self.VK_F12:
            if is_down and (self.v_held or vk in self.f_down):
                if vk not in self.f_down:         # 按住不重複觸發
                    self.f_down.add(vk)
                    self.q.put(f"F{vk - self.VK_F1 + 1}")
                return True
            if is_up and vk in self.f_down:
                self.f_down.discard(vk)
                return True
        return False

    def run(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32")
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        def proc(code, wparam, lparam):
            if code == 0:
                try:
                    k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if self.on_key(k.vkCode, wparam in (0x100, 0x104), wparam in (0x101, 0x105)):
                        return 1
                except Exception:
                    pass
            return user32.CallNextHookEx(None, code, wparam, lparam)

        self._proc = HOOKPROC(proc)               # 保留參照，避免被回收
        self.hook = user32.SetWindowsHookExW(13, self._proc, kernel32.GetModuleHandleW(None), 0)   # WH_KEYBOARD_LL
        if not self.hook:
            self.failed.append("V + F1～F10")
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass


# ---------------------------------------------------------------- 即時變聲（背景服務）
class VoiceClient:
    """在背景啟動變聲服務（MicMixerVoice 資料夾裡的 vc_server.py），用本機連線傳送麥克風聲音、收回變聲後的聲音"""

    def __init__(self, folder, on_audio, voice="xi"):
        self.folder, self.on_audio, self.voice = folder, on_audio, voice
        self.status, self.ready, self.alive = "啟動變聲服務中…", False, True
        self.sock = self.proc = None
        self.pitch = 0.0
        self.q = queue.Queue(maxsize=300)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        py = os.path.join(self.folder, "venv", "Scripts", "python.exe")
        script = os.path.join(self.folder, "vc_server.py")
        if not (os.path.isfile(py) and os.path.isfile(script)):
            self.status = "✖ 找不到變聲模型（" + self.folder + "）"
            return
        with socket.socket() as t:                                    # 找一個沒人用的連接埠
            t.bind(("127.0.0.1", 0))
            port = t.getsockname()[1]
        try:
            log = open(os.path.join(self.folder, "vc_server.log"), "w", encoding="utf-8")
            self.proc = subprocess.Popen([py, script, str(port), self.voice], cwd=self.folder, stdout=log, stderr=log,
                                         stdin=subprocess.DEVNULL, creationflags=0x08000000)   # 不開視窗
        except Exception as e:
            self.status = f"✖ 無法啟動變聲服務：{e}"
            return
        for _ in range(600):                                          # 最多等 60 秒
            if not self.alive or self.proc.poll() is not None:
                break
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                threading.Event().wait(0.1)
        if not self.sock:
            self.status = "✖ 變聲服務沒有回應"
            return
        self.sock.settimeout(None)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.status = "載入變聲模型中…（約 10～20 秒）"
        threading.Thread(target=self._sender, daemon=True).start()
        try:
            while self.alive:
                kind = self._recv(1)
                if kind == b"R":
                    self.ready = True
                    self.status = "變聲已就緒"
                    self.set_pitch(self.pitch)
                elif kind == b"A":
                    n = struct.unpack("<I", self._recv(4))[0]
                    self.on_audio(np.frombuffer(self._recv(n * 4), np.float32))
                elif kind == b"E":
                    n = struct.unpack("<I", self._recv(4))[0]
                    err = self._recv(n).decode("utf-8", "replace").strip().splitlines()
                    self.status = "✖ 變聲模型載入失敗：" + (err[-1] if err else "")
                    break
                else:
                    break
        except OSError:
            pass
        self.ready = False
        if self.alive and not self.status.startswith("✖"):
            self.status = "✖ 變聲服務停止了（關掉再打開變聲可重試）"

    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise OSError("closed")
            buf += chunk
        return bytes(buf)

    def _sender(self):
        while self.alive:
            data = self.q.get()
            if data is None:
                return
            try:
                self.sock.sendall(data)
            except OSError:
                return

    def _put(self, data):
        try:
            self.q.put_nowait(data)
        except queue.Full:
            pass

    def send(self, x):
        if self.ready:
            x = np.ascontiguousarray(x, np.float32)
            self._put(b"A" + struct.pack("<I", len(x)) + x.tobytes())

    def set_pitch(self, p):
        self.pitch = float(p)
        if self.ready:
            self._put(b"P" + struct.pack("<f", self.pitch))

    @property
    def failed(self):
        return self.status.startswith("✖")

    def stop(self):
        self.alive = self.ready = False
        self._put(None)
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


# ---------------------------------------------------------------- 音訊引擎
class Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.music, self.pos, self.playing = None, 0, False
        self.on_track_end = None
        self.vol = {"mic": 1.0, "pc": 0.5, "file": 0.5, "monitor": 0.6}
        self.gain = 1.0
        self.mic_muted = False
        self.music_on = True
        self.mic_fifo, self.pc_fifo, self.mon_fifo = Fifo(), Fifo(), Fifo()
        self.vc, self.vc_on = None, False
        self.vc_monitor = False                     # 耳機也聽得到自己的聲音（變聲開著時是變聲後的聲音）
        self.vc_fifo = Fifo(target=int(RATE * 0.2), cap=int(RATE * 0.7))
        self.agc_gain, self.agc_noise = 1.0, -70.0
        self.agc_gate, self.agc_hang = 1.0, 0       # 沒講話時把放大後的雜音壓低  # 麥克風自動音量（有些耳機麥克風非常小聲）   # 變聲結果是一段一段回來的，多留一點緩衝
        self.streams = []
        self.capture = None
        self.level = self.pc_level = 0.0
        self.diag = {"mic": 0.0, "agc": 0.0, "vc": 0.0, "mon": 0.0, "mon_calls": 0}   # 診斷用：各階段最大音量

    def start(self, mic_dev, mon_dev, source_exe):
        self.stop()
        sink = find_device(STEAM_MIC_SINK, "out")
        if sink is None:
            raise RuntimeError("找不到 Steam Streaming Microphone。\n請確認電腦有安裝 Steam。")
        for f in (self.mic_fifo, self.pc_fifo, self.mon_fifo):
            f.clear()
        try:
            if mic_dev is not None:
                self.streams.append(sd.InputStream(
                    device=mic_dev, samplerate=RATE, blocksize=BLOCK, channels=1, dtype="float32",
                    callback=self._mic_cb))
            self.streams.append(sd.OutputStream(
                device=sink, samplerate=RATE, blocksize=BLOCK, channels=1, dtype="float32",
                callback=self._out_cb))
            if mon_dev is not None:
                self.streams.append(sd.OutputStream(
                    device=mon_dev, samplerate=RATE, blocksize=BLOCK, channels=1, dtype="float32",
                    callback=self._mon_cb))
            for s in self.streams:
                s.start()
        except Exception:
            self.stop()
            raise
        self.set_source(source_exe)

    def set_source(self, exe):
        if self.capture:
            self.capture.stop()
            self.capture = None
        self.pc_fifo.clear()
        if exe:
            def cb(x):
                self.pc_level = float(np.abs(x).max()) if len(x) else 0.0
                self.pc_fifo.push(x)
            self.capture = ProcessCapture(exe, cb)
            self.capture.start()

    def stop(self):
        if self.capture:
            self.capture.stop()
            self.capture = None
        for s in self.streams:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        self.streams = []

    def _vc_audio(self, x):
        """變聲服務每次回傳一整段（so-vits 約 0.16 秒、RVC 約 0.12 秒）；緩衝目標跟著段長調整，延遲才不會多等"""
        want = len(x) + int(RATE * 0.06)            # 一段 + 60 ms 餘裕，偶爾處理慢一點也不會斷音
        if self.vc_fifo.target != want:
            self.vc_fifo.target = want
        self.vc_fifo.push(x)

    def _agc(self, x):
        """麥克風自動音量：講話時把音量拉到約 -20 dB，安靜時維持原本的放大倍數（不會把雜音放大）。"""
        rms_db = 20 * np.log10(float(np.sqrt(np.mean(x * x))) + 1e-9)
        self.agc_noise = min(rms_db, self.agc_noise + 0.05)          # 背景雜音：立即往下、慢慢往上追
        g0 = self.agc_gain
        speaking = rms_db > max(self.agc_noise + 10, -75)
        if speaking:
            want = 10 ** (min(max(-20 - rms_db, 0), 40) / 20)        # 最多放大 40 dB，不縮小
            g1 = g0 + (want - g0) * (0.3 if want < g0 else 0.04)
            self.agc_hang = 30                                       # 講完再保持約 0.35 秒，不切掉字尾
        else:
            g1 = g0
            self.agc_hang = max(self.agc_hang - 1, 0)
        gate0 = self.agc_gate                                        # 安靜時壓低 26 dB（開門快、關門慢）
        gate1 = 1.0 if self.agc_hang else max(gate0 * 0.93, 0.05)
        if speaking:
            gate1 = min(1.0, gate0 + 0.5)
        self.agc_gate = gate1
        g0, g1 = g0 * gate0, g1 * gate1
        peak = float(np.abs(x).max()) * g1
        if peak > 0.9:                                               # 不要爆音
            g1 *= 0.9 / peak
        self.agc_gain = g1 / gate1
        return x * np.linspace(g0, g1, len(x), dtype=np.float32)

    def _mic_cb(self, indata, frames, t, status):
        x = indata[:, 0]
        y = self._agc(x)
        d = self.diag
        d["mic"] = max(d["mic"], float(np.abs(x).max()))
        d["agc"] = max(d["agc"], float(np.abs(y).max()))
        self.mic_fifo.push(y)
        if self.vc_on and self.vc:
            self.vc.send(x)                         # 變聲服務自己有自動音量，送原始聲音

    @property
    def running(self):
        return bool(self.streams)

    def set_track(self, data):
        with self.lock:
            self.music, self.pos = data, 0

    def seek(self, frac):
        with self.lock:
            if self.music is not None:
                self.pos = int(frac * len(self.music))

    def progress(self):
        with self.lock:
            if self.music is None:
                return 0, 0
            return self.pos / RATE, len(self.music) / RATE

    def _file_block(self, n):
        out = np.zeros(n, np.float32)
        ended = False
        with self.lock:
            if self.playing and self.music is not None:
                chunk = self.music[self.pos:self.pos + n]
                out[:len(chunk)] = chunk
                self.pos += len(chunk)
                if self.pos >= len(self.music):
                    self.playing, ended = False, True
        if ended and self.on_track_end:
            self.on_track_end()
        return out

    def _out_cb(self, outdata, frames, t, status):
        v = self.vol
        file_audio = self._file_block(frames)
        pc = self.pc_fifo.pull(frames)
        mic = self.mic_fifo.pull(frames)
        if self.vc_on:                              # 變聲開啟：送出變聲後的聲音（模型還沒好時先靜音，不會漏出原聲）
            mic = self.vc_fifo.pull(frames) if (self.vc and self.vc.ready) else mic * 0
        # 監聽：音樂檔（YouTube 你本來就聽得到）＋ 勾選時加上自己的聲音（變聲開著就是變聲後的）
        if self.vc_on:
            self.diag["vc"] = max(self.diag["vc"], float(np.abs(mic).max()))
        self.mon_fifo.push(file_audio + mic if self.vc_monitor else file_audio)
        if not self.music_on:
            pc[:] = 0
            file_audio = file_audio * 0
        if self.mic_muted:
            mic[:] = 0
        mix = mic * v["mic"] + pc * v["pc"] + file_audio * v["file"]
        # 自動限幅器：太大聲時平滑地壓低音量，避免破音（立即壓下、慢慢放開）
        peak = float(np.abs(mix).max())
        target = min(1.0, 0.89 / peak) if peak > 0 else 1.0
        new_gain = target if target < self.gain else self.gain + (target - self.gain) * 0.02
        if target < self.gain:                      # 突然變大聲：整段立刻壓下（漸變的話段落開頭會先破音）
            mix *= new_gain
        else:
            mix *= np.linspace(self.gain, new_gain, frames, dtype=np.float32)
        self.gain = new_gain
        np.clip(mix, -1.0, 1.0, out=mix)
        outdata[:, 0] = mix
        self.level = float(np.abs(mix).max())

    def _mon_cb(self, outdata, frames, t, status):
        out = self.mon_fifo.pull(frames) * self.vol["monitor"]
        outdata[:, 0] = out
        self.diag["mon"] = max(self.diag["mon"], float(np.abs(out).max()))
        self.diag["mon_calls"] += 1


# ---------------------------------------------------------------- 介面
def pick(items, keywords):
    for kw in keywords:
        for label, _ in items:
            if kw.lower() in label.lower():
                return label
    return items[0][0] if items else ""


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


class App:
    def __init__(self, root):
        self.root = root
        root.title("🎵 麥克風音樂混音器")
        root.geometry("640x820")
        self.cfg = load_settings()
        self.engine = Engine()
        self.engine.on_track_end = lambda: self.hk_queue.put("TRACK_END")
        self.playlist, self.current = [], -1
        self.seeking = False
        self.toast_win = None
        self.drag = None
        self.cache = {}
        self.slots = (list(self.cfg.get("slots", [])) + [""] * 10)[:10]

        self.hk_queue = queue.Queue()
        self.hotkeys = Hotkeys(self.hk_queue)
        self.hotkeys.start()

        self._build()
        self._tick()
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self.folder = self.cfg.get("folder", "")
        self.extra_files = [f for f in self.cfg.get("files", []) if os.path.isfile(f)]
        self._load_folder(self.folder)
        self._add(self.extra_files, remember=False)
        if "slots" not in self.cfg:                 # 第一次用：先把前 10 首放進格子
            self.slots = (self.playlist[:10] + [""] * 10)[:10]
        self._relink_slots()
        self._refresh_slots()
        self._restore_geometry()
        root.bind("<Configure>", self._on_configure)
        root.after(300, self.start_engine)          # 開啟就自動開始
        root.after(800, self._hotkey_warning)

    # ---------- 版面
    def _build(self):
        pad = dict(padx=8, pady=4)
        self.mics = mme_devices("in")
        self.outs = mme_devices("out")
        none = "(不使用)"
        c = self.cfg

        top = ttk.Frame(self.root)
        top.pack(fill="x", **pad)
        self.status = ttk.Label(top, text="啟動中…", font=("", 11, "bold"))
        self.status.pack(side="left")
        self.music_state = ttk.Label(top, text="", font=("", 11, "bold"))
        self.music_state.pack(side="right")

        src = ttk.LabelFrame(self.root, text="音樂來源（自動錄這個程式的聲音）")
        src.pack(fill="x", **pad)
        names = [n for n, _ in SOURCES]
        default_src = c.get("source") or next((n for n, e in SOURCES if find_root_pid(e)), names[0])
        self.src_var = tk.StringVar(value=default_src)
        self.capture_var = tk.BooleanVar(value=c.get("capture_on", True))
        ttk.Checkbutton(src, text="擷取", variable=self.capture_var,
                        command=self._source_changed).pack(side="left", padx=(6, 0), pady=4)
        cb = ttk.Combobox(src, textvariable=self.src_var, values=names, state="readonly", width=20)
        cb.pack(side="left", padx=6, pady=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self._source_changed())
        self.src_status = ttk.Label(src, text="", foreground="#555")
        self.src_status.pack(side="left", padx=6)

        dev = ttk.LabelFrame(self.root, text="裝置（改了會自動套用）")
        dev.pack(fill="x", **pad)
        # pref_*：你親自選的裝置。暫時拔掉時會先用別的，插回來會自動換回去
        self.pref_mic, self.pref_mon = c.get("mic"), c.get("monitor")
        self.mic_var, self.mon_var = tk.StringVar(), tk.StringVar()
        self.dev_boxes = []
        for r, (txt, var, kind) in enumerate([("你的麥克風", self.mic_var, "mic"),
                                              ("耳機 (聽音樂檔)", self.mon_var, "mon")]):
            ttk.Label(dev, text=txt, width=15).grid(row=r, column=0, sticky="w", padx=4, pady=2)
            box = ttk.Combobox(dev, textvariable=var, state="readonly", width=55)
            box.grid(row=r, column=1, sticky="we", padx=4, pady=2)
            box.bind("<<ComboboxSelected>>", lambda e, k=kind: self._device_picked(k))
            self.dev_boxes.append(box)
        self._fill_devices()
        dev.columnconfigure(1, weight=1)

        vol = ttk.LabelFrame(self.root, text="音量")
        vol.pack(fill="x", **pad)
        self.sliders = {}
        self._slider(vol, 0, "音樂 (給朋友聽)", "pc", c.get("pc", 50))
        self._slider(vol, 1, "音樂檔", "file", c.get("file", 50))
        self._slider(vol, 2, "麥克風", "mic", c.get("mic_vol", 100), maxv=200)
        self._slider(vol, 3, "耳機監聽", "monitor", c.get("monitor_vol", 60))
        meters = ttk.Frame(vol)
        meters.grid(row=4, column=0, columnspan=3, sticky="we", pady=4)
        ttk.Label(meters, text="音樂訊號").pack(side="left", padx=4)
        self.pc_meter = ttk.Progressbar(meters, maximum=1.0, length=150)
        self.pc_meter.pack(side="left")
        ttk.Label(meters, text="送出音量").pack(side="left", padx=(16, 4))
        self.meter = ttk.Progressbar(meters, maximum=1.0, length=150)
        self.meter.pack(side="left")

        keys = ttk.LabelFrame(self.root, text="快捷鍵（遊戲中也能用）")
        keys.pack(fill="x", **pad)
        ttk.Label(keys, justify="left", text=(
            "按住 V + F1～F10：播放格子裡的歌（每首播一次，再按＝從頭重播）\n"
            "按住 V + F12：即時變聲 開 / 關")).pack(anchor="w", padx=6, pady=4)
        vrow = ttk.Frame(keys)
        vrow.pack(fill="x", padx=6, pady=(0, 4))
        self.vc_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(vrow, text="即時變聲", variable=self.vc_var,
                        command=lambda: self.set_vc(self.vc_var.get())).pack(side="left")
        self.voice = c.get("vc_voice", "xi") if c.get("vc_voice") in dict((v, n) for n, v in VOICES) else "xi"
        self.vc_pitches = {**VOICE_PITCH, "xi": int(c.get("vc_pitch", 0)), **c.get("vc_pitches", {})}
        self.voice_var = tk.StringVar(value=next(n for n, v in VOICES if v == self.voice))
        vbox = ttk.Combobox(vrow, values=[n for n, _ in VOICES], textvariable=self.voice_var, state="readonly", width=9)
        vbox.pack(side="left", padx=(4, 0))
        vbox.bind("<<ComboboxSelected>>", lambda _e: self._voice_changed())
        ttk.Label(vrow, text="　變調").pack(side="left")
        self.pitch_var = tk.IntVar(value=self.vc_pitches.get(self.voice, 0))
        ttk.Spinbox(vrow, from_=-24, to=24, width=4, textvariable=self.pitch_var,
                    command=self._pitch_changed).pack(side="left", padx=4)
        ttk.Label(vrow, text="半音", foreground="#555").pack(side="left")
        self.vcmon_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(vrow, text="耳機聽自己的聲音", variable=self.vcmon_var,
                        command=lambda: setattr(self.engine, "vc_monitor", self.vcmon_var.get())).pack(side="left", padx=(12, 0))
        self.vc_status = ttk.Label(keys, text="", foreground="#555")
        self.vc_status.pack(anchor="w", padx=6)
        self.diag_lbl = ttk.Label(keys, text="", foreground="#555")     # 監聽診斷：每一關的音量
        self.diag_lbl.pack(anchor="w", padx=6)
        ttk.Label(keys, foreground="#555",
                  text="Discord / 遊戲的輸入裝置請選：麥克風 (Steam Streaming Microphone)").pack(anchor="w", padx=6)

        pl = ttk.LabelFrame(self.root, text="素材庫（雙擊播放，拖曳到下面 F1～F10 格子）")
        pl.pack(fill="both", expand=True, **pad)
        btns = ttk.Frame(pl)
        btns.pack(fill="x")
        ttk.Button(btns, text="加入檔案", command=self.add_files).pack(side="left", padx=2, pady=2)
        ttk.Button(btns, text="選擇資料夾", command=self.add_folder).pack(side="left", padx=2)
        ttk.Button(btns, text="移除", command=self.remove_sel).pack(side="left", padx=2)
        self.folder_lbl = ttk.Label(btns, text="", foreground="#555")
        self.folder_lbl.pack(side="left", padx=6)
        self.listbox = tk.Listbox(pl, activestyle="none", height=4)
        self.listbox.pack(fill="both", expand=True, padx=4, pady=4)
        self.listbox.bind("<Double-1>", lambda e: self.play_index(self.listbox.curselection()[0])
                          if self.listbox.curselection() else None)
        self.listbox.bind("<ButtonPress-1>", lambda e: self._drag_start(e, "lib", self.listbox.nearest(e.y)), add="+")
        self.listbox.bind("<B1-Motion>", self._drag_move, add="+")
        self.listbox.bind("<ButtonRelease-1>", self._drag_end, add="+")

        sl = ttk.LabelFrame(self.root, text="快捷鍵格子（點一下播放，右鍵清除，格子之間可拖曳交換）")
        sl.pack(fill="x", before=pl, **pad)          # 格子放在素材庫上面
        self.slot_lbls = []
        for i in range(10):
            lbl = tk.Label(sl, anchor="w", relief="groove", bd=2, bg="white", padx=6, pady=3, width=28)
            lbl.grid(row=i % 5, column=i // 5, sticky="we", padx=3, pady=2)
            lbl.bind("<ButtonPress-1>", lambda e, i=i: self._drag_start(e, "slot", i))
            lbl.bind("<B1-Motion>", self._drag_move)
            lbl.bind("<ButtonRelease-1>", self._drag_end)
            lbl.bind("<Button-3>", lambda e, i=i: self._set_slot(i, ""))
            self.slot_lbls.append(lbl)
        sl.columnconfigure(0, weight=1)
        sl.columnconfigure(1, weight=1)
        ctl = ttk.Frame(pl)
        ctl.pack(fill="x", padx=4, pady=(0, 4))
        for txt, cmd in (("⏮", self.prev_track), ("▶", self.play_pause), ("⏹", self.stop_music), ("⏭", self.next_track)):
            b = ttk.Button(ctl, text=txt, width=4, command=cmd)
            b.pack(side="left")
            if txt == "▶":
                self.play_btn = b
        self.time_lbl = ttk.Label(ctl, text="0:00 / 0:00", width=12)
        self.time_lbl.pack(side="right")
        self.seek_var = tk.DoubleVar()
        self.seek = ttk.Scale(ctl, from_=0, to=1, variable=self.seek_var)
        self.seek.pack(side="left", fill="x", expand=True, padx=8)
        self.seek.bind("<ButtonPress-1>", lambda e: setattr(self, "seeking", True))
        self.seek.bind("<ButtonRelease-1>", self._seek_release)

    def _slider(self, parent, row, text, key, init, maxv=100):
        ttk.Label(parent, text=text, width=16).grid(row=row, column=0, sticky="w", padx=4)
        lbl = ttk.Label(parent, text=f"{int(init)}%", width=5)
        lbl.grid(row=row, column=2, sticky="e", padx=4)

        def cb(v):
            lbl.config(text=f"{int(float(v))}%")
            self.engine.vol[key] = float(v) / 100
        s = ttk.Scale(parent, from_=0, to=maxv, command=cb)
        s.set(init)
        s.grid(row=row, column=1, sticky="we", padx=4)
        parent.columnconfigure(1, weight=1)
        self.sliders[key] = s

    # ---------- 引擎
    def _idx(self, label, items):
        return next((i for l, i in items if l == label), None)

    def _source_exe(self):
        if not self.capture_var.get():                 # 擷取關閉：不錄瀏覽器的聲音
            return None
        return dict(SOURCES).get(self.src_var.get())

    def _fill_devices(self):
        none = "(不使用)"
        mic_labels = [none] + [l for l, _ in self.mics]
        mon_labels = [none] + [l for l, _ in self.outs]
        self.dev_boxes[0].config(values=mic_labels)
        self.dev_boxes[1].config(values=mon_labels)
        self.mic_var.set(self.pref_mic if self.pref_mic in mic_labels
                         else pick(self.mics, ["麥克風", "Microphone", "Mic"]))
        self.mon_var.set(self.pref_mon if self.pref_mon in mon_labels
                         else pick(self.outs, ["耳機", "Headphones", "喇叭", "Speakers"]))

    def _device_picked(self, kind):
        if kind == "mic":
            self.pref_mic = self.mic_var.get()
        else:
            self.pref_mon = self.mon_var.get()
        self.start_engine()

    def _device_count(self):
        try:
            w = ctypes.windll.winmm
            return w.waveInGetNumDevs() * 1000 + w.waveOutGetNumDevs()
        except Exception:
            return 0

    def _refresh_devices(self):
        """有裝置插拔時重新整理清單（PortAudio 只在啟動時讀一次裝置，必須重新初始化）"""
        old_mic = self.mic_var.get()
        self.engine.stop()
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass
        self.mics, self.outs = mme_devices("in"), mme_devices("out")
        self._fill_devices()
        self.start_engine()
        if self.mic_var.get() != old_mic:
            self.toast(f"🎤 麥克風：{self.mic_var.get()}", True)

    def start_engine(self):
        try:
            self.engine.start(self._idx(self.mic_var.get(), self.mics),
                              self._idx(self.mon_var.get(), self.outs), self._source_exe())
            self.status.config(text="● 運作中", foreground="green")
        except Exception as e:
            self.status.config(text="✖ 無法啟動", foreground="red")
            messagebox.showerror("無法啟動", str(e))
        self.save_settings()

    def _source_changed(self):
        self.engine.set_source(self._source_exe())
        self.save_settings()

    def _hotkey_warning(self):
        if self.hotkeys.failed:
            messagebox.showwarning("快捷鍵", "以下快捷鍵無法啟用：\n" +
                                   ", ".join(self.hotkeys.failed))

    # ---------- 快捷鍵動作
    def _handle(self, key):
        e = self.engine
        if key == "TRACK_END":
            pass                                    # 單曲只播一次，播完就停
        elif key == "F12":
            self.set_vc(not self.engine.vc_on)
            self.toast("🗣 變聲：開啟" if self.engine.vc_on else "🗣 變聲：關閉", self.engine.vc_on)
        elif key.startswith("F"):
            self.play_slot(int(key[1:]) - 1)

    def toast(self, text, positive):
        threading.Thread(target=winsound.Beep, args=(1200 if positive else 600, 80), daemon=True).start()
        if self.toast_win:
            self.toast_win.destroy()
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.attributes("-alpha", 0.9)
        tk.Label(w, text=text, font=("", 16, "bold"), fg="white", bg="#222", padx=20, pady=10).pack()
        w.update_idletasks()
        x = (w.winfo_screenwidth() - w.winfo_width()) // 2
        w.geometry(f"+{x}+60")
        self.toast_win = w
        w.after(1300, lambda: (w.destroy(), setattr(self, "toast_win", None) if self.toast_win is w else None))

    # ---------- 設定
    def save_settings(self):
        s = self.sliders
        cfg = {"source": self.src_var.get(), "capture_on": self.capture_var.get(), "mic": self.pref_mic or self.mic_var.get(),
               "monitor": self.pref_mon or self.mon_var.get(),
               "pc": s["pc"].get(), "file": s["file"].get(), "mic_vol": s["mic"].get(),
               "monitor_vol": s["monitor"].get(), "folder": self.folder, "files": self.extra_files,
               "slots": self.slots, "geometry": self._geometry(), "vc_pitch": self._pitch()}
        if hasattr(self, "vc_pitches"):                 # 每個聲音各自記住變調
            pitches = {**self.vc_pitches, self.voice: self._pitch()}
            cfg.update(vc_pitch=pitches.get("xi", 0), vc_voice=self.voice, vc_pitches=pitches)
        try:
            with open(SETTINGS, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)
        except Exception:
            pass

    # ---------- 播放清單
    def add_files(self):
        files = filedialog.askopenfilenames(
            title="選擇音樂", initialdir=self.folder or None,
            filetypes=[("音訊檔", " ".join("*" + e for e in AUDIO_EXT)), ("全部", "*.*")])
        self._add(files)
        self._relink_slots()
        self._refresh_slots()
        self.save_settings()

    def add_folder(self):
        d = filedialog.askdirectory(title="選擇音樂資料夾", initialdir=self.folder or None)
        if d:
            self.stop_music()
            self.current = -1
            self.playlist.clear()
            self.listbox.delete(0, "end")
            self.extra_files = []
            self.folder = d
            self._load_folder(d)
            self._relink_slots()
            self._refresh_slots()
            self.save_settings()

    def _load_folder(self, d):
        self.folder_lbl.config(text=f"📁 {d}" if d else "")
        if d and os.path.isdir(d):
            self._add(sorted(os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(AUDIO_EXT)),
                      remember=False)

    def _add(self, files, remember=True):
        for f in files:
            self.playlist.append(f)
            if remember:
                self.extra_files.append(f)
        self._refresh_list()

    def _refresh_list(self):
        sel = self.listbox.curselection()
        self.listbox.delete(0, "end")
        for f in self.playlist:
            self.listbox.insert("end", os.path.basename(f))
        for i in sel:
            if i < len(self.playlist):
                self.listbox.selection_set(i)

    def remove_sel(self):
        for i in reversed(self.listbox.curselection()):
            f = self.playlist.pop(i)
            if f in self.extra_files:
                self.extra_files.remove(f)
            if i == self.current:
                self.stop_music()
                self.current = -1
            elif i < self.current:
                self.current -= 1
        self.listbox.selection_clear(0, "end")
        self._refresh_list()
        self.save_settings()

    def play_index(self, i):
        if 0 <= i < len(self.playlist):
            self.play_path(self.playlist[i])

    def play_path(self, path, quiet=False):
        if not self.engine.running:
            return False
        try:
            data = self.cache[path] if path in self.cache else load_audio(path)
        except Exception as e:
            if not quiet:
                messagebox.showerror("無法讀取", f"{os.path.basename(path)}\n{e}")
            return False
        self.cache = {path: data}
        self.engine.set_track(data)
        self.engine.playing = True
        self.listbox.selection_clear(0, "end")
        self.current = self.playlist.index(path) if path in self.playlist else -1
        if self.current >= 0:
            self.listbox.selection_set(self.current)
            self.listbox.see(self.current)
        return True

    # ---------- F1～F10 格子
    def play_slot(self, i):
        if self.slots[i] and not os.path.isfile(self.slots[i]):
            self._relink_slots()
            self._refresh_slots()
        key, path = f"F{i + 1}", self.slots[i]
        if not path:
            self.toast(f"{key}：還沒放歌", False)
        elif not os.path.isfile(path):
            self.toast(f"{key}：找不到檔案", False)
        elif self.play_path(path, quiet=True):           # 正在播也一樣從頭重播
            self.toast(f"▶ {key}  {os.path.splitext(os.path.basename(path))[0]}", True)
        else:
            self.toast(f"{key}：無法播放", False)

    def _set_slot(self, i, path):
        self.slots[i] = path
        self._refresh_slots()
        self.save_settings()

    def _refresh_slots(self):
        for i, lbl in enumerate(self.slot_lbls):
            p = self.slots[i]
            name = os.path.splitext(os.path.basename(p))[0] if p else "（拖曳歌曲到這裡）"
            missing = bool(p) and not os.path.isfile(p)
            lbl.config(text=f"F{i + 1:<3} {name}" + ("（找不到檔案）" if missing else ""),
                       fg="#c00" if missing else "black" if p else "#999")

    def _relink_slots(self):
        """檔案搬走了：用檔名到素材庫（目前資料夾＋加入的檔案）找同名的歌，自動接回去"""
        by_name = {}
        for f in self.playlist:
            by_name.setdefault(os.path.basename(f).lower(), f)
        changed = False
        for i, p in enumerate(self.slots):
            if p and not os.path.isfile(p):
                new = by_name.get(os.path.basename(p).lower())
                if new:
                    self.slots[i], changed = new, True
        if changed:
            self.save_settings()

    # ---------- 視窗大小
    def _geometry(self):
        if self.root.state() == "zoomed":
            return "zoomed"
        return self.root.geometry()

    def _restore_geometry(self):
        g = self.cfg.get("geometry")
        if g == "zoomed":
            self.root.state("zoomed")
            return
        try:
            size, x, y = g.split("+")[0], int(g.split("+")[1]), int(g.split("+")[2])
            w, h = map(int, size.split("x"))
            m = ctypes.windll.user32.GetSystemMetrics          # 整個虛擬螢幕範圍（多螢幕）
            vx, vy, vw, vh = m(76), m(77), m(78), m(79)
            if w < 300 or h < 300:
                return
            if not (vx - w + 100 <= x <= vx + vw - 100 and vy <= y <= vy + vh - 100):
                self.root.geometry(f"{w}x{h}")               # 位置跑到螢幕外：只套用大小
            else:
                self.root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass

    def _on_configure(self, e):
        if e.widget is self.root:
            if getattr(self, "_geo_job", None):
                self.root.after_cancel(self._geo_job)
            self._geo_job = self.root.after(800, self.save_settings)

    def _drag_start(self, e, kind, i):
        self.drag = {"kind": kind, "i": i, "x": e.x_root, "y": e.y_root, "ghost": None, "hover": None}

    def _drag_move(self, e):
        d = self.drag
        if not d:
            return
        if d["ghost"] is None:
            if abs(e.x_root - d["x"]) + abs(e.y_root - d["y"]) < 6:
                return
            if d["kind"] == "lib":
                path = self.playlist[d["i"]] if d["i"] < len(self.playlist) else ""
            else:
                path = self.slots[d["i"]]
            if not path:
                self.drag = None
                return
            d["path"] = path
            g = tk.Toplevel(self.root)
            g.overrideredirect(True)
            g.attributes("-topmost", True)
            g.attributes("-alpha", 0.85)
            tk.Label(g, text="🎵 " + os.path.basename(path), bg="#2b6cb0", fg="white", padx=8, pady=3).pack()
            d["ghost"] = g
        d["ghost"].geometry(f"+{e.x_root + 12}+{e.y_root + 8}")
        target = self._slot_at(e.x_root, e.y_root)
        if target != d["hover"]:
            if d["hover"] is not None:
                self.slot_lbls[d["hover"]].config(bg="white")
            if target is not None:
                self.slot_lbls[target].config(bg="#cfe3ff")
            d["hover"] = target

    def _slot_at(self, x, y):
        for i, w in enumerate(self.slot_lbls):
            if w.winfo_rootx() <= x < w.winfo_rootx() + w.winfo_width() and \
               w.winfo_rooty() <= y < w.winfo_rooty() + w.winfo_height():
                return i
        return None

    def _drag_end(self, e):
        d, self.drag = self.drag, None
        if not d:
            return
        if d["ghost"] is None:                       # 沒拖動＝單純點一下
            if d["kind"] == "slot":
                self.play_slot(d["i"])
            return
        d["ghost"].destroy()
        if d["hover"] is not None:
            self.slot_lbls[d["hover"]].config(bg="white")
        t = self._slot_at(e.x_root, e.y_root)
        if t is None:
            return
        if d["kind"] == "lib":
            self._set_slot(t, d["path"])
        elif t != d["i"]:                            # 格子之間交換
            self.slots[t], self.slots[d["i"]] = self.slots[d["i"]], self.slots[t]
            self._refresh_slots()
            self.save_settings()

    def play_pause(self):
        if self.engine.music is None:
            sel = self.listbox.curselection()
            self.play_index(sel[0] if sel else 0)
        else:
            self.engine.playing = not self.engine.playing

    def stop_music(self):
        self.engine.playing = False
        self.engine.seek(0)

    def next_track(self):
        if self.playlist:
            self.play_index((self.current + 1) % len(self.playlist))

    def prev_track(self):
        if self.playlist:
            self.play_index((self.current - 1) % len(self.playlist))

    def _seek_release(self, e):
        self.engine.seek(self.seek_var.get())
        self.seeking = False

    # ---------- 定時更新
    def _diag_update(self):
        e = self.engine
        d, e.diag = e.diag, {"mic": 0.0, "agc": 0.0, "vc": 0.0, "mon": 0.0, "mon_calls": 0}
        db = lambda v: f"{20 * np.log10(v):.0f}dB" if v > 1e-5 else "無聲"
        parts = [f"麥克風 {db(d['mic'])}", f"放大後 {db(d['agc'])}"]
        if e.vc_on:
            parts.append(f"變聲 {db(d['vc'])}")
        mon = f"耳機 {db(d['mon'])}" if d["mon_calls"] else "耳機 沒有在播放"
        parts.append(mon)
        txt = "監聽檢查：" + " → ".join(parts) + ("" if e.vc_monitor else "（未勾聽自己的聲音）")
        self.diag_lbl.config(text=txt if e.running else "")
        try:
            with open(os.path.join(os.path.expanduser("~"), ".mic_music_mixer_diag.log"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + txt + f" | mic_fifo欠 {e.mic_fifo.underruns} mon_fifo欠 {e.mon_fifo.underruns} vc_fifo欠 {e.vc_fifo.underruns}\n")
        except OSError:
            pass

    def _tick(self):
        while not self.hk_queue.empty():
            self._handle(self.hk_queue.get())
        e = self.engine
        cur, total = e.progress()
        if total and not self.seeking:
            self.seek_var.set(cur / total)
        f = lambda s: f"{int(s // 60)}:{int(s % 60):02d}"
        self.time_lbl.config(text=f"{f(cur)} / {f(total)}")
        self.play_btn.config(text="⏸" if e.playing else "▶")
        self.meter["value"] = e.level if e.running else 0
        self.pc_meter["value"] = e.pc_level if e.capture else 0
        if e.capture:
            c = e.capture
            self.src_status.config(text=f"{c.status}　｜ 斷音 {max(0, e.pc_fifo.underruns - 1) + c.glitches} 次・重連 {c.reconnects} 次")
        else:
            self.src_status.config(text="" if self.capture_var.get() else "⏸ 擷取已關閉（朋友聽不到瀏覽器的聲音）")
        if e.vc:
            st = e.vc.status
            if e.vc.ready:
                st = "🗣 變聲中" if e.vc_on else "變聲已關閉（模型保持載入，下次開啟不用等）"
            self.vc_status.config(text=st, foreground="#c00" if e.vc.failed else "#555")
        self._dev_tick = getattr(self, "_dev_tick", 0) + 1
        if self._dev_tick % 10 == 0:                      # 每 1 秒更新診斷（麥克風→自動音量→變聲→耳機）
            self._diag_update()
        if self._dev_tick % 20 == 0:                      # 每 2 秒看一次有沒有插拔裝置
            n = self._device_count()
            if getattr(self, "_last_dev_count", None) is None:
                self._last_dev_count = n
            elif n != self._last_dev_count:
                self._last_dev_count = n
                self.root.after(800, self._refresh_devices)   # 等 Windows 把裝置準備好
        if getattr(self, "_last_pitch", None) != self._pitch():
            self._last_pitch = self._pitch()
            if e.vc:
                e.vc.set_pitch(self._last_pitch)
        self.music_state.config(
            text=("🎵 音樂送出中" if e.music_on else "🔇 音樂已停止") + ("   🎤靜音" if e.mic_muted else "")
                 + ("   🗣變聲" if e.vc_on else ""),
            foreground="green" if e.music_on else "gray")
        self.root.after(100, self._tick)

    # ---------- 即時變聲
    def set_vc(self, on):
        e = self.engine
        if on and (e.vc is None or e.vc.failed):
            if e.vc:
                e.vc.stop()
            e.vc_fifo.clear()
            e.vc = VoiceClient(VOICE_DIR, e._vc_audio, self.voice)
            e.vc.pitch = self._pitch()
        if on:
            e.vc_fifo.clear()
        e.vc_on = on
        self.vc_var.set(on)

    def _pitch(self):
        try:
            return max(-24, min(24, int(self.pitch_var.get())))
        except (tk.TclError, ValueError):
            return 0

    def _voice_changed(self):
        new = dict(VOICES)[self.voice_var.get()]
        if new == self.voice:
            return
        self.vc_pitches[self.voice] = self._pitch()
        self.voice = new
        self.pitch_var.set(self.vc_pitches.get(new, VOICE_PITCH.get(new, 0)))
        e = self.engine
        if e.vc:                                     # 換聲音要重新載入模型（約 10 秒，載入時先靜音）
            e.vc.stop()
            e.vc = None
        if e.vc_on:
            self.set_vc(True)
        self.save_settings()

    def _pitch_changed(self):
        self.vc_pitches[self.voice] = self._pitch()
        if self.engine.vc:
            self.engine.vc.set_pitch(self._pitch())
        self.save_settings()

    def quit(self):
        self.save_settings()
        if self.engine.vc:
            self.engine.vc.stop()
        self.engine.stop()
        self.root.destroy()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()
