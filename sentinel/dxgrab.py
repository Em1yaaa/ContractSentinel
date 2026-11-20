"""独立进程的 DXGI 采集器（2026-11-20）。

为什么单独一个进程：dxcam 在 Qt 主进程内始终失败（DXGI/COM 与 Qt 的 D3D 抢同一复制接口，
实测 906 次失败），但独立脚本里完全正常。所以把采集放到子进程，用共享内存把最新帧
交给主进程消费——绕开冲突，且不影响主进程帧率。

共享内存布局（版本 1）：
  偏移 0  : uint64  seq        （帧序号，写入后自增；主进程据此判断是否有新帧）
  偏移 8  : float64 ts         （time.monotonic() 时间戳）
  偏移 16 : uint32  width
  偏移 20 : uint32  height
  偏移 24 : 帧数据 BGRA，stride = width*4
"""
import argparse
import ctypes
import struct
import sys
import time
from multiprocessing import shared_memory

HEADER = struct.Struct("<QdII")   # seq, ts, w, h
HDR_SIZE = 24

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shm", required=True)
    ap.add_argument("--x", type=int, required=True)
    ap.add_argument("--y", type=int, required=True)
    ap.add_argument("--w", type=int, required=True)
    ap.add_argument("--h", type=int, required=True)
    ap.add_argument("--fps", type=int, default=60)
    args = ap.parse_args()

    import dxcam

    region = (args.x, args.y, args.x + args.w, args.y + args.h)
    size = HDR_SIZE + args.w * args.h * 4
    shm = shared_memory.SharedMemory(name=args.shm, create=True, size=size)
    cam = None
    seq = 0
    try:
        cam = dxcam.create(output_color="BGRA")
        cam.start(region=region, target_fps=args.fps, video_mode=True)
        print("ready", flush=True)
        while True:
            try:
                arr = cam.get_latest_frame()
            except Exception:
                time.sleep(0.02)
                continue
            if arr is None:
                continue
            h, w = arr.shape[0], arr.shape[1]
            if w != args.w or h != args.h:
                continue
            seq += 1
            shm.buf[0:HDR_SIZE] = HEADER.pack(seq, time.monotonic(), w, h)
            shm.buf[HDR_SIZE:HDR_SIZE + w * h * 4] = arr.tobytes()
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return 1
    finally:
        try:
            if cam is not None:
                cam.stop()
        except Exception:
            pass
        try:
            shm.close()
            shm.unlink()
        except Exception:
            pass
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
