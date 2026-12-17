# 🎵 麥克風音樂混音器 Mic Music Mixer

讓你在 **Discord 和遊戲內建語音** 裡放音樂給朋友聽的 Windows 小工具，還能 **即時變聲**。

不用安裝虛擬音效卡驅動程式、不用自己調 Windows 混音：程式一開就自動運作，全部用快捷鍵操作，遊戲中也能用。

```
你的麥克風 ──(可選：即時變聲)──┐
瀏覽器的聲音（YouTube 等）──────┼─► 混音 ─► Steam Streaming Microphone ─► Discord / 遊戲
音樂檔（F1～F10 音效板）────────┘
```

## 功能

### 🎧 混音
- **擷取瀏覽器的聲音**：只錄 Chrome / Edge / Firefox / Brave / Opera / Vivaldi / Spotify 這個程式的聲音，你照常從耳機聽，不用改任何音效設定；可隨時用「擷取」開關關閉
- **混上你的麥克風**，送到 Steam 內建的虛擬麥克風（有裝 Steam 就有，不需額外驅動）
- **麥克風自動音量**：麥克風太小聲時自動放大（最多 40 dB），沒講話時自動壓低背景雜音
- **自動限幅器**：太大聲時平滑壓低，不會破音
- 斷線自動重連（瀏覽器重開、分頁換掉都會自動接回）
- 各來源獨立音量：音樂（給朋友聽）、音樂檔、麥克風、耳機監聽

### 🎹 F1～F10 音效板
- **素材庫**：選一個資料夾，裡面的音樂自動載入（會記住資料夾）
- 從素材庫 **拖曳** 歌曲到 F1～F10 格子；格子點一下試播、右鍵清除、格子之間拖曳交換
- **按住 V + F1～F10** 播放（每首只播一次；再按＝從頭重播）
- 單按 F 鍵不受影響，照常給遊戲 / 其他程式使用
- 檔案搬家也沒關係：用檔名自動在素材庫找回來

### 🗣 即時變聲（選用，需要 NVIDIA 顯示卡）
- 預設用 **RVC v2**（48k，RMVPE 抓音高）在背景服務中用 GPU 即時轉換你的聲音；沒有 RVC 模型時改用 so-vits-svc 4.0
- **按住 V + F12** 或勾選開關即可開／關；可調變調（半音）
- 可切換聲音：**習主席**（自己訓練的 RVC 模型）或 **女聲 kiki**（RVC 官方示範聲音，預設升 12 個半音），每個聲音各自記住變調
- 自動音量（麥克風太小聲會自動放大）、自動判斷背景雜音、低頻濾波
- **降噪**：變聲前先用 GTCRN 降噪模型濾掉鍵盤聲、背景雜音；只有「有音高」的聲音才會被當成講話，單獨打字不會被轉成怪聲
- 「耳機聽自己的聲音」選項：開變聲時聽到變聲後的聲音，方便確認效果
- RVC 延遲約 0.3 秒（RTX 4080 SUPER 上每 0.12 秒的聲音平均約 56 ms 轉完）；so-vits 約 0.6 秒
- 模型載入中會先靜音，不會漏出原聲

### 🖥 其他
- 自動偵測裝置插拔（耳機拔掉再插回會自動切回你選的麥克風）
- 記住視窗大小、位置與所有設定（`%USERPROFILE%\.mic_music_mixer.json`）
- 打包成單一 exe，點兩下就能用

## 快捷鍵

| 按鍵 | 功能 |
|---|---|
| **按住 V + F1～F10** | 播放格子裡的歌（每首播一次，再按從頭重播） |
| **按住 V + F12** | 即時變聲 開 / 關 |

## 使用方式

1. 電腦需要已安裝 **Steam**（提供 Steam Streaming Microphone 虛擬麥克風）。
2. 打開 `麥克風音樂混音器.exe`（可在 Releases 下載），程式會自動開始運作。
3. Discord / 遊戲的 **輸入裝置** 選 **麥克風 (Steam Streaming Microphone)**。
4. Discord 建議關閉：雜訊抑制、回音消除、自動增益控制（否則音樂和變聲會被當成雜音處理，變得模糊）。

詳細說明請見 [使用說明.md](使用說明.md)。

## 從原始碼執行 / 打包

需要 Windows 10/11 與 Python 3.10 以上。

```powershell
pip install -r requirements.txt
python mic_music_mixer.py
```

打包成 exe：

```powershell
python -m PyInstaller --noconfirm --onefile --windowed --name "麥克風音樂混音器" mic_music_mixer.py
```

## 即時變聲的安裝（選用）

變聲的執行環境很大（約 5.6 GB），要自己建立；**所有模型都打包在 [Release](../../releases/tag/v1.0) 的 `MicMixerVoice_models.zip`（約 1.4 GB）**。混音器會到 `%USERPROFILE%\Documents\MicMixerVoice` 找它：

### 一鍵安裝（推薦）

需要 NVIDIA 顯示卡、約 8 GB 空間。下載這個 repo（綠色 **Code → Download ZIP**）並解壓縮，雙擊 **`安裝變聲.bat`**。它會：

1. 檢查顯示卡與 Python 3.10～3.13（沒有的話可用 winget 安裝 Python 3.13）
2. 把 `voice/` 的程式放到 `文件\MicMixerVoice`
3. 建立 Python 環境，安裝 GPU 版 PyTorch 等套件（約 5 GB）
4. 下載 Release 的模型包並檢查 SHA-256 後解壓縮
5. 試載入習主席與 kiki 模型；桌面沒有混音器的話順便下載

中途斷掉再執行一次即可，完成的步驟會跳過。也可以在 PowerShell 執行 `install_voice.ps1 -Target <資料夾>` 裝到別的地方（混音器只會找 `文件\MicMixerVoice`）。

### 手動安裝

1. 把 [`voice/`](voice) 資料夾的內容複製到 `Documents\MicMixerVoice`
2. 在該資料夾建立 Python 環境並安裝套件：
   ```powershell
   python -m venv venv
   venv\Scripts\python -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu126
   venv\Scripts\python -m pip install -r requirements.txt
   ```
3. 下載 Release 的 `MicMixerVoice_models.zip`，解壓縮到 `Documents\MicMixerVoice`（裡面的 `說明.txt` 有每個檔案的 SHA-256）。壓縮檔包含下面全部的模型；習主席與 kiki 的 RVC 模型也直接放在 repo 的 [`voice/rvc/`](voice/rvc)。

   模型檔說明（RVC，預設）：
   - `rvc/model.pth`：習主席，RVC v2 48k（來源見 [`voice/rvc/習主席模型來源.md`](voice/rvc/習主席模型來源.md)）
   - `rvc/index_feats.npy`：特徵檢索用（從訓練時的 3_feature768 取 10000 個 KMeans 中心，float16，形狀 N×768）
   - `rvc/assets/hubert_base/`、`rvc/assets/rmvpe/rmvpe.pt`：來自 [RVC-Project](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) 的預訓練檔

   - 女聲（選用，**已附在 repo 的 [`voice/rvc/voices/kiki/`](voice/rvc/voices/kiki/)**，來源與授權見該資料夾的 [`來源.md`](voice/rvc/voices/kiki/來源.md)）：`rvc/voices/kiki/model.pth`（RVC 官方示範聲音 kikiV1，取自 [licyk/rvc-model](https://huggingface.co/licyk/rvc-model)，原出處 [lj1995/VoiceConversionWebUI](https://huggingface.co/lj1995/VoiceConversionWebUI)）＋ `index_feats.npy`（由官方 .index 轉成 10000 個特徵中心）

   或使用 so-vits-svc 4.0（沒有 `rvc/model.pth`，或設環境變數 `MICMIXER_VC=sovits` 時）：
   - `logs/44k/G_40000.pth`、`logs/44k/kmeans_10000.pt`：so-vits-svc 4.0 的聲音模型（`spk` 名稱需與 `configs/config.json` 一致）
   - `hubert/content-vec-best/`（`config.json` + `pytorch_model.bin`）：來自 Hugging Face [lengyue233/content-vec-best](https://huggingface.co/lengyue233/content-vec-best)

> 從網路下載的 `.pth` / `.pt` / `.bin` 是 pickle 格式，可能夾帶程式碼。請只使用可信來源的模型；本專案的權重載入使用 `weights_only=True`。

## 技術概要

| 部分 | 做法 |
|---|---|
| 擷取程式聲音 | Windows **Process Loopback**（`ActivateAudioInterfaceAsync` + `VAD\Process_Loopback`），純 ctypes 實作 COM，只錄指定程式（含子行程）的聲音 — [`process_loopback.py`](process_loopback.py) |
| 輸出到虛擬麥克風 | 用 **WDM-KS** 直接寫入 Steam Streaming Microphone（44.1 kHz 單聲道）；經過 Windows 混音器會讓這個驅動變調，所以必須直寫 |
| 混音 | sounddevice 回呼中混音，各來源用 FIFO 緩衝（預填防斷音），平滑峰值限幅器 |
| 全域快捷鍵 | 低階鍵盤掛鉤（`WH_KEYBOARD_LL`），只在按住 V 時攔截 F 鍵 |
| 即時變聲 | 背景服務（[`voice/vc_server.py`](voice/vc_server.py)）透過本機 TCP 收發聲音；每 0.16 秒取新聲音＋0.8 秒前文轉換，SOLA 交叉淡化接合 — [`voice/realtime_vc.py`](voice/realtime_vc.py) |
| 降噪與講話偵測 | 每 10 ms 用自相關判斷有沒有音高（70～400 Hz）＋音量，連續 30 ms 才開始轉換；轉換前用 [GTCRN](https://github.com/Xiaobin-Rong/gtcrn)（DNS3 權重，2.4 萬參數）在 16 kHz 降噪，GPU 上每段約 10 ms — [`voice/rvc/denoise/`](voice/rvc/denoise) |
| RVC 即時轉換 | 支援 v1（256 維，HuBERT 第 9 層）與 v2（768 維）、40k／48k 模型；每 0.12 秒取新聲音＋1 秒前文；RMVPE 音高只算最後一小段並快取，HuBERT/RMVPE/生成器都用 fp16；特徵檢索用 torch 取最近 8 個中心（不需要 faiss） — [`voice/realtime_rvc.py`](voice/realtime_rvc.py) |
| so-vits 模型 | so-vits-svc 4.0；內容編碼改用 transformers 版 ContentVec（第 9 層＋final_proj），不需要 fairseq / C++ 編譯器 |
| 介面 | tkinter |

## 致謝與授權

- 降噪模型（`voice/rvc/denoise/`）取自 [Xiaobin-Rong/gtcrn](https://github.com/Xiaobin-Rong/gtcrn)，MIT 授權，見 [`voice/rvc/denoise/LICENSE`](voice/rvc/denoise/LICENSE)
- RVC 推論（`voice/rvc/`）取自 [RVC-Project/Retrieval-based-Voice-Conversion-WebUI](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)，MIT 授權，見 [`voice/rvc/LICENSE`](voice/rvc/LICENSE)
- so-vits 變聲部分（`voice/`）修改自 [svc-develop-team/so-vits-svc](https://github.com/svc-develop-team/so-vits-svc) 4.0，MIT 授權，見 [`voice/LICENSE`](voice/LICENSE)
- ContentVec：[auspicious3000/contentvec](https://github.com/auspicious3000/contentvec)、[lengyue233/content-vec-best](https://huggingface.co/lengyue233/content-vec-best)

請勿使用變聲功能冒充他人進行詐騙或散布不實資訊。
