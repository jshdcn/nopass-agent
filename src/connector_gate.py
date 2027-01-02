#!/usr/bin/python3
"""systemd ExecCondition 入口：MODE=webhook 时跳过常驻连接器进程。

只做一件事——读实例级 MODE，决定这条 unit 要不要启动：

- ``webhook``：宿主 receive 进程内完成验签与事件处理，退出码 1 让 systemd
  跳过启动（unit 记为 conditioned，不算失败，不触发 Restart）；
- ``long`` / ``both`` / 未声明：退出码 0，按原样启动连接器进程。
  未声明时仍交给连接器自己报错退出，保持与 0.3.0 一致的行为。

退出码语义遵循 systemd.service(5)：1-254 为条件不满足，255 及以上为条件检查
自身出错（unit 判定失败，便于发现脚本或参数问题）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webhook_adapter as A  # noqa: E402


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        sys.stderr.write("用法：connector_gate.py <channel>\n")
        return 255
    channel = argv[0].strip()
    if channel not in A.MODE_ENV:
        sys.stderr.write(f"未知渠道：{channel}\n")
        return 255
    mode = A.mode_of(channel)
    if mode == "webhook":
        print(f"{channel}: MODE=webhook，由宿主进程内处理回调，跳过常驻进程")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
