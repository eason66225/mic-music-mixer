<#
  麥克風音樂混音器 — 即時變聲一鍵安裝
  做的事：
    1. 檢查 NVIDIA 顯示卡與 Python（3.10～3.13；沒有的話可用 winget 安裝 3.13）
    2. 把變聲程式（repo 的 voice/）放到  文件\MicMixerVoice
    3. 建立 Python 環境，安裝 GPU 版 PyTorch 和其他套件（約 5 GB）
    4. 從 GitHub Release 下載模型包（約 1.4 GB），檢查 SHA-256 後解壓縮
    5. 試載入模型，確認可以用；桌面沒有混音器的話順便下載
  中途斷掉可以直接再執行一次，已經完成的步驟會跳過。
#>
param(
    [string]$Target = (Join-Path ([Environment]::GetFolderPath("MyDocuments")) "MicMixerVoice"),
    [switch]$Yes          # 不詢問，全部用預設答案
)
$ErrorActionPreference = "Continue"     # 外部程式（pip、python）會往 stderr 印警告，用結束碼判斷成敗
$ProgressPreference = "SilentlyContinue"
$Repo = "eason66225/mic-music-mixer"
$ModelsUrl = "https://github.com/$Repo/releases/download/v1.0/MicMixerVoice_models.zip"
$ExeUrl = "https://github.com/$Repo/releases/download/v1.0/MicMusicMixer.exe"
$CodeUrl = "https://github.com/$Repo/archive/refs/heads/main.zip"
$TorchIndex = "https://download.pytorch.org/whl/cu126"

function Step($n, $text) { Write-Host ""; Write-Host "[$n/5] $text" -ForegroundColor Cyan }
function Ok($text) { Write-Host "  [OK] $text" -ForegroundColor Green }
function Warn($text) { Write-Host "  [!] $text" -ForegroundColor Yellow }
function Fail($text) { Write-Host ""; Write-Host "[X] $text" -ForegroundColor Red; exit 1 }
function Ask($q) {
    if ($Yes) { return $true }
    return (Read-Host "  $q (Y/N)") -match '^[Yy]'
}
function Run($exe, [string[]]$argv) {
    & $exe @argv
    if ($LASTEXITCODE -ne 0) { Fail "執行失敗：$exe $($argv -join ' ')" }
}

Write-Host "麥克風音樂混音器 — 即時變聲安裝" -ForegroundColor White
Write-Host "安裝位置：$Target"

# ---------------------------------------------------------------- 1. 檢查環境
Step 1 "檢查顯示卡與 Python"
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($smi) {
    $gpu = (& nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null | Select-Object -First 1)
    Ok "顯示卡：$gpu"
} else {
    Warn "找不到 NVIDIA 顯示卡（或驅動程式）。即時變聲需要 NVIDIA 顯示卡，用 CPU 會慢到無法即時。"
    if (-not (Ask "仍要繼續安裝嗎？")) { exit 1 }
}

function Find-Python {
    foreach ($v in "3.13", "3.12", "3.11", "3.10") {
        try {
            $p = (& py "-$v" -c "import sys; print(sys.executable)" 2>$null)
            if ($LASTEXITCODE -eq 0 -and $p) { return $p.Trim() }
        } catch { }
    }
    foreach ($name in "python", "python3") {
        $c = Get-Command $name -ErrorAction SilentlyContinue
        if ($c -and $c.Source -notlike "*WindowsApps*") {
            $ver = (& $c.Source -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null)
            if ($ver -in "3.10", "3.11", "3.12", "3.13") { return $c.Source }
        }
    }
    return $null
}

$venvPy = Join-Path $Target "venv\Scripts\python.exe"
$py = $null
if (-not (Test-Path $venvPy)) {
    $py = Find-Python
    if (-not $py) {
        Warn "找不到 Python 3.10～3.13。"
        if ((Get-Command winget -ErrorAction SilentlyContinue) -and (Ask "要用 winget 安裝 Python 3.13 嗎？")) {
            Run winget @("install", "-e", "--id", "Python.Python.3.13", "--scope", "user", "--accept-source-agreements", "--accept-package-agreements")
            $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
            $py = Find-Python
        }
        if (-not $py) { Fail "請先到 https://www.python.org/downloads/ 安裝 Python 3.13（勾選 Add to PATH），再執行一次。" }
    }
    Ok "Python：$py"
} else {
    Ok "已有 Python 環境：$venvPy"
}

# ---------------------------------------------------------------- 2. 變聲程式
Step 2 "放入變聲程式"
$src = Join-Path $PSScriptRoot "voice"
$tmpCode = $null
if (-not (Test-Path (Join-Path $src "vc_server.py"))) {
    Write-Host "  從 GitHub 下載程式…"
    $tmpCode = Join-Path $env:TEMP "micmixer_code"
    Remove-Item $tmpCode -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $tmpCode | Out-Null
    Run curl.exe @("-fL", "--retry", "3", "-o", "$tmpCode\code.zip", $CodeUrl)
    Expand-Archive "$tmpCode\code.zip" $tmpCode -Force
    $src = Get-ChildItem $tmpCode -Directory | ForEach-Object { Join-Path $_.FullName "voice" } | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $src) { Fail "下載的程式裡找不到 voice 資料夾" }
}
New-Item -ItemType Directory -Force $Target | Out-Null
# 不覆蓋已經在的模型與環境，只更新程式
robocopy $src $Target /E /NFL /NDL /NJH /NJS /NP /XD venv __pycache__ | Out-Null
if ($LASTEXITCODE -ge 8) { Fail "複製程式失敗（robocopy $LASTEXITCODE）" }
if ($tmpCode) { Remove-Item $tmpCode -Recurse -Force -ErrorAction SilentlyContinue }
Ok "程式已放到 $Target"

# ---------------------------------------------------------------- 3. Python 套件
Step 3 "建立 Python 環境與安裝套件（第一次約 5 GB，需要一段時間）"
if (-not (Test-Path $venvPy)) {
    Run $py @("-m", "venv", (Join-Path $Target "venv"))
}
$have = (& $venvPy -c "import torch, torchaudio, transformers, librosa, soundfile, sklearn, scipy; print(torch.cuda.is_available())" 2>$null)
if ($LASTEXITCODE -eq 0) {
    Ok "套件已安裝（CUDA 可用：$have）"
} else {
    Run $venvPy @("-m", "pip", "install", "--upgrade", "pip", "--disable-pip-version-check", "-q")
    Write-Host "  安裝 GPU 版 PyTorch…"
    Run $venvPy @("-m", "pip", "install", "torch", "torchaudio", "--index-url", $TorchIndex, "--disable-pip-version-check")
    Write-Host "  安裝其他套件…"
    Run $venvPy @("-m", "pip", "install", "-r", (Join-Path $Target "requirements.txt"), "--disable-pip-version-check")
    Ok "套件安裝完成"
}

# ---------------------------------------------------------------- 4. 模型
Step 4 "下載並解壓縮模型包（約 1.4 GB）"
$need = @("rvc\model.pth", "rvc\assets\hubert_base\pytorch_model.bin", "rvc\assets\rmvpe\rmvpe.pt", "rvc\voices\kiki\model.pth", "logs\44k\G_40000.pth")
$missing = $need | Where-Object { -not (Test-Path (Join-Path $Target $_)) -or (Get-Item (Join-Path $Target $_)).Length -lt 1MB }
if (-not $missing) {
    Ok "模型已在"
} else {
    $zip = @((Join-Path $PSScriptRoot "MicMixerVoice_models.zip"),
             (Join-Path ([Environment]::GetFolderPath("UserProfile")) "Downloads\MicMixerVoice_models.zip")) |
           Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $zip) {
        $zip = Join-Path $Target "MicMixerVoice_models.zip"
        Write-Host "  下載中（可中斷，再執行會接著下載）…"
        Run curl.exe @("-fL", "--retry", "5", "-C", "-", "-o", $zip, $ModelsUrl)
    }
    Write-Host "  解壓縮並檢查 SHA-256…"
    $unzip = @'
import sys, zipfile, hashlib, os
zp, dst = sys.argv[1], sys.argv[2]
z = zipfile.ZipFile(zp)
z.extractall(dst)
want = {}
for line in z.read("說明.txt").decode("utf-8").splitlines():
    p = line.split()
    if len(p) == 2 and len(p[0]) == 64:
        want[p[1]] = p[0]
bad = []
for f, h in want.items():
    d = hashlib.sha256()
    with open(os.path.join(dst, f), "rb") as fh:
        for b in iter(lambda: fh.read(1 << 22), b""):
            d.update(b)
    if d.hexdigest() != h:
        bad.append(f)
print("BAD " + " ".join(bad) if bad else f"OK {len(want)}")
'@
    $tmpPy = Join-Path $env:TEMP "micmixer_unzip.py"
    Set-Content -Path $tmpPy -Value $unzip -Encoding UTF8
    $res = (& $venvPy $tmpPy $zip $Target)
    Remove-Item $tmpPy -ErrorAction SilentlyContinue
    if ($res -notlike "OK*") { Fail "模型檔檢查不符（$res）。請刪掉 $zip 後再執行一次。" }
    Ok "模型就緒（$($res.Substring(3)) 個檔案 SHA-256 正確）"
    if ($zip -eq (Join-Path $Target "MicMixerVoice_models.zip")) { Remove-Item $zip }
}

# ---------------------------------------------------------------- 5. 測試
Step 5 "試載入變聲模型"
Push-Location $Target
$test = (& $venvPy -c "import realtime_rvc as R, torch; R.StreamVC(); R.StreamVC('voices/kiki/model.pth', 'voices/kiki/index_feats.npy'); print('OK', torch.cuda.is_available())" 2>$null | Select-Object -Last 1)
Pop-Location
if ($test -notlike "OK*") { Fail "模型載入失敗。可以在 $Target 執行：venv\Scripts\python realtime_rvc.py 來看錯誤訊息。" }
if ($test -like "*False") { Warn "模型可以載入，但沒有用到顯示卡（CUDA 不可用），變聲會很慢。" } else { Ok "習主席、女聲 kiki 都能載入（使用顯示卡）" }

$desk = [Environment]::GetFolderPath("Desktop")
$exe = Join-Path $desk "麥克風音樂混音器.exe"
if (-not (Test-Path $exe)) {
    if (Ask "桌面沒有混音器，要順便下載嗎？") {
        Run curl.exe @("-fL", "--retry", "3", "-o", $exe, $ExeUrl)
        Ok "已下載到桌面：麥克風音樂混音器.exe"
    }
}

Write-Host ""
Write-Host "安裝完成！打開混音器，勾選「即時變聲」或按住 V + F12 就能用。" -ForegroundColor Green
