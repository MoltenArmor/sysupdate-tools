#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["inotify"]
# ///
# pyright: basic
r"""盯住所有sysupdate组件的current软链：指向一变就重启对应的服务单元。

用法：watch-sysupdate.py

全程自动，不需要任何参数：
  1. 轮询 /etc/sysupdate.*.d，每发现一个新组件目录就解析里面的 .transfer 文件，
     从 [Target] Path= 和 CurrentSymlink= 推出软链落在哪；
  2. 对软链所在的目录挂Inotify监听；
  3. 软链指向一变，就重启 <组件名>.service（约定：组件名就是服务名）。

为什么不用.path：.path只能按路径粒度监听，既没法「只认current这个名字」，
也没有状态对账。而CurrentSymlink的翻转（symlink_atomic：建临时软链+renameat）
才是精确的信号——它在资源已经完整落盘之后才发生。

Inotify只是门铃：收到任何事件都重新对账一次，对账对象是软链自己的inode。
每次翻转都是「新建软链+renameat覆盖」，inode必变，可以当版本计数器用。

Inotify管即时性，轮询管兜底：目标目录还没建出来时挂不上监听，那一轮翻转
靠轮询时的对账发现，代价是慢几秒。
"""

import configparser
import glob
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import inotify.adapters
import inotify.calls
import inotify.constants


# 组件定义目录：/etc/sysupdate.<组件名>.d/
DEFS_GLOB = os.getenv("SYSUPDATE_DEFS_GLOB") or "/etc/sysupdate.*.d"
# 轮询周期：既用来发现新组件，也给事件循环兜个超时
POLL_INTERVAL = 5
# 记账目录：存每个组件上次对账时的inode
STATE_DIR = Path(os.getenv("SYSUPDATE_WATCH_STATE_DIR") or "/run/sysupdate-watch")


class TransferParser(configparser.ConfigParser):
    """.transfer本来就是INI，用configparser读。

    键名保持大小写（systemd的键名是大小写敏感的），只认'='当分隔符，
    值里的%不当插值——这些都跟systemd自己的解析器对齐。
    """

    def optionxform(self, optionstr: str) -> str:
        return optionstr


def parse_transfer(path: Path) -> tuple[str | None, str | None]:
    """从.transfer文件里抠出[Target]段的Path=和CurrentSymlink=。"""
    parser = TransferParser(
        delimiters=("=",),
        interpolation=None,
        strict=False,  # 同一个键写多次，后写的赢
        allow_no_value=True,
    )
    try:
        parser.read(path, encoding="utf-8")
    except configparser.Error as e:
        print(f"{path} 解析失败：{e}", file=sys.stderr, flush=True)
        return None, None
    if "Target" not in parser:
        return None, None
    return parser["Target"].get("Path"), parser["Target"].get("CurrentSymlink")


def lookup_link(transfer: Path) -> Path | None:
    """从一份.transfer里算出软链落在哪；算不出来就没有软链可盯。"""
    target, current = parse_transfer(transfer)
    if not current:
        return None
    if not target:
        print(f"{transfer} 没有 [Target] Path=，跳过", file=sys.stderr, flush=True)
        return None
    return Path(current) if os.path.isabs(current) else Path(target) / current


def lookup_components() -> dict[str, frozenset[Path]]:
    """扫出每个组件的软链路径。

    组件名取自目录名 sysupdate.<组件名>.d；[Target] Path= 是版本目录的父目录，
    CurrentSymlink= 是落在它里面的软链名（写成绝对路径就直接用）。
    没有CurrentSymlink的组件不进表——它没有软链可盯。
    """
    found = (
        (
            d.name.removeprefix("sysupdate.").removesuffix(".d"),
            frozenset(
                link
                for t in d.glob("*.transfer")
                if (link := lookup_link(t)) is not None
            ),
        )
        for d in (Path(p) for p in glob.glob(DEFS_GLOB))
    )
    return {component: links for component, links in found if links}


def ino(link: Path) -> int | None:
    """软链自己的inode（lstat不跟随软链）。"""
    try:
        return link.lstat().st_ino
    except OSError:
        return None


def read_state(component: str) -> dict[Path, int]:
    """读记账表。读不出来就当没记过。"""
    try:
        raw = json.loads((STATE_DIR / f"{component}.json").read_text())
    except (OSError, ValueError):
        return {}
    return {Path(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def write_state(component: str, states: Mapping[Path, int]) -> None:
    """写记账表。JSON的键只能是字符串，落盘时把Path转成字符串。"""
    (STATE_DIR / f"{component}.json").write_text(
        json.dumps({str(k): v for k, v in states.items()}, indent=2)
    )


def restart_service(component: str, link: Path) -> None:
    """按「组件名=服务名」的约定重启对应单元。"""
    unit = f"{component}.service"

    # 查单元在不在。约定没对上时重启会失败，更新装上了但新版本不生效，
    # 必须报出来，不能默默吞掉。这里用LoadState而不是list-unit-files：
    # 后者只认单元文件，认不出运行时单元。
    p = subprocess.run(
        ["systemctl", "show", "-p", "LoadState", "--value", unit],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.stdout.strip() != "loaded":
        print(
            f"组件 {component} 没有对应的单元 {unit}"
            f"（LoadState={p.stdout.strip() or '未知'}），更新不会生效",
            file=sys.stderr,
            flush=True,
        )
        return

    # 指向目录=目录型软件包，必须restart（reload不会重新exec）；
    # 指向文件=单文件，try-reload-or-restart在没有ExecReload=时退化成restart。
    verb = "restart" if link.is_dir() else "try-reload-or-restart"
    print(f"{link} 指向变了，systemctl {verb} {unit}", flush=True)
    subprocess.run(["systemctl", verb, unit], check=False)


def reconcile(
    component: str, link: Path, last: int | None, states: Mapping[Path, int]
) -> dict[Path, int]:
    """对账：软链的inode变了就重启服务并记账，返回新的记账表。"""
    now = ino(link)
    if now is None or now == last:
        return dict(states)
    restart_service(component, link)
    return {**states, link: now}


def baseline(component: str, link: Path, states: Mapping[Path, int]) -> dict[Path, int]:
    """第一次见到这个软链时的基线。

    记账表里有 → 上次处理过这个软链，对不上说明我们不在的这段时间里
    软链被翻过，补一次重启；
    没有 → 第一次上线，以当前inode为基线，不重启，只记账。
    """
    last = states.get(link)
    if last is not None:
        return reconcile(component, link, last, states)
    now = ino(link)
    if now is None:
        return dict(states)
    return {**states, link: now}


def main() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    notifier = inotify.adapters.Inotify()
    components: dict[str, frozenset[Path]] = {}  # 组件名 -> 它的软链
    states: dict[str, dict[Path, int]] = {}  # 组件名 -> {软链: 上次对账时的inode}
    watched: set[Path] = set()  # 已挂Inotify的目录

    def refresh() -> None:
        """扫一遍定义目录，把新组件的软链纳入监听。"""
        for component, links in lookup_components().items():
            if component not in states:
                states[component] = read_state(component)

            # 新出现的软链：先记基线（第一次见到只记账，不重启）
            known = components.get(component, frozenset())
            table = states[component]
            for link in links - known:
                table = baseline(component, link, table)
                print(f"组件 {component} → {link}", flush=True)
            if table != states[component]:
                states[component] = table
                write_state(component, table)
            components[component] = known | links
            del table
            del known

            # 目标目录可能还没建出来（sysupdate首次安装才创建），
            # 挂不上就下一轮再试。
            for parent in {link.parent for link in links} - watched:
                try:
                    notifier.add_watch(
                        str(parent),
                        inotify.constants.IN_MOVED_TO | inotify.constants.IN_CREATE,
                    )
                except inotify.calls.InotifyError:
                    continue
                watched.add(parent)

    def reconcile_all() -> None:
        """对所有软链对账：inode变了就重启对应的服务。"""
        for component, links in components.items():
            table = states[component]
            for link in links:
                table = reconcile(component, link, table.get(link), table)
            if table != states[component]:
                states[component] = table
                write_state(component, table)

    refresh()

    while True:
        try:
            for _, type_names, watch_dir, _ in notifier.event_gen(
                timeout_s=POLL_INTERVAL, yield_nones=False
            ):
                if "IN_IGNORED" in type_names:
                    # 目录没了，内核把watch收了：从跟踪表里摘掉，
                    # 等目录回来时refresh()会重新挂。
                    # 内核已经收掉这个watch，inotify_rm_watch()必然失败，
                    # 那个异常得接住，不然整个watcher就崩在这儿了。
                    try:
                        notifier.remove_watch(watch_dir)
                    except inotify.calls.InotifyError:
                        pass
                    watched.discard(Path(watch_dir))
                reconcile_all()
        except inotify.adapters.TerminalEventException:
            # IN_Q_OVERFLOW：事件丢了，但inode对账照样能发现变化
            reconcile_all()
        # 事件循环超时了（或者刚被终端事件打断）→ 轮询一次定义目录，顺便再对一次账。
        # 对账放在这里是有用的：目标目录还没建出来时挂不上Inotify，
        # 那一轮翻转就靠这次对账兜住。
        refresh()
        reconcile_all()


if __name__ == "__main__":
    main()
