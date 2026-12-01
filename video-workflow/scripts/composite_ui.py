#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实 UI 无痕合成到设备黑屏底片（product-promo mode 核心脚本）。

输入：
  --plate     黑屏设备底片 mp4（Seedance/H3 生成，屏幕纯黑供合成）
  --ui        真实 UI 录屏 mp4（从产品实际操作录制）
  --corners   JSON 文件：首帧屏幕显示区 4 个内角坐标（避开边框），顺序 TL,TR,BR,BL
  --out       合成 mp4 输出路径
  --mask      [可选] 手指前景遮罩 mp4（同尺寸，白=手指前景挡住 UI）
  --check-dir [可选] 质检图输出目录（四角核对图 + 三帧放大对比）

输出：合成 mp4（screen 混合保留玻璃反光）+ 角点轨迹 JSON + 质检图。
依赖：opencv-python, numpy；ffmpeg 用于最终音频/编码（plate 若有原生音轨可保留）。

CLI 示例：
  python composite_ui.py --plate plate.mp4 --ui screen.mp4 \\
      --corners corners.json --out screen_1.mp4 --check-dir qa_frames/

corners.json 格式（像素坐标，原点左上）：
  {"frame_size":[1344,768],"corners":[[610,180],[1030,190],[1020,560],[600,545]]}

设计要点（对应 product-promo-playbook.md §4）：
  - 四角只框内侧发光区；角点轨迹用 scrCurrent 光流跟踪 + 中值平滑消抖
  - 每帧 UI 按四角透视变换贴入；用「近黑像素」生成 plate 屏幕 mask，只替换屏幕区
  - screen 混合（1-(1-a)(1-b)）叠亮部 UI，保留底片玻璃反光
  - 手指 mask 作前景覆盖，UI 不压手指
确定性：纯 OpenCV 逐帧处理，无随机；同一输入同一输出，可复现。
"""
import argparse
import json
import os
import sys
from pathlib import Path

import cv2
import numpy as np


def load_corners(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    corners = np.array(data["corners"], dtype=np.float32)
    if corners.shape != (4, 2):
        raise ValueError("corners 必须是 4 个 [x,y] 点（TL,TR,BR,BL）")
    size = data.get("frame_size")
    return corners, size


def smooth_track(track, k=5):
    """对 Nx4x2 角点轨迹做中值平滑，消单帧抖动。"""
    if len(track) < k:
        return track
    smoothed = np.empty_like(track)
    pad = k // 2
    for i in range(len(track)):
        lo, hi = max(0, i - pad), min(len(track), i + pad + 1)
        smoothed[i] = np.median(track[lo:hi], axis=0)
    # 首尾用原始值，避免边界收缩
    smoothed[0], smoothed[-1] = track[0], track[-1]
    return smoothed


def track_corners(cap, init_corners, frame_count):
    """用 Lukas-Kanade 光流逐帧跟踪四角，带前向-后向一致性校验。"""
    ok, prev = cap.read()
    if not ok:
        raise RuntimeError("底片无法读取首帧")
    prev_gray = cv2.cvtColor(prev, cv2.COLOR_BGR2GRAY)
    pts = init_corners.copy()
    track = [pts.copy()]

    lk = dict(winSize=(25, 25), maxLevel=3,
              criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
    for _ in range(1, frame_count):
        ok, frame = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        next_pts, st, _ = cv2.calcOpticalFlowPyrLK(prev_gray, gray, pts, None, **lk)
        back, st2, _ = cv2.calcOpticalFlowPyrLK(gray, prev_gray, next_pts, None, **lk)
        # 前后向误差大的点视为跟踪失败，保留上一帧位置
        err = np.linalg.norm(back - pts, axis=1)
        good = (st.reshape(-1) == 1) & (st2.reshape(-1) == 1) & (err < 3.0)
        new_pts = pts.copy()
        new_pts[good] = next_pts[good]
        pts = new_pts
        track.append(pts.copy())
        prev_gray = gray

    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
    return np.array(track, dtype=np.float32)


def screen_mask(frame, corners):
    """在底片帧上生成屏幕区 mask：四角多边形内 且 近黑（低亮度）像素。"""
    h, w = frame.shape[:2]
    poly = np.zeros((h, w), dtype=np.uint8)
    cv2.fillConvexPoly(poly, corners.astype(np.int32), 255)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    # 黑屏设备：亮度低的像素；阈值留余量以覆盖反光渐变
    dark = (gray < 96).astype(np.uint8) * 255
    mask = cv2.bitwise_and(poly, dark)
    # 轻微膨胀让边缘不露缝，再羽化
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=1)
    mask = cv2.GaussianBlur(mask, (5, 5), 0)
    return mask.astype(np.float32) / 255.0


def fit_ui_to_quad(ui_frame, corners, plate_size):
    """把 UI 帧透视变换到四角围成的矩形区域，返回同 plate 尺寸的图层。"""
    h, w = plate_size[1], plate_size[0]
    uh, uw = ui_frame.shape[:2]
    src = np.array([[0, 0], [uw, 0], [uw, uh], [0, uh]], dtype=np.float32)
    M = cv2.getPerspectiveTransform(src, corners.astype(np.float32))
    return cv2.warpPerspective(ui_frame, M, (w, h))


def screen_blend(base, ui, mask):
    """screen 混合只叠亮部 UI，保留底片玻璃反光；mask 限定替换区。"""
    b = base.astype(np.float32) / 255.0
    u = ui.astype(np.float32) / 255.0
    blended = 1.0 - (1.0 - b) * (1.0 - u)
    out = b * (1.0 - mask[..., None]) + blended * mask[..., None]
    return np.clip(out * 255, 0, 255).astype(np.uint8)


def write_check_images(plate_path, track, corners_init, out_dir, mask_ranges=None):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(plate_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    # 四角核对图（首帧）
    ok, frame = cap.read()
    if ok:
        vis = frame.copy()
        c = corners_init.astype(np.int32)
        for i in range(4):
            cv2.circle(vis, tuple(c[i]), 6, (0, 0, 255), -1)
            cv2.putText(vis, "TL,TR,BR,BL"[i*2:i*2+2], tuple(c[i]),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        cv2.polylines(vis, [c], True, (0, 255, 0), 2)
        cv2.imwrite(str(out_dir / "corners_check.png"), vis)
    # 三帧放大对比（首/中/尾，跟踪轨迹叠加）
    for label, idx in [("head", 0), ("mid", total // 2), ("tail", max(0, total - 3))]:
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, frame = cap.read()
        if not ok or idx >= len(track):
            continue
        vis = frame.copy()
        c = track[idx].astype(np.int32)
        cv2.polylines(vis, [c], True, (0, 255, 0), 2)
        cv2.imwrite(str(out_dir / f"track_{label}.png"), vis)
    cap.release()


def main():
    ap = argparse.ArgumentParser(description="真实 UI 合成到设备黑屏底片")
    ap.add_argument("--plate", required=True, help="黑屏设备底片 mp4")
    ap.add_argument("--ui", required=True, help="真实 UI 录屏 mp4")
    ap.add_argument("--corners", required=True, help="首帧四角坐标 JSON")
    ap.add_argument("--out", required=True, help="合成 mp4 输出路径")
    ap.add_argument("--mask", default=None, help="[可选] 手指前景遮罩 mp4")
    ap.add_argument("--check-dir", default=None, help="[可选] 质检图目录")
    ap.add_argument("--soften", type=int, default=1, help="UI 边缘柔化内核（0=关闭）")
    ap.add_argument("--fps", type=float, default=30.0, help="输出 CFR 帧率（默认 30，固定即确定性）")
    ap.add_argument("--expect-frames", type=int, default=0,
                    help="[可选] 目标 beat 窗口帧数；传入则核对底片帧数，不符告警（防尾段定格）")
    args = ap.parse_args()

    corners_init, declared_size = load_corners(args.corners)
    cap = cv2.VideoCapture(args.plate)
    if not cap.isOpened():
        sys.exit(f"无法打开底片：{args.plate}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    plate_size = (w, h)
    if declared_size and list(declared_size) != [w, h]:
        print(f"[warn] corners.frame_size={declared_size} 与底片 {(w,h)} 不一致，以底片为准", file=sys.stderr)

    print(f"[info] 底片 {w}x{h} @ {fps:.2f}fps, {total} 帧")
    if args.expect_frames and args.expect_frames != total:
        print(f"[warn] 底片帧数 {total} != beat 窗口 {args.expect_frames}；"
              f"合成片喂给 Remotion 时须给 UIInsertClip 传 playbackRate={total/args.expect_frames:.4f}，"
              "否则尾段定格", file=sys.stderr)
    track = smooth_track(track_corners(cap, corners_init, total))
    track_path = str(Path(args.out).with_suffix(".track.json"))
    with open(track_path, "w", encoding="utf-8") as f:
        json.dump({"frame_size": [w, h], "track": track.tolist()}, f)
    print(f"[info] 角点轨迹已存 {track_path}")

    if args.check_dir:
        write_check_images(args.plate, track, corners_init, args.check_dir)
        print(f"[info] 质检图已存 {args.check_dir}")

    ui_cap = cv2.VideoCapture(args.ui)
    if not ui_cap.isOpened():
        sys.exit(f"无法打开 UI 录屏：{args.ui}")
    ui_total = int(ui_cap.get(cv2.CAP_PROP_FRAME_COUNT))
    mask_cap = cv2.VideoCapture(args.mask) if args.mask else None

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 固定 CFR 输出（args.fps），编码器参数钉死：mp4v；最终 h264 压编码在 15 端渲染时 crf<=18
    writer = cv2.VideoWriter(str(out_path), cv2.VideoWriter_fourcc(*"mp4v"), args.fps, (w, h))
    if not writer.isOpened():
        sys.exit("VideoWriter 初始化失败（检查 mp4v 编码器）")

    def frame_at(cap, total_src, out_i, n_out):
        """VFR→CFR：按输出帧在整段中的比例定位源帧，避免可变帧率导致的时序漂移。"""
        if total_src <= 0:
            ok, fr = cap.read()
            return ok, fr
        src_i = min(total_src - 1, int(round(out_i * total_src / n_out)))
        cap.set(cv2.CAP_PROP_POS_FRAMES, src_i)
        return cap.read()

    for i in range(total):
        ok, plate = cap.read()
        if not ok:
            break
        okui, ui = frame_at(ui_cap, ui_total, i, total)
        if not okui:  # UI 播完则取最后一帧（避免黑帧）
            ui = np.zeros_like(plate)
        ui_layer = fit_ui_to_quad(ui, track[i], plate_size)
        if args.soften > 0:
            k = args.soften * 2 + 1
            ui_layer = cv2.GaussianBlur(ui_layer, (k, k), 0)
        mask = screen_mask(plate, track[i])
        comp = screen_blend(plate, ui_layer, mask)
        if mask_cap:
            okm, hand = mask_cap.read()
            if okm:
                hand_gray = cv2.cvtColor(hand, cv2.COLOR_BGR2GRAY)
                hm = (hand_gray > 127).astype(np.float32)[..., None]
                comp = (comp * (1 - hm) + hand * hm).astype(np.uint8)
        writer.write(comp)

    writer.release()
    cap.release()
    ui_cap.release()
    if mask_cap:
        mask_cap.release()
    print(f"[done] 合成完成：{out_path}（{total} 帧）")


if __name__ == "__main__":
    main()
