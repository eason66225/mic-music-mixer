"""
即時變聲核心（RVC 版）：把麥克風的聲音一小段一小段轉成模型的音色。

和 realtime_vc.py（so-vits 版）介面相同：BLOCK、StreamVC().process(block)、reset()、pitch。
每次收到 BLOCK 長度（0.12 秒）的新聲音，連同前面約 1 秒的歷史一起算特徵，
模型只生成最新的那一小段（RVC 支援只算尾端，所以很快），再用 SOLA 交叉淡化接起來。
延遲 ≈ BLOCK + FADE + SEARCH + LOOKAHEAD + 運算時間 ≈ 0.25 秒。
"""
import os
import sys
import time

import numpy as np
import scipy.signal as ss
import torch
import torch.nn.functional as F
import torchaudio.functional as AF

HERE = os.path.dirname(os.path.abspath(__file__))
RVC = os.path.join(HERE, "rvc")
sys.path.insert(0, RVC)

import logging  # noqa: E402
logging.getLogger().setLevel(logging.WARNING)
for _n in ("numba", "matplotlib", "httpx", "urllib3", "transformers"):
    logging.getLogger(_n).setLevel(logging.WARNING)

from transformers import HubertModel  # noqa: E402
from infer.module.models import SynthesizerTrnMs256NSFsid, SynthesizerTrnMs768NSFsid  # noqa: E402
from infer.rmvpe import RMVPE  # noqa: E402
from denoise.gtcrn import GTCRN  # noqa: E402

SR = 44100
ZC = SR // 100            # 10 ms，RVC 的一個音框
BLOCK = ZC * 12           # 每次處理的新聲音 0.12 秒
FADE = ZC * 4             # 交叉淡化 0.04 秒
SEARCH = ZC               # SOLA 找最吻合位置的範圍
EXTRA = ZC * 100          # 前文 1 秒（特徵和音高需要前後文）
LOOK = 4                  # 往前留幾個音框不輸出（模型在最尾端比較不準），每個 10 ms
RET = (BLOCK + FADE + SEARCH) // ZC
N = EXTRA // ZC + RET + LOOK


class HubertModelWithFinalProj(HubertModel):
    def __init__(self, config):
        super().__init__(config)
        self.final_proj = torch.nn.Linear(config.hidden_size, config.classifier_proj_size)


class StreamVC:
    def __init__(self, model="model.pth", index="index_feats.npy"):
        self.dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.half = self.dev.type == "cuda"
        dt = torch.float16 if self.half else torch.float32
        self.hubert = HubertModelWithFinalProj.from_pretrained(
            os.path.join(RVC, "assets", "hubert_base"), local_files_only=True, torch_dtype=dt).to(self.dev).eval()
        self.rmvpe = RMVPE(os.path.join(RVC, "assets", "rmvpe", "rmvpe.pt"), self.half, str(self.dev) if self.half else "cpu")
        cpt = torch.load(os.path.join(RVC, model), map_location="cpu", weights_only=True)
        cfg = cpt["config"]
        cfg[-3] = cpt["weight"]["emb_g.weight"].shape[0]
        self.v1 = cpt.get("version", "v1") == "v1"             # v1：256 維特徵（HuBERT 第 9 層＋final_proj）；v2：768 維
        net = (SynthesizerTrnMs256NSFsid if self.v1 else SynthesizerTrnMs768NSFsid)(*cfg, is_half=self.half)
        del net.enc_q
        net.load_state_dict(cpt["weight"], strict=False)
        net.eval().to(self.dev)
        net.remove_weight_norm()
        self.net = net.half() if self.half else net.float()
        self.tgt_sr = cfg[-1]
        self.sid = torch.LongTensor([0]).to(self.dev)
        idx = os.path.join(RVC, index)
        self.index = torch.from_numpy(np.load(idx)).to(self.dev, dt) if os.path.exists(idx) else None
        self.denoiser = None                    # 降噪（GTCRN，16 kHz）：講話時同時打字、背景雜音都先濾掉再轉換
        dn = os.path.join(RVC, "denoise", "gtcrn_dns3.tar")
        if os.path.exists(dn):
            m = GTCRN().eval()
            m.load_state_dict(torch.load(dn, map_location="cpu", weights_only=True)["model"])
            self.denoiser = m.to(self.dev)
            self.dn_win = torch.hann_window(512, device=self.dev).pow(0.5)
        self.use_denoise = True
        self.index_rate = 0.5       # 0 = 只用自己的特徵；越高越像訓練資料的音色，但咬字可能變糊
        self.rms_mix = 0.25         # 輸出音量跟著輸入走的程度（和 RVC 官方即時版相同）：0＝完全跟輸入，1＝用模型自己的音量
        self.pitch = 0.0
        self.target_db = -20.0
        self.max_gain_db = 30.0
        self.use_agc = True
        self.min_speech_frames = 3  # 連續 30 ms「夠大聲又有音高」才算講話（鍵盤、風扇沒有音高）
        self.reset()
        self.fade_in = (np.sin(np.linspace(0, np.pi / 2, FADE, dtype=np.float32)) ** 2)
        self.fade_out = 1.0 - self.fade_in
        for _ in range(3):              # 預熱，第一次呼叫比較慢
            self._convert(np.random.randn(N * ZC).astype(np.float32) * 0.05)

    def reset(self):
        self.sos = ss.butter(4, 70, "hp", fs=SR, output="sos")
        self.zi = np.zeros((self.sos.shape[0], 2))
        self.gain_db = 0.0
        self.noise_db = -70.0
        self.hang = 0
        self.run = 0                                # 連續「夠大聲」的 10 ms 音框數（可跨段）
        self.fbuf = np.full(150, -90.0)             # 最近 150 個沒有音高的 10 ms 音框音量，用來估背景雜音
        self.vprev = np.zeros(3 * ZC)               # 判斷有沒有音高時，需要前一段尾巴 30 ms
        self.hist = np.zeros(N * ZC, np.float32)
        self.f0_cache = np.zeros(N, np.float32)    # 音高只算最新的一小段，舊的沿用（和 RVC 官方即時版相同）
        self.tail = np.zeros(FADE + SEARCH, np.float32)

    @torch.no_grad()
    def _convert(self, wav):
        dt = torch.float16 if self.half else torch.float32
        w = torch.from_numpy(wav).to(self.dev)
        w16 = AF.resample(w, SR, 16000)                         # N*160 個取樣
        p_len = w16.shape[0] // 160
        self.w16 = None
        if self.denoiser is not None and self.use_denoise:
            w16 = self._denoise(w16)
            self.w16 = w16
        if self.v1:
            hs = self.hubert(input_values=w16.to(dt)[None], output_hidden_states=True).hidden_states[9]
            feats = self.hubert.final_proj(hs)                  # (1, ~p_len/2, 256)
        else:
            feats = self.hubert(input_values=w16.to(dt)[None]).last_hidden_state   # (1, ~p_len/2, 768)
        feats = torch.cat((feats, feats[:, -1:, :]), 1)
        if self.index is not None and self.index_rate > 0:     # 換成訓練資料裡最接近的特徵（音色更像）
            skip = (N - RET - LOOK) // 2
            q = feats[0, skip:]
            d = torch.cdist(q.float(), self.index.float())
            score, ix = torch.topk(d, 8, largest=False)
            wgt = 1.0 / (score.square() + 1e-6)
            wgt = wgt / wgt.sum(1, keepdim=True)
            mix = (self.index[ix].float() * wgt[..., None]).sum(1).to(dt)
            feats[0, skip:] = mix * self.index_rate + q * (1 - self.index_rate)
        feats = F.interpolate(feats.permute(0, 2, 1), scale_factor=2).permute(0, 2, 1)[:, :p_len]
        n16 = BLOCK * 160 // ZC + 800
        n16 = 5120 * ((n16 - 1) // 5120 + 1) - 160            # rmvpe 需要的長度（約 0.31 秒）
        f0new = self.rmvpe.infer_from_audio(w16[-n16:], thred=0.03)
        shift = BLOCK // ZC
        self.f0_cache[:-shift] = self.f0_cache[shift:].copy()
        self.f0_cache[4 - len(f0new):] = f0new[3:-1]
        f0 = self.f0_cache[-p_len:].astype(np.float64) * 2 ** (self.pitch / 12)
        mel = 1127 * np.log(1 + f0 / 700)
        mmin, mmax = 1127 * np.log(1 + 50 / 700), 1127 * np.log(1 + 1100 / 700)
        mel[mel > 0] = (mel[mel > 0] - mmin) * 254 / (mmax - mmin) + 1
        coarse = np.clip(np.rint(mel), 1, 255).astype(np.int64)
        pitch = torch.from_numpy(coarse)[None].to(self.dev)
        pitchf = torch.from_numpy(f0.astype(np.float32))[None].to(self.dev)
        skip = N - RET - LOOK
        out = self.net.infer(feats, torch.LongTensor([p_len]).to(self.dev), pitch, pitchf, self.sid,
                             skip_head=skip, return_length=RET, return_length2=RET)[0]
        out = out[0, 0].float()
        out = AF.resample(out, self.tgt_sr, SR)
        return out.cpu().numpy()[:RET * ZC]

    def _denoise(self, w16):
        """GTCRN 降噪（因果模型，每次把約 1 秒的前文一起算，不需要保存狀態）"""
        n = w16.shape[0]
        spec = torch.view_as_real(torch.stft(w16.float(), 512, 256, 512, self.dn_win, return_complex=True))   # (F, T, 2)
        enh = self.denoiser(spec[None])[0]
        y = torch.istft(torch.view_as_complex(enh.contiguous()), 512, 256, 512, self.dn_win, length=n)
        return y

    def _voiced(self, block):
        """每 10 ms 判斷有沒有音高（70～400 Hz 的週期性）。人聲有，鍵盤聲、風扇聲沒有。"""
        x = np.concatenate([self.vprev, block])
        self.vprev = block[-len(self.vprev):].copy()
        n = len(block) // ZC
        idx = np.arange(n)[:, None] * ZC + np.arange(4 * ZC)[None, :]      # 每格往前多看 30 ms，共 40 ms
        w = x[idx] * np.hanning(4 * ZC)
        f = np.fft.rfft(w, 4096, axis=1)
        r = np.fft.irfft(np.abs(f) ** 2, 4096, axis=1)
        lo, hi = SR // 400, SR // 70
        rw = np.fft.irfft(np.abs(np.fft.rfft(np.hanning(4 * ZC), 4096)) ** 2, 4096)   # 扣掉視窗本身造成的衰減（Praat 的做法）
        norm = r[:, lo:hi] / (r[:, :1] + 1e-12) / (rw[lo:hi] / rw[0])
        return norm.max(1) > 0.3                      # 實測：講話多在 0.3 以上，打字最高約 0.18

    def _match_level(self, out):
        """每 10 ms 讓輸出音量跟著輸入走：沒講話時輸入很小，模型亂生的雜音也會被壓下去"""
        if self.w16 is not None:                               # 音量跟著降噪後的聲音走（敲鍵盤的瞬間不會跟著變大聲）
            start = (N - RET - LOOK) * 160
            src = self.w16[start:start + RET * 160].float().cpu().numpy().reshape(RET, 160)
        else:
            start = (N - RET - LOOK) * ZC
            src = self.hist[start:start + RET * ZC].reshape(RET, ZC)
        dst = out[:RET * ZC].reshape(RET, ZC)
        r_in = np.sqrt(np.mean(src ** 2, 1)) + 1e-6
        r_out = np.sqrt(np.mean(dst ** 2, 1)) + 1e-6
        g = np.minimum((r_in / r_out) ** (1 - self.rms_mix), 4.0)
        g = np.interp(np.arange(RET * ZC), np.arange(RET) * ZC + ZC / 2, g)
        return (out[:RET * ZC] * g).astype(np.float32)

    def process(self, block):
        """輸入 BLOCK 個取樣（44.1kHz 單聲道 float32），回傳 BLOCK 個轉換後的取樣"""
        assert len(block) == BLOCK
        block, self.zi = ss.sosfilt(self.sos, block.astype(np.float64), zi=self.zi)
        level = 20 * np.log10(np.sqrt(np.mean(block ** 2)) + 1e-9)
        # 每 10 ms 一格看音量。講話會連續大聲很多格；打字、敲桌子只有很短的一兩下，不算講話
        fdb = 20 * np.log10(np.sqrt(np.mean(block.reshape(-1, ZC) ** 2, 1)) + 1e-9)
        voiced = self._voiced(block)
        # 背景雜音：只用「沒有音高」的音框估（講話不會把它墊高），取最近 150 格中最安靜的 10%
        # 麥克風沒聲音時會送出完全靜音，所以最低算到 -90 dB
        quiet = np.maximum(fdb[~voiced], -90.0)
        if len(quiet):
            self.fbuf = np.concatenate([self.fbuf[len(quiet):], quiet])
        self.noise_db = float(np.percentile(self.fbuf, 10))
        thr = max(self.noise_db + 12, -75)
        longest = 0
        for loud in (fdb > thr) & voiced:
            self.run = self.run + 1 if loud else 0
            longest = max(longest, self.run)
        speaking = longest >= self.min_speech_frames
        if speaking:
            self.hang = 4                                   # 講完再保持約 0.5 秒，不切掉字尾
            want = min(self.max_gain_db, max(0.0, self.target_db - level))
            self.gain_db += (want - self.gain_db) * (0.3 if want > self.gain_db else 0.6)
        else:
            self.hang = max(0, self.hang - 1)
        g = self.gain_db if self.use_agc else 0.0
        block = np.tanh(block * 10 ** (g / 20) * 1.2) / 1.2
        self.hist = np.concatenate([self.hist[BLOCK:], block.astype(np.float32)])
        if self.hang == 0:
            out = np.zeros(RET * ZC, np.float32)
        else:
            out = self._convert(self.hist)
            if len(out) < RET * ZC:
                out = np.pad(out, (0, RET * ZC - len(out)))
            out = self._match_level(out)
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
        a = np.abs(res)                                     # 柔性限幅：0.7 以上平滑壓縮，最高不超過 0.95，不會破音
        over = a > 0.7
        if over.any():
            res[over] = np.sign(res[over]) * (0.7 + 0.25 * np.tanh((a[over] - 0.7) / 0.25))
        self.tail = out[k + BLOCK:k + BLOCK + FADE + SEARCH]
        if len(self.tail) < FADE + SEARCH:
            self.tail = np.pad(self.tail, (0, FADE + SEARCH - len(self.tail)))
        return res


if __name__ == "__main__":                                  # 測試：python realtime_rvc.py 輸入.wav 輸出.wav
    import soundfile as sf
    x, sr = sf.read(sys.argv[1], dtype="float32")
    if x.ndim > 1:
        x = x.mean(1)
    if sr != SR:
        x = AF.resample(torch.from_numpy(x), sr, SR).numpy()
    vc = StreamVC(*(sys.argv[3:5]))
    outs, t = [], []
    for i in range(0, len(x) - BLOCK, BLOCK):
        t0 = time.perf_counter()
        outs.append(vc.process(x[i:i + BLOCK]))
        t.append((time.perf_counter() - t0) * 1000)
    sf.write(sys.argv[2], np.concatenate(outs), SR)
    t = np.array(t)
    print(f"block {BLOCK / SR * 1000:.0f} ms | 處理時間 平均 {t.mean():.1f} ms, 最慢 {t.max():.1f} ms, 95% {np.percentile(t, 95):.1f} ms")
