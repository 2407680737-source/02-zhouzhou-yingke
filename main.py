from __future__ import annotations

import multiprocessing
from pathlib import Path
import sys


def main():
    import argparse
    parser = argparse.ArgumentParser(description="抖音直播自动录制托盘工具")
    parser.add_argument("--smoke-test", type=Path, help="启动后验证窗口、托盘和媒体组件，写入 JSON 并退出")
    parser.add_argument("--component-test", type=Path, help="离线验证冻结子进程、签名组件和本地 Node，不访问网络")
    parser.add_argument("--probe-link", help="诊断指定主播链接，不录制也不保存直播源地址")
    parser.add_argument("--probe-report", type=Path, help="仅保存安全状态诊断 JSON")
    parser.add_argument("--show-window", action="store_true", help="启动监控时保持设置窗口可见")
    args = parser.parse_args()
    from recorder_app.runtime import SingleInstance, setup_runtime
    setup_runtime()
    if args.component_test:
        from recorder_app.diagnostics import run_component_test
        return 0 if run_component_test(args.component_test) else 2
    if args.probe_link:
        import json
        from recorder_app.config import load_cookie
        from recorder_app.platforms import DouyinProvider, ProbeError
        from recorder_app.runtime import tool_paths
        try:
            info = DouyinProvider(cookie=load_cookie(), node_path=str(tool_paths()[2])).probe(args.probe_link)
            report = {"ok": True, "is_live": info.is_live, "anchor": info.anchor_name,
                      "detail": info.detail, "source_count": len(info.sources),
                      "sources": [{"width": s.width, "height": s.height, "quality": s.quality} for s in info.sources]}
        except (ProbeError, ValueError) as exc:
            report = {"ok": False, "detail": str(exc)}
        except Exception:
            report = {"ok": False, "detail": "检测组件无法启动，请检查完整程序文件夹。"}
        if args.probe_report:
            args.probe_report.parent.mkdir(parents=True, exist_ok=True)
            args.probe_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        elif not getattr(sys, "frozen", False):
            print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 2
    import tkinter as tk
    from tkinter import messagebox
    from recorder_app.config import data_dir
    identity = str(args.smoke_test.resolve()) if args.smoke_test else str(data_dir())
    instance = SingleInstance(identity)
    root = None
    try:
        if instance.already_running:
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo("程序已经运行", "请在任务栏右下角的托盘中找到蓝色录制图标，右键打开设置。")
            return
        from recorder_app.ui import RecorderApp
        root = tk.Tk()
        RecorderApp(root, args.smoke_test, keep_window=args.show_window)
        root.mainloop()
    except Exception:
        # The full traceback may expose third-party request data; report safe guidance.
        if root is None:
            root = tk.Tk()
            root.withdraw()
        messagebox.showerror("程序启动失败", "请将完整程序文件夹解压到电脑后运行。若仍无法启动，请按使用说明重新构建或反馈问题。")
        raise
    finally:
        instance.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
