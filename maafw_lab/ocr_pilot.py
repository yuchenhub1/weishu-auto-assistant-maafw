"""MaaFW 6.0 离线 OCR 可行性实验（只识别截图，不发送任何游戏输入）。

用法（在实验版目录运行）：
    python maafw_lab/ocr_pilot.py --image maafw_lab/samples/full_64.jpg

依赖已在这个实验目录的 maafw_lab/runtime 中（不进入正式工具，也不进入发布包）。
Win32Controller 只用来满足 Tasker 的初始化要求；输入方法全部为 Null，
识别直接使用传入的截图数组，没有任何点击/按键。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

LAB = Path(__file__).resolve().parent
ROOT = LAB.parent
if str(LAB / "runtime") not in sys.path:
    sys.path.insert(0, str(LAB / "runtime"))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from maa.controller import (  # noqa: E402
    MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum, Win32Controller,
)
from maa.pipeline import JOCR  # noqa: E402
from maa.resource import Resource  # noqa: E402
from maa.tasker import Tasker  # noqa: E402
from maa.toolkit import Toolkit  # noqa: E402


def pick_hwnd(explicit: int | None) -> int:
    if explicit:
        return explicit
    for window in Toolkit.find_desktop_windows():
        if getattr(window, "window_name", ""):
            return int(window.hwnd)
    raise SystemExit("找不到可用窗口句柄；可手工传 --hwnd。本实验不会点击它。")


def results(task_detail) -> list[dict]:
    rec = task_detail.nodes[0].recognition
    return [{"text": r.text, "score": r.score, "box": list(r.box)} for r in rec.all_results]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", type=Path, default=LAB / "samples" / "full_64.jpg")
    ap.add_argument("--hwnd", type=int, default=None)
    ap.add_argument("--out", type=Path, default=LAB / "ocr_pilot_result.json")
    args = ap.parse_args()

    option_dir = LAB / "runtime" / "pilot_option"
    option_dir.mkdir(exist_ok=True)
    Toolkit.init_option(str(option_dir))
    Tasker.set_stdout_level(0)  # 关闭原生层的大量日志
    hwnd = pick_hwnd(args.hwnd)
    controller = Win32Controller(
        hWnd=hwnd,
        screencap_method=MaaWin32ScreencapMethodEnum.GDI,
        mouse_method=MaaWin32InputMethodEnum.Null,
        keyboard_method=MaaWin32InputMethodEnum.Null,
    )
    controller.post_connection().wait()
    resource = Resource()
    resource.post_bundle(LAB / "runtime" / "pilot_resource").wait()
    tasker = Tasker()
    tasker.bind(resource, controller)
    if not tasker.inited:
        raise SystemExit("MaaFW Tasker 初始化失败")

    image = np.array(Image.open(args.image).convert("RGB"))
    report = {"image": str(args.image), "image_size": list(image.shape[:2]), "runs": {}}
    for name, param in [
        ("full_frame", JOCR()),
        ("money_roi_only_rec", JOCR(roi=(1770, 800, 90, 55), only_rec=True)),
    ]:
        started = time.perf_counter()
        task = tasker.post_recognition("OCR", param, image)
        detail = task.wait().get()
        elapsed = time.perf_counter() - started
        items = results(detail)
        report["runs"][name] = {"elapsed_s": elapsed, "items": items}
        print(f"[{name}] {elapsed:.3f}s, {len(items)} items")
        for item in items[:60]:
            print(" ", item["box"], f"{item['score']:.3f}", item["text"])
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("saved:", args.out)


if __name__ == "__main__":
    main()
