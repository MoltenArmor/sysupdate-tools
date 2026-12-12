#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
# pyright: basic
r"""sysupdate 通知消费者：零依赖版。

systemd-sysupdate 装完东西后会向 /run/systemd/sysupdate/notify/ 下的所有套接字
广播 io.systemd.SysUpdate.Notify.OnCompletedUpdate。varlink 的线协议其实极简：
一条消息 = 一个JSON对象 + 一个NUL字节。这个脚本用标准库的 socket 和 json 就把它
实现了，不需要 varlink 模块。

socket 单元用 Accept=yes：systemd 负责 accept()，把**已连接**的套接字当作 fd 3
传进来（LISTEN_FDS=1、LISTEN_FDNAMES=varlink）。所以脚本既不用 listen()，
也不用 accept()，一个进程一条连接，读一条、回一条，然后退出。

用法示例：
  systemctl start sysupdate-apply.socket
  varlinkctl call /run/systemd/sysupdate/notify/io.example.apply \
      io.systemd.SysUpdate.Notify.OnCompletedUpdate '{"component":"caddy"}'
"""

import json
import socket
import subprocess
import sys

METHOD = "io.systemd.SysUpdate.Notify.OnCompletedUpdate"


def run(*argv: str) -> None:
    """跑一条命令。失败只记日志——消费者必须尽快回复，异常会让sysupdate干等。"""
    try:
        p = subprocess.run(argv, check=False)
    except OSError as e:
        print(f"{' '.join(argv)} 调用失败：{e}", file=sys.stderr, flush=True)
        return
    if p.returncode != 0:
        print(f"{' '.join(argv)} 失败，退出码 {p.returncode}", file=sys.stderr, flush=True)


def main() -> None:
    # socket activation：systemd 已经 accept() 过了，把**已连接**的套接字当作
    # fd 3 传进来。
    conn = socket.socket(fileno=3)
    # 防止进程无限Hang
    conn.settimeout(30)

    # varlink 的一条消息 = 一个JSON对象 + 一个NUL字节。sysupdate 对每个套接字
    # 只发一条消息就等回复，所以这里读一帧就够了。
    frame = conn.recv(65536)
    while b"\0" not in frame and (chunk := conn.recv(65536)):
        frame += chunk
    if b"\0" not in frame:
        # 没读全一帧：对端断了，没什么可回
        return
    frame, _, _ = frame.partition(b"\0")

    # 一定要回包：不回的话sysupdate会一直等到5分钟超时。业务逻辑出岔子
    # 也不能把异常冒出去，冒出去同样等于没回包。
    try:
        req = json.loads(frame)
        params = req.get("parameters") or {}

        if req.get("method") != METHOD:
            reply = {
                "error": "org.varlink.service.MethodNotFound",
                "parameters": {"method": req.get("method")},
            }
        else:
            component = params.get("component")
            version = params.get("version")
            print(f"收到更新通知：component={component} version={version}", flush=True)
            for r in params.get("resources") or []:
                print(f"  {r.get('transfer')} -> {r.get('path')}", flush=True)

            # 新交付的单元文件（含Drop-in）要先daemon-reload才会生效，
            # 否则重启起来的还是旧配置。
            run("systemctl", "daemon-reload")

            # 约定：组件名就是服务名。没有组件名（默认组件，或
            # SYSTEMD_SYSUPDATE_FORCE_NOTIFY=1 的强制广播）就没有重启目标，
            # 什么都不做。
            if component:
                unit = f"{component}.service"

                # 查单元在不在。list-unit-files的JSON输出顶层是数组，空结果时它
                # 自己会返回-ENOENT，所以判据只能是JSON里的内容。查不动就当查不到，
                # 但异常不能抛出去——抛出去消费者就不回包，sysupdate干等5分钟。
                try:
                    p = subprocess.run(
                        ["systemctl", "list-unit-files", "-o", "json", unit],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    found = any(f.get("unit_file") == unit for f in json.loads(p.stdout))
                except (OSError, json.JSONDecodeError) as e:
                    print(f"查 {unit} 失败：{e}", file=sys.stderr, flush=True)
                    found = False

                if not found:
                    # 约定没对上：更新装上了，但这个组件没有对应的服务单元，
                    # 新版本不会生效。必须报出来，不能默默吞掉。
                    print(f"组件 {component} 没有对应的单元 {unit}，更新不会生效", file=sys.stderr, flush=True)
                else:
                    print(f"触发 systemctl try-reload-or-restart {unit}", flush=True)
                    run("systemctl", "try-reload-or-restart", unit)

            reply = {}
    except Exception as e:
        print(f"处理通知失败：{e!r}", file=sys.stderr, flush=True)
        reply = {"error": "org.varlink.service.InvalidParameter", "parameters": {"detail": str(e)}}

    conn.sendall(json.dumps(reply).encode() + b"\0")


if __name__ == "__main__":
    main()
