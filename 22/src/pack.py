# -*- coding: utf-8 -*-
"""22/ 打包工具（构建机侧）—— 把一个版本目录打成 OTA 升级包。

用法：
    python 22/src/pack.py <source_dir> <version> --out <out.tar> --key <keyfile> [--from <ver>]

产出 tar 内成员：
    MANIFEST.json    逐文件 sha256 + version + from_version
    MANIFEST.sig     对 MANIFEST.json 的签名（见 sig.py）
    payload/...      版本目录内容

★ 只含不可变文件（源码树 + 预编译二进制）；数据（shared/）由阶段 0 外置，
  打包时绝不打进包 —— 这是「升级不碰数据」在打包侧的保证。
"""
import argparse
import io
import os
import sys
import tarfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import manifest  # noqa: E402
import sig  # noqa: E402


def build_package(source_dir, version, out_path, key, from_version=""):
    m = manifest.build_manifest(source_dir, version, from_version)
    text = manifest.manifest_text(m)
    signature = sig.sign(text.encode("utf-8"), key)

    with tarfile.open(out_path, "w") as tf:
        data = text.encode("utf-8")
        info = tarfile.TarInfo("MANIFEST.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

        data = signature.encode("ascii")
        info = tarfile.TarInfo("MANIFEST.sig")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

        # payload/：MANIFEST.files 存的是 sha256，这里要 collect_files 拿真实路径
        for rel, abs_ in sorted(manifest.collect_files(source_dir).items()):
            tf.add(abs_, arcname="payload/" + rel)

    return m


def main():
    ap = argparse.ArgumentParser(description="22/ 打包 OTA 升级包（构建机侧）")
    ap.add_argument("source_dir", help="版本目录（其内容即 payload）")
    ap.add_argument("version", help="版本号，如 v1.16.0")
    ap.add_argument("--out", required=True, help="输出 .tar 路径")
    ap.add_argument("--key", required=True, help="签名密钥文件")
    ap.add_argument("--from", dest="from_version", default="", help="升级前提版本（可空）")
    args = ap.parse_args()

    key = sig.load_key(args.key)
    m = build_package(args.source_dir, args.version, args.out, key, args.from_version)
    print("[PACK OK] %s -> %s（version=%s，%d 个文件）"
          % (args.source_dir, args.out, args.version, len(m["files"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
