"""
即時變聲核心：把麥克風的聲音一小段一小段轉成模型的音色。

做法：每次收到 BLOCK 長度的新聲音，連同前面 CONTEXT 長度的歷史一起丟進模型
（模型需要前後文才轉得好），只取最新的那一段輸出，並和上一段做交叉淡化避免爆音。
延遲 ≈ BLOCK + FADE + 運算時間。
"""
import os
import sys
import time

import numpy as np
import torch
import torchaudio.functional as AF
import scipy.signal as ss

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

import utils  # noqa: E402
from inference.infer_tool import Svc  # noqa: E402

import logging  # noqa: E402
logging.getLogger().setLevel(logging.WARNING)   # 原程式預設會印大量除錯訊息
for _n in ("numba", "matplotlib", "httpx", "urllib3"):
    logging.getLogger(_n).setLevel(logging.WARNING)

SR = 44100
HOP = 512
BLOCK = HOP * 14          # 每次處理的新聲音 ≈ 0.16 秒
FADE = HOP * 4            # 交叉淡化 ≈ 0.046 秒
CONTEXT = HOP * 70        # 前文 ≈ 0.81 秒
SEARCH = 256              # 交叉淡化前找最吻合的位置（減少相位造成的雜音）


class StreamVC:
    def __init__(self, speaker="XiJinPing"):
        self.svc = Svc(os.path.join(HERE, "logs/44k/G_40000.pth"), os.path.join(HERE, "configs/config.json"),
                       cluster_model_path=os.path.join(HERE, "logs/44k/kmeans_10000.pt"))
        self.dev = self.svc.dev
        self.sid = torch.LongTensor([int(self.svc.spk2id.__dict__[speaker])]).to(self.dev).unsqueeze(0)
        self.speaker = speaker
        self.pitch = 0.0
        self.cluster = 0.0
        self.target_db = -20.0      # 自動音量：把講話拉到這個音量再轉換
        self.max_gain_db = 30.0
        self.lookahead = 8          # 往前留幾個 hop 不輸出（模型在最尾端比較不準），會增加延遲
        self.use_agc = True
        self.voicing = 0.6          # 音高偵測門檻（原程式 0.6）
        self.reset()
        self.fade_in = np.sin(np.linspace(0, np.pi / 2, FADE, dtype=np.float32)) ** 2
        self.fade_out = 1.0 - self.fade_in
        # 預熱，第一次呼叫比較慢
        for _ in range(3):
            self._convert(np.random.randn(CONTEXT + BLOCK + FADE + SEARCH).astype(np.float32) * 0.05)

    def reset(self):
        # 70Hz 高通濾波：去掉碰到麥克風、呼吸噴麥的低頻轟聲（會干擾音高判斷）
        self.sos = ss.butter(4, 70, "hp", fs=SR, output="sos")
        self.zi = np.zeros((self.sos.shape[0], 2))
        self.gain_db = 0.0
        self.noise_db = -70.0       # 自動估計的背景雜音
        self.hang = 0               # 講完話後再保持開啟幾段，避免字尾被切掉
        self.hist = np.zeros(CONTEXT + BLOCK + FADE + SEARCH, np.float32)
        self.tail = np.zeros(FADE + SEARCH, np.float32)

    def _f0(self, wav):
        """音高偵測。偵測器需要前後都有聲音才準，但即時轉換要輸出的正好是最後面那段，
        所以在尾端補上鏡像的聲音，避免最新的那段被當成「沒有音高」而變成氣音、聽起來模糊"""
        import parselmouth
        p_len = len(wav) // HOP
        pad = HOP * 12
        ext = np.concatenate([wav, wav[-1:-pad - 1:-1]]).astype(np.float64)
        f0 = parselmouth.Sound(ext, SR).to_pitch_ac(time_step=HOP / SR, voicing_threshold=self.voicing,
                                                     pitch_floor=50, pitch_ceiling=1100).selected_array["frequency"]
        n_ext = len(ext) // HOP
        lead = (n_ext - len(f0) + 1) // 2                  # 和原程式一樣置中對齊
        f0 = np.pad(f0, (max(lead, 0), max(n_ext - len(f0) - lead, 0)))
        return f0[:p_len]

    @torch.no_grad()
    def _convert(self, wav):
        f0 = self._f0(wav)
        f0, uv = utils.interpolate_f0(f0)
        f0 = torch.FloatTensor(f0).unsqueeze(0).to(self.dev) * 2 ** (self.pitch / 12)
        uv = torch.FloatTensor(uv).unsqueeze(0).to(self.dev)
        w = torch.from_numpy(wav).to(self.dev)
        w16 = AF.resample(w, SR, 16000)
        c = utils.get_hubert_content(self.svc.hubert_model, wav_16k_tensor=w16)
        c = utils.repeat_expand_2d(c.squeeze(0), f0.shape[1])
        if self.cluster > 0:
            import cluster
            cc = cluster.get_cluster_center_result(self.svc.cluster_model, c.cpu().numpy().T, self.speaker).T
            c = self.cluster * torch.FloatTensor(cc).to(self.dev) + (1 - self.cluster) * c
        out = self.svc.net_g_ms.infer(c.unsqueeze(0), f0=f0, g=self.sid, uv=uv, predict_f0=False, noice_scale=0.4)
        return out[0, 0].float().cpu().numpy()

    def process(self, block):
        """輸入 BLOCK 個取樣（44.1kHz 單聲道 float32），回傳 BLOCK 個轉換後的取樣"""
        assert len(block) == BLOCK
        block, self.zi = ss.sosfilt(self.sos, block.astype(np.float64), zi=self.zi)
        level = 20 * np.log10(np.sqrt(np.mean(block ** 2)) + 1e-9)
        # 背景雜音：快速往下、慢慢往上追
        self.noise_db += (level - self.noise_db) * (0.5 if level < self.noise_db else 0.01)
        speaking = level > max(self.noise_db + 12, -75)
        if speaking:
            self.hang = 3                                       # ≈ 0.5 秒
            want = min(self.max_gain_db, max(0.0, self.target_db - level))
            # 要放大時慢慢放大，要縮小時快一點
            self.gain_db += (want - self.gain_db) * (0.3 if want > self.gain_db else 0.6)
        else:
            self.hang = max(0, self.hang - 1)
        g = self.gain_db if self.use_agc else 0.0
        block = np.tanh(block * 10 ** (g / 20) * 1.2) / 1.2   # 放大 + 柔和限幅
        self.hist = np.concatenate([self.hist[BLOCK:], block.astype(np.float32)])
        # 沒在講話就不轉，避免模型把雜音變成怪聲
        if self.hang == 0:
            out = np.zeros(BLOCK + FADE + SEARCH, np.float32)
        else:
            y = self._convert(self.hist)
            la = self.lookahead * HOP
            out = y[len(y) - la - (BLOCK + FADE + SEARCH):len(y) - la]
            if len(out) < BLOCK + FADE + SEARCH:
                out = np.pad(out, (BLOCK + FADE + SEARCH - len(out), 0))
        # SOLA：在 SEARCH 範圍內找和上一段尾巴最吻合的起點
        tail = self.tail[:FADE]
        if np.any(tail):
            seg = out[:FADE + SEARCH]
            corr = np.correlate(seg, tail, mode="valid")
            energy = np.sqrt(np.convolve(seg ** 2, np.ones(FADE), mode="valid") + 1e-8)
            k = int(np.argmax(corr / energy))
        else:
            k = 0
        res = out[k:k + BLOCK].copy()
        res[:FADE] = res[:FADE] * self.fade_in + tail * self.fade_out
        self.tail = out[k + BLOCK:k + BLOCK + FADE + SEARCH]
        if len(self.tail) < FADE + SEARCH:
            self.tail = np.pad(self.tail, (0, FADE + SEARCH - len(self.tail)))
        return res


if __name__ == "__main__":
    import soundfile as sf
    src = sys.argv[1]
    x, sr = sf.read(src, dtype="float32", always_2d=True)
    x = x.mean(axis=1)
    if sr != SR:
        import librosa
        x = librosa.resample(x, orig_sr=sr, target_sr=SR)
    vc = StreamVC()
    vc.pitch = float(sys.argv[3]) if len(sys.argv) > 3 else 0
    outs, times = [], []
    for i in range(0, len(x) - BLOCK, BLOCK):
        t = time.perf_counter()
        outs.append(vc.process(x[i:i + BLOCK]))
        times.append(time.perf_counter() - t)
    y = np.concatenate(outs)
    sf.write(sys.argv[2], y, SR)
    t = np.array(times) * 1000
    print(f"block {BLOCK / SR * 1000:.0f} ms | 處理時間 平均 {t.mean():.1f} ms, 最慢 {t.max():.1f} ms, 95% {np.percentile(t, 95):.1f} ms")
