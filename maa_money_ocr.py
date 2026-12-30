"""实验版：MaaFramework OCR 资金数字主识别器。

仅实验分支使用。当前正式工具不需要、也不应该 import 这个模块。
运行库/模型放在 maafw_lab/runtime（本地实验文件，不进正式发布包）。

本分支读取资金默认直接走这里（不再先跑旧金色数字模板），奖励三选一也通过
本模块的 recognize_texts() 读取干员名字辅助选择。安全性：只做 OCR；
Win32Controller 的鼠标/键盘方法固定为 Null，仅用于
MaaFW Tasker 绑定初始化，不会发送输入。截图由调用方传入。
"""
from __future__ import annotations

import re
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

import numpy as np

ROOT = Path(__file__).resolve().parent
RUNTIME_DIR = ROOT / "maafw_lab" / "runtime"
RESOURCE_DIR = RUNTIME_DIR / "pilot_resource"


class MaaMoneyOCR:
    """MaaFW OCR资金识别器，支持后台预热。

    - 普通调用：第一次 read_money 时同步加载运行库/模型并识别。
    - 后台预热：start_warmup() 立刻返回，由后台线程加载模型并跑一次样图，
      把首次真实读资金的冷启动延迟藏到运行启动阶段。read_money 如遇预热
      未完成会等待那把锁（不会并发操作同一个Tasker）。
    """

    def __init__(self, target_window: str = "明日方舟", min_confidence: float = 0.50,
                 runtime_dir: Optional[Path] = None, hwnd: Optional[int] = None,
                 on_warmup_done: Optional[Callable[[bool, str], None]] = None) -> None:
        self.target_window = target_window or "明日方舟"
        self.min_confidence = float(min_confidence)
        self.runtime_dir = Path(runtime_dir) if runtime_dir else RUNTIME_DIR
        self.hwnd = hwnd
        self.last_error = ""
        self._on_warmup_done = on_warmup_done
        self._lock = threading.RLock()
        self._tasker = None
        self._controller = None
        self._resource = None
        self._warmed = False
        self._init_error = ""
        self._warmup_thread: Optional[threading.Thread] = None

    def _ensure(self) -> None:
        if self._tasker is not None:
            return
        with self._lock:
            if self._tasker is not None:
                return
            if self._init_error:
                raise RuntimeError(self._init_error)
            runtime = self.runtime_dir.resolve()
            if not (runtime / "pilot_resource" / "model" / "ocr" / "rec.onnx").is_file():
                raise RuntimeError("找不到实验版 MaaOCR 模型 maafw_lab/runtime/pilot_resource/model/ocr")
            if str(runtime) not in sys.path:
                sys.path.insert(0, str(runtime))
            # 源码运行时从 maafw_lab/runtime/maa 导入；打包后 maa 由 PyInstaller
            # 放在解包根目录，这里同样能导入，只有OCR模型需通过 --add-data 带进来。
            try:
                import maa as _maa_package  # noqa: F401
            except Exception as exc:  # pragma: no cover - 环境相关
                raise RuntimeError(f"找不到实验版 MaaFW 运行库：{exc}") from exc
            import winapi
            from maa.controller import (
                MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum, Win32Controller,
            )
            from maa.resource import Resource
            from maa.tasker import Tasker
            from maa.toolkit import Toolkit

            hwnd = self.hwnd if self.hwnd is not None else winapi.find_window(self.target_window)
            if hwnd is None:
                raise RuntimeError(f"找不到目标窗口「{self.target_window}」")
            option_dir = runtime / "app_option"
            option_dir.mkdir(exist_ok=True)
            Toolkit.init_option(str(option_dir))
            Tasker.set_stdout_level(0)  # 不把原生层debug日志灌到用户界面
            controller = Win32Controller(
                hWnd=hwnd,
                screencap_method=MaaWin32ScreencapMethodEnum.GDI,
                mouse_method=MaaWin32InputMethodEnum.Null,  # 只做OCR，绝不发输入
                keyboard_method=MaaWin32InputMethodEnum.Null,
            )
            if not controller.post_connection().wait().succeeded:
                raise RuntimeError("MaaFW 只读控制器初始化失败")
            resource = Resource()
            if not resource.post_bundle(RESOURCE_DIR).wait().succeeded:
                raise RuntimeError("MaaOCR 模型加载失败")
            tasker = Tasker()
            if not tasker.bind(resource, controller) or not tasker.inited:
                raise RuntimeError("MaaOCR Tasker 初始化失败")
            # 持有引用，避免被GC；此时才发布已就绪状态
            self._controller, self._resource, self._tasker = controller, resource, tasker

    def _run_ocr_locked(self, shot_rgb: np.ndarray, *, only_rec: bool = True):
        """调用方须已持有 self._lock，且已经 _ensure()。"""
        from maa.pipeline import JOCR
        image = np.ascontiguousarray(shot_rgb, dtype=np.uint8)
        task = self._tasker.post_recognition("OCR", JOCR(only_rec=only_rec), image)
        return task.wait().get()

    @staticmethod
    def _warmup_image() -> np.ndarray:
        """用录屏样本的资金区域触发 rec 模型真正加载；缺失时退回小灰图。"""
        sample = ROOT / "maafw_lab" / "samples" / "full_64.jpg"
        try:
            from PIL import Image
            with Image.open(sample) as im:
                return np.ascontiguousarray(np.asarray(im.convert("RGB"))[800:855, 1770:1860])
        except Exception:
            return np.zeros((55, 90, 3), dtype=np.uint8)

    @property
    def is_warm(self) -> bool:
        with self._lock:
            return bool(self._warmed)

    def start_warmup(self) -> None:
        """启动后台预热并立即返回（重复调用只启动一次）。"""
        with self._lock:
            if self._warmed or self._init_error:
                return
            if self._warmup_thread is not None and self._warmup_thread.is_alive():
                return
            thread = threading.Thread(target=self._warmup_worker,
                                      name="maa-money-ocr-warmup", daemon=True)
            self._warmup_thread = thread
        thread.start()

    def _warmup_worker(self) -> None:
        ok = False
        error = ""
        try:
            with self._lock:
                self._ensure()
                # post_recognition第一次调用才会真正加载 rec.onnx；样图OCR才是真预热。
                self._run_ocr_locked(self._warmup_image())
                self._warmed = True
                self.last_error = ""
            ok = True
        except Exception as exc:  # noqa: BLE001 - 后台预热不能把程序带崩
            with self._lock:
                self._init_error = str(exc)
                self.last_error = str(exc)
            error = str(exc)
        callback = self._on_warmup_done
        if callback is not None:
            try:
                callback(ok, error)
            except Exception:
                pass

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """测试/诊断用：等后台预热结束；返回是否已经预热成功。"""
        thread = self._warmup_thread
        if thread is not None:
            thread.join(timeout)
        return self.is_warm

    def read_money(self, shot_rgb: np.ndarray) -> Optional[tuple[int, float]]:
        """对紧贴资金数字区域的截图做单行OCR，只接受纯数字且置信度够高。"""
        if shot_rgb is None or getattr(shot_rgb, "ndim", 0) != 3 or shot_rgb.shape[2] != 3:
            self.last_error = "截图不是RGB三通道"
            return None
        if shot_rgb.shape[0] < 8 or shot_rgb.shape[1] < 8:
            self.last_error = "资金区域太小"
            return None
        try:
            with self._lock:
                self._ensure()
                detail = self._run_ocr_locked(shot_rgb)
                self._warmed = True  # 模型已经实际跑过
        except Exception as exc:  # noqa: BLE001 - 交给上层：资金视为未知
            self.last_error = str(exc)
            raise
        self.last_error = ""
        if detail is None or not getattr(detail, "nodes", None):
            self.last_error = "MaaOCR 没有返回结果"
            return None
        try:
            results = detail.nodes[0].recognition.all_results
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"MaaOCR 结果结构异常：{exc}"
            return None
        best: Optional[tuple[int, float, str]] = None
        texts: list[str] = []
        for item in results:
            raw = str(getattr(item, "text", ""))
            texts.append(raw)
            text = re.sub(r"[\s,，]", "", raw).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
            if not re.fullmatch(r"\d{1,4}", text):
                continue
            try:
                score = float(getattr(item, "score", 0.0))
            except (TypeError, ValueError):
                continue
            if best is None or score > best[1]:
                best = (int(text), score, raw)
        if best is None:
            self.last_error = f"OCR 没读到纯数字：{texts!r}"
            return None
        if best[1] < self.min_confidence:
            self.last_error = f"OCR 读到 {best[2]} 但置信度 {best[1]:.3f} 低于 {self.min_confidence:.2f}"
            return None
        return best[0], best[1]

    def recognize_texts(self, shot_rgb: np.ndarray) -> list[tuple[str, float, tuple[int, int, int, int]]]:
        """整图OCR，返回 [(文字,置信度,(x,y,w,h)), ...]，供奖励选项认名字。

        只读传入截图；不会发送输入。调用方必须检查置信度并只与已知干员名匹配。
        """
        if shot_rgb is None or getattr(shot_rgb, "ndim", 0) != 3 or shot_rgb.shape[2] != 3:
            raise ValueError("MaaOCR 输入不是RGB三通道截图")
        try:
            with self._lock:
                self._ensure()
                detail = self._run_ocr_locked(shot_rgb, only_rec=False)
                self._warmed = True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            raise
        self.last_error = ""
        if detail is None or not getattr(detail, "nodes", None):
            self.last_error = "MaaOCR 没有返回结果"
            return []
        try:
            results = detail.nodes[0].recognition.all_results
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"MaaOCR 结果结构异常：{exc}"
            return []
        out: list[tuple[str, float, tuple[int, int, int, int]]] = []
        for item in results:
            try:
                text = str(getattr(item, "text", ""))
                score = float(getattr(item, "score", 0.0))
                x, y, w, h = (int(v) for v in item.box[:4])
            except (TypeError, ValueError):
                continue
            if text:
                out.append((text, score, (x, y, w, h)))
        return out

    def __call__(self, shot_rgb: np.ndarray) -> Optional[tuple[int, float]]:
        return self.read_money(shot_rgb)

    def close(self) -> None:
        # 显式释放引用；native对象在析构时清理。只在后期退出时调用。
        with self._lock:
            self._tasker = None
            self._resource = None
            self._controller = None
            self._warmed = False
