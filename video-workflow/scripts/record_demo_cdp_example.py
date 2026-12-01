#!/usr/bin/env python3
"""重录一条连续真实 UI 演示：输入 → 发送 → 周报结果 → 追问 → 三条要点。"""
import io
import json
import time
import urllib.request
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

BASE = Path(r"C:/Users/26566/AppData/Roaming/orca/chat-scratch/fb59f5ea5ff9fc902ee99ca0d0c523e8/moli_promo/video-assets")
W, H = 1183, 785
FPS = 30
OUT = BASE / "v6_demo_full.mp4"


def frame(pg):
    return cv2.cvtColor(np.array(Image.open(io.BytesIO(pg.screenshot())).convert("RGB")), cv2.COLOR_RGB2BGR)


def writer(path):
    return cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))


def rec(pg, vw, n):
    for _ in range(n):
        vw.write(frame(pg))


def wait_ready():
    for _ in range(20):
        try:
            json.load(urllib.request.urlopen("http://127.0.0.1:9229/json/list", timeout=2))
            return True
        except Exception:
            time.sleep(1)
    return False


def wait_done(pg, check, max_s=90):
    for _ in range(max_s * 10):
        txt = pg.locator("body").inner_text(timeout=5000)
        if "停止生成" not in txt and check(txt):
            return True
        time.sleep(0.1)
    return False


def main():
    if not wait_ready():
        raise SystemExit("CDP 9229 not ready")
    vw = writer(OUT)
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp("http://127.0.0.1:9229")
        pg = [q for c in b.contexts for q in c.pages if q.title()][0]

        pg.get_by_text("新建任务", exact=False).first.click()
        pg.wait_for_timeout(1500)
        rec(pg, vw, 60)

        ed = pg.locator("[contenteditable=true]").first
        demo = "把这段项目进展整理成周报：宣讲页初稿完成，交付清单已出，三个部门对齐，下周三发布。下周补示例、走验收、发内网。"
        ed.click()
        for ch in demo:
            pg.keyboard.type(ch, delay=12)
            rec(pg, vw, 2)
        rec(pg, vw, 36)

        pg.keyboard.press("Enter")
        ok1 = wait_done(pg, lambda t: "本周进展" in t and "下周计划" in t, 90)
        print("weekly result:", ok1, flush=True)
        sc = pg.locator(".min-h-0.flex-1.overflow-x-hidden.overflow-y-auto").first
        try:
            sc.evaluate("e=>e.scrollTop=0")
        except Exception:
            pass
        rec(pg, vw, 150)

        ed2 = pg.locator("[contenteditable=true]").last
        ed2.click()
        pg.keyboard.type("把上面的周报收紧成三条要点，方便我直接发群里。", delay=12)
        rec(pg, vw, 45)
        pg.keyboard.press("Enter")
        ok2 = wait_done(pg, lambda t: t.count("要点") > 2 or ("1." in t and "2." in t and "3." in t), 90)
        print("three points result:", ok2, flush=True)
        rec(pg, vw, 210)

        pg.screenshot(path=str(BASE / "v6_demo_end.png"))
        b.close()
    vw.release()
    cap = cv2.VideoCapture(str(OUT))
    frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    print(f"recorded {OUT} frames={frames} duration={frames/FPS:.1f}s", flush=True)


if __name__ == "__main__":
    main()
