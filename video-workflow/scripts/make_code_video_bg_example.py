#!/usr/bin/env python3
"""把 1183x785 真实 UI 录屏合成到 1920x1080 纯代码背景，无白边。"""
import cv2
import numpy as np

SRC = r"C:/Users/26566/AppData/Roaming/orca/chat-scratch/fb59f5ea5ff9fc902ee99ca0d0c523e8/moli_promo/video-assets/v6_demo_full.mp4"
OUT = r"C:/Users/26566/AppData/Roaming/orca/chat-scratch/fb59f5ea5ff9fc902ee99ca0d0c523e8/moli_promo/public/assets/video/v6_demo_full_1080.mp4"
W, H = 1920, 1080
MARGIN_X, TOP = 150, 2
IW, IH = 1620, 1070


def make_bg(f: int) -> np.ndarray:
    y, x = np.mgrid[0:H, 0:W]
    # warm dark gradient, subtle vignette and animated glow (all pure code)
    base = np.zeros((H, W, 3), np.float32)
    warm = np.array([23, 18, 15], np.float32)
    cool = np.array([9, 13, 19], np.float32)
    t = np.clip((x / W * 0.55 + y / H * 0.35), 0, 1)[..., None]
    base[:] = warm * (1 - t) + cool * t
    cx = W * 0.72 + np.sin(f * 0.004) * 60
    cy = H * 0.28 + np.cos(f * 0.003) * 30
    d = np.sqrt((x - cx) ** 2 + (y - cy) ** 2)
    glow = np.exp(-d / 340.0)[..., None]
    base += glow * np.array([36, 17, 5], np.float32)
    vign = np.clip(((x - W / 2) / (W / 2)) ** 2 + ((y - H / 2) / (H / 2)) ** 2, 0, 1)[..., None]
    base -= vign * np.array([9, 7, 5], np.float32)
    return np.uint8(np.clip(base, 0, 255))


def main():
    cap = cv2.VideoCapture(SRC)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    vw = cv2.VideoWriter(OUT, cv2.VideoWriter_fourcc(*"mp4v"), fps, (W, H))
    idx = 0
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        bg = make_bg(idx)
        ui = cv2.resize(fr, (IW, IH), interpolation=cv2.INTER_LANCZOS4)
        x0, y0 = MARGIN_X, TOP
        # soft shadow
        shadow = np.zeros((H, W, 3), np.uint8)
        sx0, sy0 = x0 + 10, y0 + 14
        cv2.rectangle(shadow, (sx0, sy0), (sx0 + IW, sy0 + IH), (0, 0, 0), -1)
        shadow = cv2.GaussianBlur(shadow, (0, 0), 28)
        bg = cv2.addWeighted(bg, 1.0, shadow, 0.55, 0)
        bg[y0:y0+IH, x0:x0+IW] = ui
        cv2.rectangle(bg, (x0-2, y0-2), (x0+IW+2, y0+IH+2), (245, 130, 11), 3)
        vw.write(bg)
        idx += 1
    cap.release(); vw.release()
    print(OUT, idx, "frames", idx / fps, "s")


if __name__ == "__main__":
    main()
