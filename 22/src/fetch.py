# -*- coding: utf-8 -*-
"""22/ 阶段 4：从「区内」源拉升级包到 staging（分块 + 断点续传 + 整包校验）。

合规红线（27 号令第十五条，见调研 §4）：**装置永不主动出网**。
源只能是：
  1. 本地目录（file:// 或直接路径）—— 区内只读目录的落地形态之一；
  2. 内网 HTTP —— host 必须在区内白名单（localhost / 私有网段 / 回环 / 链路本地）。

公网 host 一律拒绝 —— 这是可执行的反向断言（阶段 4 验收④），不是写在文档里的口号。

拉取流程：
  1. 出网判定：公网源 → 拒绝；
  2. 分块下载到 <dest>/<name>.part（HTTP Range 断点续传；中断保留 .part，重跑续传）；
  3. 整包 sha256 校验（源侧提供 <name>.sha256），坏 → 删 .part 重下（重试上限）；
  4. 通过 → 原子移到 <dest>/<name>。

★ 逐块 sha256 简化为「整包 sha256 校验」：语义等价（坏数据不落 staging，被发现后重取），
  块级「只重下坏块」是弱网下的效率优化，留作后续。这里保证的是**正确性**而非吞吐。
"""
import hashlib
import ipaddress
import os
import sys
from urllib.parse import urlparse
from urllib.request import Request, urlopen

BLOCK_SIZE = 1 << 20          # 1 MB 分块
MAX_RETRY = 3


class FetchError(RuntimeError):
    pass


class Interrupted(FetchError):
    """下载中途被中断（模拟断网 / 真实网络抖动），.part 已保留可续传。"""


def is_internal_source(source: str) -> bool:
    """源是否区内。本地路径 / localhost / 私有网段 / 回环 / 链路本地 → True；公网 → False。"""
    if "://" not in source:
        return True
    u = urlparse(source)
    host = u.hostname or ""
    if host in ("localhost", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # 域名：非白名单一律拒绝（出网）
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _name_of(source: str) -> str:
    return os.path.basename(urlparse(source).path) or "package.tar"


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _http_download(url: str, part: str, block_size: int, interrupt_hook) -> None:
    downloaded = os.path.getsize(part) if os.path.isfile(part) else 0
    headers = {"Range": "bytes=%d-" % downloaded} if downloaded > 0 else {}
    req = Request(url, headers=headers)
    resp = urlopen(req, timeout=30)
    if downloaded > 0 and resp.status != 206:
        downloaded = 0  # 服务器不支持 Range，重头来
    mode = "ab" if downloaded > 0 else "wb"
    with open(part, mode) as f:
        while True:
            chunk = resp.read(block_size)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            if interrupt_hook and interrupt_hook(downloaded):
                raise Interrupted()
    resp.close()


def _file_copy(src: str, part: str, block_size: int, interrupt_hook) -> None:
    downloaded = os.path.getsize(part) if os.path.isfile(part) else 0
    mode = "ab" if downloaded > 0 else "wb"
    with open(src, "rb") as s, open(part, mode) as d:
        s.seek(downloaded)
        while True:
            chunk = s.read(block_size)
            if not chunk:
                break
            d.write(chunk)
            downloaded += len(chunk)
            if interrupt_hook and interrupt_hook(downloaded):
                raise Interrupted()


def fetch(source: str, dest_dir: str, expected_sha256: str = "",
          interrupt_hook=None, block_size: int = BLOCK_SIZE,
          max_retry: int = MAX_RETRY) -> str:
    """拉包到 dest_dir/<name>，返回落盘路径。

    interrupt_hook(downloaded_bytes) -> bool：返回 True 时中断（模拟断网，供测试）。
    """
    if not is_internal_source(source):
        raise FetchError("拒绝出网源：%s（装置永不主动出网）" % source)
    os.makedirs(dest_dir, exist_ok=True)
    name = _name_of(source)
    dest = os.path.join(dest_dir, name)
    part = dest + ".part"

    for attempt in range(1, max_retry + 1):
        if "://" in source:
            _http_download(source, part, block_size, interrupt_hook)
        else:
            _file_copy(source, part, block_size, interrupt_hook)
        if expected_sha256:
            got = _sha256_file(part)
            if got != expected_sha256.lower():
                if os.path.isfile(part):
                    os.remove(part)  # 坏 → 丢弃重下
                if attempt < max_retry:
                    print("[fetch] 整包 sha256 不符（第 %d 次），丢弃重下" % attempt)
                    continue
                raise FetchError("整包 sha256 不符且重试耗尽：%s" % name)
        break
    os.replace(part, dest)
    return dest
