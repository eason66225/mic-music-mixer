# RVC 原本的設定檔很大；即時變聲只需要這個函式（給 rmvpe 決定用 GPU 半精度）
import torch


def get_device_dtype_sm(idx):
    if not torch.cuda.is_available():
        return torch.device("cpu"), torch.float32, 0.0, 0.0
    major, minor = torch.cuda.get_device_capability(idx)
    sm = major + minor / 10.0
    mem = torch.cuda.get_device_properties(idx).total_memory / 1024 ** 3
    return torch.device(f"cuda:{idx}"), (torch.float16 if sm >= 7.0 else torch.float32), sm, mem
