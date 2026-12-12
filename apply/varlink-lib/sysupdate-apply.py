#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["varlink"]
# ///
# pyright: basic
r"""sysupdate 通知消费者：收到 OnCompletedUpdate 就把该重启的单元重启。

systemd-sysupdate 装完东西后会向 /run/systemd/sysupdate/notify/ 下的所有套接字
广播 io.systemd.SysUpdate.Notify.OnCompletedUpdate。这个脚本就挂在那个目录里：
收到通知先 daemon-reload（让新交付的单元文件生效），再按「组件名=服务名」
的约定重启对应的单元。

套接字由 systemd 的 socket 单元负责创建和监听，启动服务时通过 LISTEN_FDS/
LISTEN_FDNAMES 传进来（fd 3），varlink 模块的 get_listen_fd() 会自动接管。
脚本里只剩业务逻辑。

同目录下要放一份 io.systemd.SysUpdate.Notify.varlink（接口定义文件，varlink 的
Python 模块按文件加载它）。

用法示例：
  python3 sysupdate-apply.py                                 # 前台跑
  SYSTEMD_SYSUPDATE_FORCE_NOTIFY=1 systemd-sysupdate update   # 强制广播一次通知
"""

import json
import subprocess
import sys
from pathlib import Path

import varlink


INTERFACE = "io.systemd.SysUpdate.Notify"

service = varlink.Service(
    vendor="Example",
    product="SysUpdateApply",
    version="1.0",
    interface_dir=Path(__file__).parent,
)


def run(*argv: str) -> None:
    """跑一条命令。失败只记日志——消费者必须尽快回复，异常会让sysupdate干等。"""
    try:
        p = subprocess.run(argv, check=False)
    except OSError as e:
        print(f"{' '.join(argv)} 调用失败：{e}", file=sys.stderr, flush=True)
        return
    if p.returncode != 0:
        print(f"{' '.join(argv)} 失败，退出码 {p.returncode}", file=sys.stderr, flush=True)


@service.interface(INTERFACE)
class Impl:
    """io.systemd.SysUpdate.Notify 的实现。"""

    def OnCompletedUpdate(
        self,
        component: str | None,
        version: str | None,
        resources: list[dict[str, str | None]] | None,
    ) -> dict:
        """sysupdate 装完东西了。component 为 None 说明是默认组件或强制广播。"""
        print(f"收到更新通知：component={component} version={version}", flush=True)
        for r in resources or []:
            print(f"  {r.get('transfer')} -> {r.get('path')}", flush=True)

        # 新交付的单元文件（含Drop-in）要先daemon-reload才会生效，
        # 否则重启起来的还是旧配置。
        run("systemctl", "daemon-reload")

        # 约定：组件名就是服务名。没有组件名（默认组件，或
        # SYSTEMD_SYSUPDATE_FORCE_NOTIFY=1 的强制广播）就没有重启目标，
        # 什么都不做。
        if not component:
            return {}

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
            return {}

        print(f"触发 systemctl try-reload-or-restart {unit}", flush=True)
        run("systemctl", "try-reload-or-restart", unit)
        return {}


class Handler(varlink.RequestHandler):
    service = service


def main() -> None:
    # systemd 的 socket 单元已经把监听套接字传进来了（LISTEN_FDS/LISTEN_FDNAMES），
    # varlink 模块的 get_listen_fd() 会接管 fd 3；括号里的地址只是脱离 systemd
    # 单跑时的兜底。
    with varlink.ThreadingServer("unix:@sysupdate-apply", Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
