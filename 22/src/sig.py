# -*- coding: utf-8 -*-
"""22/ 签名/验签 —— 升级包 MANIFEST 的完整性认证。

★ 当前是「验签结构」的占位实现：HMAC-SHA256（共享密钥，对称）。
  这不是最终签名算法 —— 涉网后要按 27 号令第十二条换 X.509 数字证书 / 国密 SM2
  （见《远程OTA方案调研》§5.4，算法待甲方安全方案拍板）。
  为什么先占位：阶段 2 的重点是「验签结构 + 失败分支」，算法可后换；
  HMAC 是标准库零依赖里唯一能真实区分「好签名 / 坏签名」的最小实现。

  替换点 = 本文件 sign() / verify() 两个函数。换成真公钥验签时，上层
  （pack.py / ota.py）不用动 —— 它们只认「sign(内容,密钥) → sig / verify(内容,sig,密钥) → bool」
  这个接口形状。

密钥文件：对称密钥（构建机与现场共享同一把）。
"""
import hashlib
import hmac


def sign(payload: bytes, key: bytes) -> str:
    """HMAC-SHA256 签名，返回 hex。"""
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def verify(payload: bytes, sig_hex: str, key: bytes) -> bool:
    """恒定时长比对（hmac.compare_digest），返回签名是否有效。"""
    if not sig_hex:
        return False
    try:
        want = bytes.fromhex(sig_hex)
    except ValueError:
        return False
    got = hmac.new(key, payload, hashlib.sha256).digest()
    return hmac.compare_digest(want, got)


def load_key(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()
