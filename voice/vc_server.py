"""
即時變聲服務（由麥克風音樂混音器自動啟動，不需要自己開）

只在本機 127.0.0.1 上和混音器溝通，不連網路：
  混音器 → 服務： b"A" + uint32 取樣數 + float32 聲音      （麥克風聲音，44.1kHz 單聲道）
                  b"P" + float32                          （變調，半音）
  服務 → 混音器： b"R"                                    （模型載入完成）
                  b"A" + uint32 取樣數 + float32 聲音      （變聲後的聲音）
                  b"E" + uint32 長度 + utf-8 錯誤訊息
混音器斷線時，服務會自己結束。
"""
import os
import queue
import socket
import struct
import sys
import threading
import traceback

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 47391
VOICE = sys.argv[2] if len(sys.argv) > 2 else "xi"      # xi＝習主席（rvc/model.pth）；其他＝rvc/voices/<名稱>/


def recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return bytes(buf)


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(1)
    srv.settimeout(120)
    conn, _ = srv.accept()                 # 先接受連線，讓混音器知道服務已啟動、正在載入
    srv.close()
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    send_lock = threading.Lock()

    def send(data):
        with send_lock:
            conn.sendall(data)

    try:
        import numpy as np
        here = os.path.dirname(os.path.abspath(__file__))
        if VOICE != "xi":                                 # 其他 RVC 聲音（例如女聲 kiki）
            d = os.path.join("voices", VOICE)
            if not os.path.exists(os.path.join(here, "rvc", d, "model.pth")):
                raise FileNotFoundError(f"找不到聲音模型 rvc/{d}/model.pth")
            from realtime_rvc import StreamVC, BLOCK
            vc = StreamVC(os.path.join(d, "model.pth"), os.path.join(d, "index_feats.npy"))
        elif os.path.exists(os.path.join(here, "rvc", "model.pth")) and os.environ.get("MICMIXER_VC") != "sovits":
            from realtime_rvc import StreamVC, BLOCK      # RVC：延遲較低（約 0.3 秒）
            vc = StreamVC()
        else:
            from realtime_vc import StreamVC, BLOCK       # so-vits 4.0（約 0.6 秒）
            vc = StreamVC()
    except Exception:
        msg = traceback.format_exc().encode("utf-8")
        send(b"E" + struct.pack("<I", len(msg)) + msg)
        return
    send(b"R")

    jobs = queue.Queue()

    def worker():
        while True:
            block = jobs.get()
            if block is None:
                return
            if jobs.qsize() > 3:           # 跟不上就丟掉舊的，避免延遲越來越大
                while jobs.qsize() > 1:
                    jobs.get_nowait()
                vc.reset()
            try:
                out = vc.process(block).astype(np.float32)
            except Exception:
                out = np.zeros(BLOCK, np.float32)
            try:
                send(b"A" + struct.pack("<I", len(out)) + out.tobytes())
            except OSError:
                return

    threading.Thread(target=worker, daemon=True).start()
    pending = np.zeros(0, np.float32)
    try:
        while True:
            kind = recv_exact(conn, 1)
            if kind == b"A":
                n = struct.unpack("<I", recv_exact(conn, 4))[0]
                x = np.frombuffer(recv_exact(conn, n * 4), np.float32)
                pending = np.concatenate([pending, x])
                while len(pending) >= BLOCK:
                    jobs.put(pending[:BLOCK].copy())
                    pending = pending[BLOCK:]
            elif kind == b"P":
                vc.pitch = struct.unpack("<f", recv_exact(conn, 4))[0]
            else:
                break
    except (ConnectionError, OSError):
        pass
    finally:
        jobs.put(None)
        conn.close()


if __name__ == "__main__":
    main()
