"""14/ — 设备接入参数（平台侧：序列化、落盘）

为什么需要这份模块：
    点表已经有「配置通道①：约定文件路径」（`pointmap.py` 写 `active.csv`，
    13/ 启动时读它）。但**接入参数**（IP / 端口 / 从站号）一直只存在数据库里 ——
    用户在 15/ 界面上填完，13/ 与 07/ 却仍然必须靠命令行 `--host ... --port ...`
    才连得上。于是现场出现两种难查的不一致：
      · 界面上写着 192.168.1.10，命令行敲的是 192.168.1.1 —— 两边都不报错；
      · 现场工程师换了人，没人知道该敲哪一串参数。
    这正是本项目最忌讳的「看起来在工作」。

本模块把接入参数**也**落成端侧能直接读的文件 —— 「配置通道②」：

    15/ 表单 ──PUT──▶ 14/ 写 device_conn 表
                       └─▶ 原子写 config/point-map/active.conn
                                    └─▶ 13/ 07/ 启动时读它（不给 --host 时）

★ 与 active.csv **同目录、同一次保存、同生共死**。
  为什么同目录：一次装配 = 一组接入参数 + 一份点表（见 schema.sql 的
  device_conn 注释），两者必须来自同一次保存，否则会出现「新 IP 连旧点表」。
  为什么由 `pointmap.map_dir()` 定目录：目录约定只能有一处（环境变量
  EMS_POINT_MAP_DIR 同时覆盖两者），多一处就会分叉。

★ 文件格式刻意用 `key=value` 而不是 CSV / JSON：
  · CSV 是给「一行一个点」的表格用的，接入参数是标量键值，套表格反而绕；
  · JSON 在 C++ 侧要么引第三方库、要么手写解析器 —— 本项目通篇只用标准库，
    为一个十来行的配置引入解析器不划算。
  · `key=value` 现场肉眼可读、Excel 也能开（按 `=` 分列）。

★ 未知键**硬失败**（不忽略）：
  拼错一个键名（`hots=` / `prot=`）如果被静默忽略，程序会退回默认值去连 ——
  连的是另一台设备、另一个端口，而屏幕上一切正常。宁可当场报错。
  这是与 13/ 的 loader 逐条对齐的行为（见 13/src/device_conn_conf.h）。

纯标准库，零第三方依赖 —— 与 14/ 其余部分一致。
"""

from __future__ import annotations

import os
import re
import tempfile
from typing import Any, Optional

import pointmap

# ---------------------------------------------------------------------
# 路径约定 —— 与 active.csv 同目录
# ---------------------------------------------------------------------
CONN_NAME = "active.conn"

# 文件格式版本。将来加字段时改这里，两侧一起变（老端侧读到新格式会明确报错，
# 而不是把不认识的字段默默丢掉）。
FORMAT_TAG = "ems-device-conn/1"

# 文件的键。顺序 = 落盘顺序（现场肉眼比对时稳定，不随 dict 顺序漂移）。
KEYS = [
    "format", "device_id", "protocol", "source_kind",
    "host", "port", "unit_id", "sim_host", "sim_port",
    "poll_period_ms", "timeout_ms", "auto_reconnect", "enabled",
    "saved_at", "username",
]

# 必填键。少了任何一个，端侧都无法确定"连哪台设备" —— 一律拒绝。
REQUIRED = [
    # ★ host 不在 REQUIRED 里（v1.5 起）：它的必填性由形态决定 ——
    #   真实源必须有地址，模拟源可以没有（连的是模拟器）。这里若继续列着，
    #   接模拟源的文件会被判成"缺必填键"，而它其实完全合法。
    "format", "device_id", "protocol", "port", "unit_id",
    "poll_period_ms", "timeout_ms", "auto_reconnect", "enabled",
]
# ★ v1.5 的 source_kind / sim_host / sim_port **刻意不进 REQUIRED**：
#   老文件（v1.2 写出来的）里没有这三个键，缺了只能理解为 'real' ——
#   那时候不可能有人配过模拟源。把它们列为必填会让所有存量文件当场失效。
#   反方向是安全的：新文件写出的新键，老端侧会**硬失败**（未知键），
#   不会静默按默认值连到一台没人以为在连的设备上。

# 只给人看的元信息，端侧不解析（缺了不影响连接）
META = ["saved_at", "username"]

PROTOCOLS = ("modbus_tcp",)

# 对端形态（v1.5）。与 13/src/device_conn_conf.h 的 source_kind_code() 逐条对齐。
#   real = 现场设备（host/port/unit 有意义，sim_* 不参与）
#   sim  = 模拟源（sim_host/sim_port 是端侧实际连的地址，host 可以为空 ——
#          调试期常见"模拟器已经能跑、真机还没到货"）
SOURCE_KINDS = ("real", "sim")
SIM_HOST_DEFAULT = "127.0.0.1"
SIM_PORT_DEFAULT = 1502          # 17/ 高保真设备模拟器的默认监听口

PORT_MIN, PORT_MAX = 1, 65535
UNIT_ID_MIN, UNIT_ID_MAX = 1, 247      # 0 是广播地址，不能作为正常从站
POLL_MIN_MS, POLL_MAX_MS = 10, 60000
TIMEOUT_MIN_MS, TIMEOUT_MAX_MS = 10, 60000

_RE_HOST = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,62}$")


class ConnConfError(Exception):
    """接入参数文件不合法。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# =====================================================================
# 路径
# =====================================================================
def conn_path() -> str:
    """接入参数文件路径。目录与点表共用 `pointmap.map_dir()`。"""
    return os.path.join(pointmap.map_dir(), CONN_NAME)


def conn_path_in_dir(directory: str) -> str:
    """指定目录下的接入参数路径（测试用，避免去改环境变量）。"""
    return os.path.join(directory, CONN_NAME)


def conn_path_for(device_id: str) -> str:
    """某台设备的接入参数路径：`<id>.conn`，与 `<id>.csv` 同 stem 同目录。

    为什么 flat 不到子目录：一次装配 = 一份点表 + 一份接入参数
    （见 schema.sql 的 device_conn 注释），两者用同一个 stem 放在一起，
    现场 `ls` 一眼能看出哪台缺哪份。13/src/device_conn_set.h 的目录约定
    也写的是这一份，两处必须一致。

    ★ 只用 `pointmap._safe_id()` 做文件名过滤：设备号进文件名的地方已经
      有这一道（点表就是 `<id>.csv`），再写一套过滤规则迟早分叉。
    """
    return os.path.join(pointmap.map_dir(), f"{pointmap._safe_id(device_id)}.conn")


# =====================================================================
# 归一化
# =====================================================================
def _as_int(v: Any, lo: int, hi: int, label: str) -> int:
    if isinstance(v, bool):
        raise ConnConfError(f"{label} 应为整数，实际是 {v!r}")
    if isinstance(v, int):
        n = v
    else:
        s = str(v).strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise ConnConfError(f"{label} 应为整数，实际是「{s}」")
        n = int(s)
    if not (lo <= n <= hi):
        raise ConnConfError(f"{label} 应在 {lo}..{hi}，实际是 {n}")
    return n


def _as_flag(v: Any, label: str) -> int:
    if isinstance(v, bool):
        return 1 if v else 0
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return 1
    if s in ("0", "false", "no", "off"):
        return 0
    raise ConnConfError(f"{label} 应为 0/1，实际是「{v}」")


def normalize(conn: dict) -> dict:
    """把外部传入的接入参数（DB 行 / 前端 JSON / 文件解析结果）转成规范形式。

    三种来源的字段类型不一样（DB 是 INTEGER、前端是 int/float/bool、
    文件全是字符串），所以按类型分派，不强行 str()。**幂等**。
    """
    # 形态先定，因为它决定 host 是不是必填（sim 时端侧连的是模拟器）。
    kind = str(conn.get("source_kind") or "real").strip().lower()
    if kind not in SOURCE_KINDS:
        raise ConnConfError(
            f"对端形态(source_kind)应为 {'/'.join(SOURCE_KINDS)}，实际是「{kind}」")

    host = str(conn.get("host") or "").strip()
    if kind == "real" and not host:
        raise ConnConfError(
            "设备地址(host)为空 —— 真实源没有地址，端侧无法确定连哪台设备")
    if host and not _RE_HOST.match(host):
        raise ConnConfError(
            f"设备地址应是 IPv4 或主机名（只允许字母数字与 . _ -），实际是「{host}」")

    sim_host = str(conn.get("sim_host") or "").strip() or SIM_HOST_DEFAULT
    if not _RE_HOST.match(sim_host):
        raise ConnConfError(
            f"模拟源地址(sim_host)应是 IPv4 或主机名，实际是「{sim_host}」")

    proto = str(conn.get("protocol") or "modbus_tcp").strip().lower()
    if proto not in PROTOCOLS:
        raise ConnConfError(f"协议应为 {'/'.join(PROTOCOLS)}，实际是「{proto}」")

    device_id = str(conn.get("device_id") or "").strip()
    if not device_id:
        raise ConnConfError("设备号(device_id)为空")

    return {
        "format": FORMAT_TAG,
        "device_id": device_id,
        "protocol": proto,
        "source_kind": kind,
        "host": host,
        "port": _as_int(conn.get("port", 502), PORT_MIN, PORT_MAX, "端口(port)"),
        "unit_id": _as_int(conn.get("unit_id", 1), UNIT_ID_MIN, UNIT_ID_MAX,
                           "从站号(unit_id)"),
        "sim_host": sim_host,
        "sim_port": _as_int(conn.get("sim_port") or SIM_PORT_DEFAULT,
                            PORT_MIN, PORT_MAX, "模拟源端口(sim_port)"),
        "poll_period_ms": _as_int(conn.get("poll_period_ms", 100),
                                  POLL_MIN_MS, POLL_MAX_MS, "轮询周期(poll_period_ms)"),
        "timeout_ms": _as_int(conn.get("timeout_ms", 1000),
                              TIMEOUT_MIN_MS, TIMEOUT_MAX_MS, "超时(timeout_ms)"),
        "auto_reconnect": _as_flag(conn.get("auto_reconnect", 1), "自动重连(auto_reconnect)"),
        "enabled": _as_flag(conn.get("enabled", 0), "启用(enabled)"),
        "saved_at": str(conn.get("saved_at") or "").strip(),
        "username": str(conn.get("username") or "").strip(),
    }


def target(conn: dict) -> dict:
    """端侧**实际会去连**的地址：real → host:port，sim → sim_host:sim_port。

    单独抽成一个函数，是因为「界面上显示的地址」与「端侧连的地址」必须是
    同一个结论。两处各算一遍，迟早会分叉 —— 而分叉的表现是"界面写着 .10、
    设备连的是 .1，两边都不报错"，正是本模块存在的理由。
    """
    c = conn
    # 已经是 normalize() 的产物就直接用；DB 行 / 前端 JSON 先归一化。
    if c.get("format") != FORMAT_TAG or "source_kind" not in c:
        c = normalize(conn)
    kind = str(c.get("source_kind") or "real").strip().lower()
    if kind == "sim":
        return {"source_kind": "sim",
                "host": str(c.get("sim_host") or SIM_HOST_DEFAULT).strip(),
                "port": int(c.get("sim_port") or SIM_PORT_DEFAULT),
                "unit_id": int(c.get("unit_id") or 1)}
    return {"source_kind": "real",
            "host": str(c.get("host") or "").strip(),
            "port": int(c.get("port") or 502),
            "unit_id": int(c.get("unit_id") or 1)}


# =====================================================================
# 序列化 / 解析
# =====================================================================
def dumps(conn: dict) -> str:
    """生成落盘文本（注释头 + key=value）。

    注释头是给现场人看的（13/ 的 loader 会跳过 `#` 行）：写清这文件谁生成的、
    端侧从哪儿读它、以及「别手工改这个文件」。
    """
    c = normalize(conn)
    tgt = target(c)
    is_sim = c["source_kind"] == "sim"
    lines = [
        "# " + "=" * 68,
        "#  设备接入参数  ——  由 14/ 平台自动生成，请勿手工修改",
        "#",
        f"#  设备      {c['device_id']}",
        f"#  形态      {'模拟源（★ 读到的不是现场设备）' if is_sim else '现场设备'}",
        f"#  对端      {tgt['host']}:{tgt['port']}  从站 {tgt['unit_id']}",
        f"#  保存时刻  {c['saved_at'] or '-'}",
        f"#  保存人    {c['username'] or '-'}",
        "#",
        "#  13/ 与 07/ 启动时读本文件（同目录的 active.csv 是点表）：",
        "#     13\\build\\modbus_probe.exe            ← 不给 --host 时用它",
        "#     07\\build\\main_field.exe --device modbus",
        "#  命令行给 --host/--port/--unit 时**以命令行为准**（临时核对用）。",
        "#",
        "#  改接入参数的正规途径是 15/ 界面的「设备接入配置」；",
        "#  **手工改这个文件会在下次界面保存时被覆盖。**",
        "# " + "=" * 68,
        "",
    ]
    for k in KEYS:
        v = c.get(k)
        if k in META and v == "":
            continue                       # 元信息为空就不写这一行
        lines.append(f"{k}={v}")
    return "\r\n".join(lines) + "\r\n"


def parse(text: str) -> dict:
    """把落盘文本解析成接入参数 dict。任一环节不合法即抛 ConnConfError。

    与 13/ 的 loader 同一套宽容度与同一套严格性：
      · 剥 UTF-8 BOM（Excel 存出来会带）
      · 跳过空行与 `#` 注释行
      · **未知键硬失败**（拼错键名必须当场发现）
    """
    if text.startswith("\ufeff"):
        text = text[1:]

    raw: dict[str, str] = {}
    for lineNo, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConnConfError(
                f"第 {lineNo} 行不是 key=value 形式：{line[:60]}")
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if not k:
            raise ConnConfError(f"第 {lineNo} 行的键为空：{line[:60]}")
        if k not in KEYS:
            raise ConnConfError(
                f"第 {lineNo} 行出现不认识的键「{k}」"
                f"（认识的键：{'/'.join(KEYS)}）。"
                f"拼错的键若被忽略，程序会拿默认值去连另一台设备 —— 所以这里直接拒绝。")
        if k in raw:
            raise ConnConfError(f"第 {lineNo} 行键「{k}」重复出现")
        raw[k] = v

    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        raise ConnConfError(
            f"接入参数缺少必填键：{'/'.join(missing)}"
            f"（文件可能被手工截断，或来自不同版本的端侧）")

    if raw["format"] != FORMAT_TAG:
        raise ConnConfError(
            f"文件格式版本不匹配：期望「{FORMAT_TAG}」，实际是「{raw['format']}」")

    return normalize(raw)


# =====================================================================
# 落盘
# =====================================================================
def save(conn: dict) -> dict:
    """把接入参数落盘。返回 {"path", "bytes"}。

    写入是**原子**的（先写同目录临时文件再 os.replace）：13/ 是另一个进程，
    可能在任意时刻读它。直接覆盖会让它读到写了一半的文件 —— 半个配置
    能通过语法解析、只是 host 读成了空，这是最坏的一种失败。
    """
    c = normalize(conn)
    path = conn_path()
    payload = b"\xef\xbb\xbf" + dumps(c).encode("utf-8")   # BOM：Excel 打开不乱码
    _atomic_write(path, payload)
    return {"path": path, "bytes": len(payload)}


def save_for_device(device_id: str, conn: dict,
                    also_primary: bool = True) -> dict:
    """把某台设备的接入参数落成 `<device_id>.conn`（多台形态）。

    返回 {"path", "bytes", "primary_path", "primary_bytes", "primary"}。

    ★ 为什么要与 `save()` 并存而不是替换它：
      端侧有两个消费方 —— 新的 `device_conn_set.h`（认 `<id>.conn`）和老的
      单台路径（认 `active.conn`）。切换期两者都得能用，否则"平台改成多台"
      这一步一落地，老路径的探针/采集当场读不到配置。
      `active.conn` 在这里是**主表快照**：内容 = 本次保存的这台，仅用于
      兼容老工具；多台以 `<id>.conn` 为准（13/ 的集合加载器明确忽略它）。

    ★ 文件名用 `pointmap._safe_id()` 过滤，与 `<id>.csv` 同一套规则 ——
      两套过滤规则迟早会分叉，分叉表现是"点表在、接入参数不在"，两边不报错。

    ★ 顺序：先写 `<id>.conn` 再写 `active.conn`。两者内容同源，第二个失败
      只让快照旧一拍，不会造成"新 IP 连旧点表"—— 那种错只可能发生在
      点表与接入参数分别来自不同次保存时（调用方要保证同一次事务里存两样）。
    """
    c = normalize(conn)
    if str(c.get("device_id") or "") != str(device_id):
        # 文件里的 device_id 必须与文件名一致，否则 13/ 的集合加载器会整体
        # 判非法（那是**有意**的严格：两个"这台是谁"的真相源不许分叉）。
        raise ConnConfError(
            f"设备号不一致：参数里是「{c.get('device_id')}」，"
            f"要写的文件名是「{device_id}」。两者分叉会让点表、接入参数、"
            f"界面台账指向不同的设备。")

    path = conn_path_for(device_id)
    payload = b"\xef\xbb\xbf" + dumps(c).encode("utf-8")
    _atomic_write(path, payload)
    out = {"path": path, "bytes": len(payload),
           "primary": False, "primary_path": None, "primary_bytes": 0}

    if also_primary:
        prim = save(c)
        out.update({"primary": True,
                    "primary_path": prim["path"],
                    "primary_bytes": prim["bytes"]})
    return out


def remove_for_device(device_id: str) -> bool:
    """删掉某台设备的 `<id>.conn`（设备被删/取消接入时）。

    返回是否真的删了文件。

    ★ 同时处理主表快照 `active.conn`：**只有它指向的也是这一台**才删。
      为什么必须删：客户把地址清掉就是「这台先不接」，而 active.conn 里还留着
      旧 IP，端侧（老的单台路径、modbus_probe 不带参数时）会继续去连它 ——
      「界面上已经清空、程序还在连」，两边都不报错。这是 v1.2 起就防的那个坑。
      为什么不能无条件删：多台部署下 active.conn 可能是**另一台**的快照，
      删掉等于把别人的兜底路径也断了。
    """
    removed = False
    p = conn_path_for(device_id)
    if os.path.isfile(p):
        os.unlink(p)
        removed = True

    prim = conn_path()
    if os.path.isfile(prim):
        try:
            cur = load_file(prim)
            if str(cur.get("device_id") or "") == str(device_id):
                os.unlink(prim)
                removed = True
        except ConnConfError:
            # 快照本身坏了：它已经不可用，留着只会让读它的进程硬失败。
            # 删掉，让下一次保存重建。
            os.unlink(prim)
            removed = True
    return removed


def _atomic_write(path: str, payload: bytes) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".conn_", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_file(path: Optional[str] = None) -> dict:
    """读回接入参数（界面上「已保存的接入参数」用它）。"""
    p = path or conn_path()
    if not os.path.isfile(p):
        raise ConnConfError(f"接入参数文件不存在：{p}", 404)
    with open(p, "r", encoding="utf-8-sig") as f:
        return parse(f.read())


def summary(conn: dict) -> dict:
    """给界面用的一小组统计。不合法时把原因带回来，而不是抛。"""
    try:
        c = normalize(conn)
    except ConnConfError as e:
        return {"ok": False, "error": e.message}
    tgt = target(c)
    return {"ok": True, "source_kind": c["source_kind"],
            "host": c["host"], "port": c["port"],
            "sim_host": c["sim_host"], "sim_port": c["sim_port"],
            "target_host": tgt["host"], "target_port": tgt["port"],
            "unit_id": c["unit_id"], "enabled": bool(c["enabled"])}
