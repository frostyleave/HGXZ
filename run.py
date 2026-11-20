#!/usr/bin/env python3
"""以常驻模式启动 HGXZ，定时任务只刷新元数据（不下载视频）。

启动后立即执行一次 metadata-only 同步，之后每天按 ``--schedule`` 执行，
同时开启 WebUI。WebUI 中手动触发的同步同样只刷新元数据。

用法::

    python run.py                       # 使用同目录下的 config.json
    python run.py --schedule 03:30 --port 8099
    python run.py --config D:/path/config.json

其余参数会原样透传给 ``python -m HGXZ.cli``，例如 ``--schedule``、
``--port``、``--config``。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault('PYTHONUNBUFFERED', '1')
os.environ.setdefault('PYTHONIOENCODING', 'utf-8')

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        pass

from HGXZ.cli import main  # noqa: E402  (path set up above)


def _has_option(args: list[str], name: str) -> bool:
    return any(arg == name or arg.startswith(name + '=') for arg in args)


def build_argv(user_args: list[str]) -> list[str]:
    argv = ['--daemon', '--metadata-only']
    if not _has_option(user_args, '--config'):
        argv += ['--config', str(ROOT / 'config.json')]
    return argv + user_args


if __name__ == '__main__':
    sys.argv = [sys.argv[0], *build_argv(sys.argv[1:])]
    raise SystemExit(main())
