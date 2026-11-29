# -*- coding: utf-8 -*-
"""22/ 离线升级器 CLI —— prepare / verify / activate / rollback / status。

★ 不含任何网络代码：包只从本地文件系统来（阶段 4 才加「区内拉取 + 分块续传」）。

用法：
    python 22/src/ota.py --root <root> prepare <package.tar>
    python 22/src/ota.py --root <root> verify --key <keyfile>
    python 22/src/ota.py --root <root> activate [--allow-downgrade] [--reason R]
    python 22/src/ota.py --root <root> rollback
    python 22/src/ota.py --root <root> status

退出码：0 正常 / 1 失败 / 2 用法或前置不满足。

目录布局（<root> = 安装根，如 /opt/ems）：
    current -> releases/vX       软链/指针文件
    releases/vX/                 各版本完整业务树
    shared/                      数据（本 CLI 永不碰）
    ota/{staging,incoming,state.json,pub.pem,audit.log}

幂等与可重入（硬约束，见调研 §2.4 硬规则 + 阶段 2 验收④）：
  - 每一步的「关键状态变更」都是原子的目录 rename（os.replace）或 tmp+os.replace；
  - 状态机落 ota/state.json，重入时按 status 决定「续做 / 拒绝 / 幂等返回」；
  - 因此任意时刻 kill -9，current 要么旧值要么新值，重入能续完或回到干净态。
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import tarfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import manifest  # noqa: E402
import sig  # noqa: E402
import state as state_mod  # noqa: E402
import switcher  # noqa: E402
import fetch  # noqa: E402
import task  # noqa: E402

OTA_DIR = "ota"
STAGING = os.path.join(OTA_DIR, "staging")
INCOMING = os.path.join(OTA_DIR, "incoming")
PUB_PEM = os.path.join(OTA_DIR, "pub.pem")
AUDIT = os.path.join(OTA_DIR, "audit.log")


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ota_dir(root: str) -> str:
    return os.path.join(root, OTA_DIR)


def _staging(root: str) -> str:
    return os.path.join(root, STAGING)


def _incoming(root: str) -> str:
    return os.path.join(root, INCOMING)


def _state(root: str) -> state_mod.State:
    return state_mod.State(_ota_dir(root))


def _audit(root: str, action: str, detail: str) -> None:
    d = _ota_dir(root)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "audit.log"), "a", encoding="utf-8") as f:
        f.write("%s  %s  %s\n" % (_now(), action, detail))


# ---------------------------------------------------------------------
# 备份库 hook（硬约束 1：activate 前必须备份库）
# ---------------------------------------------------------------------
def _backup_db(root: str) -> None:
    """activate/prepare 前备份库。OTA_SKIP_BACKUP=1 跳过（测试用）。"""
    if os.environ.get("OTA_SKIP_BACKUP") == "1":
        print("[backup] 跳过（OTA_SKIP_BACKUP=1）")
        return
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bp = os.path.join(repo, "scripts", "backup.py")
    if not os.path.isfile(bp):
        print("[backup] 找不到 %s，跳过" % bp)
        return
    r = subprocess.run([sys.executable, bp, "backup"], cwd=repo,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("备份库失败：%s" % (r.stderr or r.stdout).strip())
    print("[backup] 库已备份")


# ---------------------------------------------------------------------
# 健康门 hook（阶段 3：activate 后必须验证「新版本真能跑」，否则自动回退）
# ---------------------------------------------------------------------
def _health_check(root: str, version: str, duration: float) -> tuple:
    """健康门：在新版本目录跑 19/ 守护器 `run --duration`，rc=0 才算健康。

    ★ 复用 `ems_supervisor.py` 的就绪判定（进程打印横幅才 ready、超时判启动失败、
      重启耗尽判运行期失败），**不是「pid 在就算成功」**（调研 §6 阶段 3 反证③）。
      判据 = supervisor 退出码：0=健康、1=preflight 失败、2=启动即崩（重启耗尽且从未就绪）。

    返回 (rc, 输出摘要)。supervisor 缺失 = 无法验证 = 判不健康（保守，宁回退不冒险）。
    """
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sup = os.path.join(repo, "19", "src", "ems_supervisor.py")
    if not os.path.isfile(sup):
        return 1, "supervisor 缺失，无法健康门"
    release_root = os.path.join(root, switcher.RELEASES_DIR, version)
    r = subprocess.run([sys.executable, sup, "--root", release_root,
                        "run", "--duration", str(duration)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    note = (r.stdout or r.stderr or "")[-500:]
    return r.returncode, note


# ---------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------

# ---------------------------------------------------------------------
# 升级前置条件门（M5，仿 iSolarCloud #118「设备升级」：SOC 不足不许升级）
#
# 与既有「健康门」的分工：健康门是 activate **之后**跑起来看新版本会不会崩，
# 崩了自动回滚（事后）；这里是在 prepare **之前**看现在能不能开始升级（事前）。
# 两者不互相替代 —— 事后回滚救不回一次把电池耗空的升级。
#
# ★ 规则文件缺失时是「明确打印 + 记审计」而不是静默跳过：
#   静默失败比报错危险，现场会以为装了前置门，其实一条都没检查。
#   但也不能在缺规则文件时默认拦死：老部署没这个文件，升级器会突然全线
#   不可用。所以显式公告，并要求现场投放规则文件才启用。
#
# ★ 缺运行态输入一律拒绝，绝不 0 填充：
#   SOC 缺失不等于 SOC=0（那会挡住正常升级，是假红），更不等于 100
#   （那会在低电量时升级导致变砖）。「不知道」就要老实说不知道。
# ---------------------------------------------------------------------
PRECHECK_FILE = os.path.join(OTA_DIR, "precheck.json")
RUN_STATE_FILE = os.path.join("shared", "run_state.json")


def _precheck_reject(root: str, msg: str) -> tuple:
    print("[PRECHECK FAIL] " + msg)
    _audit(root, "precheck_reject", msg)
    return False, msg


def _precheck(root: str) -> tuple:
    """返回 (是否允许 prepare, 原因)。规则文件缺失 = 保持原行为但公告。"""
    rule_path = os.path.join(root, PRECHECK_FILE)
    if not os.path.isfile(rule_path):
        msg = ("未配置前置条件（%s 缺失），按原行为继续；现场请投放规则文件"
               % PRECHECK_FILE)
        print("[PRECHECK] " + msg)
        _audit(root, "precheck_disabled", msg)
        return True, msg

    try:
        with open(rule_path, "r", encoding="utf-8") as f:
            rule = json.load(f)
    except (OSError, ValueError) as e:
        return _precheck_reject(root, "规则文件不可读或不是合法 JSON：%s" % e)
    if not isinstance(rule, dict):
        return _precheck_reject(root, "规则文件顶层必须是对象")

    min_soc = rule.get("min_soc_pct", 20)
    if isinstance(min_soc, bool) or not isinstance(min_soc, (int, float)):
        return _precheck_reject(root, "min_soc_pct 必须是数字（不许用布尔混充）")
    require_idle = bool(rule.get("require_idle", True))

    state_path = os.path.join(root, RUN_STATE_FILE)
    if not os.path.isfile(state_path):
        return _precheck_reject(
            root, "运行态输入缺失（%s 不存在）；不假设 SOC、不 0 填充" % RUN_STATE_FILE)
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            run = json.load(f)
    except (OSError, ValueError) as e:
        return _precheck_reject(root, "运行态输入不可读：%s" % e)
    if not isinstance(run, dict):
        return _precheck_reject(root, "运行态输入顶层必须是对象")

    soc = run.get("soc_pct")
    if soc is None or isinstance(soc, bool) or not isinstance(soc, (int, float)):
        return _precheck_reject(
            root, "运行态缺少有效 soc_pct；不知道就是不知道，不 0 填充冒充正常值")
    if soc < min_soc:
        return _precheck_reject(
            root, "SOC %.1f%% 低于阈值 %.1f%%，拒绝升级" % (soc, min_soc))
    if require_idle and bool(run.get("running", False)):
        return _precheck_reject(root, "设备仍在运行态，前置门要求停机后再升级")

    msg = "SOC %.1f%% >= %.1f%%，运行态检查通过" % (soc, min_soc)
    print("[PRECHECK OK] " + msg)
    _audit(root, "precheck_pass", msg)
    return True, msg


def cmd_prepare(root: str, package: str, skip_precheck: bool = False) -> int:
    if skip_precheck:
        print("[PRECHECK] 显式跳过（--skip-precheck）")
        _audit(root, "precheck_skipped", "operator 显式绕过前置条件门")
    else:
        ok, why = _precheck(root)
        if not ok:
            print("[FAIL] 升级前置条件不满足：%s" % why)
            return 2
    st = _state(root)
    s = st.load()
    if s.get("status") == state_mod.STATUS_VERIFIED:
        print("[FAIL] 已有 VERIFIED 的包待激活；先 activate 或重新 prepare")
        return 1

    staging = _staging(root)
    if os.path.isdir(staging):
        shutil.rmtree(staging)
    os.makedirs(staging, exist_ok=True)

    # 解包（拒绝路径穿越）
    with tarfile.open(package, "r") as tf:
        for m in tf.getmembers():
            if m.name.startswith("/") or ".." in m.name.replace("\\", "/").split("/"):
                raise RuntimeError("包内路径非法：%s" % m.name)
        tf.extractall(staging)

    _backup_db(root)

    prev = switcher.CurrentLink(root).read()
    st.save({
        "status": state_mod.STATUS_PREPARED,
        "package": os.path.abspath(package),
        "prev_version": prev,
        "at": _now(),
    })
    print("[PREPARE OK] 包已解到 %s（prev=%s）" % (staging, prev))
    return 0


def cmd_verify(root: str, key_path: str) -> int:
    st = _state(root)
    s = st.load()
    if s.get("status") == state_mod.STATUS_IDLE:
        print("[FAIL] 尚未 prepare，先 prepare <package.tar>")
        return 2

    staging = _staging(root)
    mfile = os.path.join(staging, "MANIFEST.json")
    sfile = os.path.join(staging, "MANIFEST.sig")
    pdir = os.path.join(staging, "payload")
    if not (os.path.isfile(mfile) and os.path.isfile(sfile) and os.path.isdir(pdir)):
        print("[FAIL] staging 不完整（缺 MANIFEST.json / MANIFEST.sig / payload/）")
        return 1

    m = manifest.load_manifest(mfile)
    key = sig.load_key(key_path)
    sig_hex = open(sfile, "r", encoding="utf-8").read().strip()
    if not sig.verify(manifest.manifest_text(m).encode("utf-8"), sig_hex, key):
        st.save({"status": state_mod.STATUS_FAILED, "error": "签名验证失败", "at": _now()})
        print("[FAIL] 签名验证失败（坏签名或密钥不符）")
        return 1

    problems = manifest.verify_manifest(m, pdir)
    if problems:
        st.save({"status": state_mod.STATUS_FAILED, "error": "内容对账失败", "at": _now()})
        print("[FAIL] 逐文件对账失败：")
        for p in problems:
            print("  -", p)
        return 1

    # 通过：原子移动 staging -> incoming
    incoming = _incoming(root)
    if os.path.isdir(incoming):
        shutil.rmtree(incoming)
    os.makedirs(os.path.dirname(incoming), exist_ok=True)
    os.replace(staging, incoming)

    ver = m.get("version", "?")
    st.save({
        "status": state_mod.STATUS_VERIFIED,
        "version": ver,
        "from_version": m.get("from_version", ""),
        "prev_version": s.get("prev_version"),
        "at": _now(),
    })
    print("[VERIFY OK] 验签 + 对账通过，版本 %s 已就绪（incoming）" % ver)
    return 0


def cmd_activate(root: str, allow_downgrade: bool, reason: str,
                 health_check=None, health_duration: float = 30.0,
                 task_path: str = None, station_id: str = None) -> int:
    st = _state(root)
    s = st.load()
    if s.get("status") != state_mod.STATUS_VERIFIED:
        print("[FAIL] 没有 VERIFIED 的包（先 prepare + verify）")
        return 2

    # 阶段 5：任务校验（灰度白名单 + 审批窗口）。给了 --task 才校验。
    if task_path:
        sid = station_id or os.environ.get("OTA_STATION_ID", "default-station")
        tk = task.load_task(task_path)
        problems = task.check_task(tk, sid)
        if problems:
            for p in problems:
                print("[FAIL] 任务校验：%s" % p)
            return 1
        print("[task] 任务校验通过：站号 %s 在白名单、窗口内" % sid)

    incoming = _incoming(root)
    mfile = os.path.join(incoming, "MANIFEST.json")
    m = manifest.load_manifest(mfile)
    version = m.get("version", "")
    from_version = m.get("from_version", "")

    link = switcher.CurrentLink(root)
    cur = link.read()
    releases = os.path.join(root, switcher.RELEASES_DIR)

    # 幂等：已经在这个版本
    if cur == version:
        print("[ACTIVATE] 已在 %s，无需切换" % version)
        return 0

    # 版本约束：升级前提（from_version）
    if from_version and cur != from_version:
        print("[FAIL] 升级前提不符：包要求 from=%s，当前=%s" % (from_version, cur))
        return 1

    # 降级防护（硬规则 3：默认禁止降级）
    cv = switcher.parse_version(cur)
    nv = switcher.parse_version(version)
    if cv is not None and nv is not None and nv < cv and not allow_downgrade:
        print("[FAIL] 拒绝降级：%s -> %s（确需降级加 --allow-downgrade --reason ...）"
              % (cur, version))
        return 1

    # 把 incoming/payload 原子移成 releases/<version>（若半途已存在则续做）
    target_dir = os.path.join(releases, version)
    pdir = os.path.join(incoming, "payload")
    if not os.path.isdir(target_dir):
        if not os.path.isdir(pdir):
            print("[FAIL] incoming 缺 payload/")
            return 1
        os.makedirs(releases, exist_ok=True)
        os.replace(pdir, target_dir)

    # 原子切换 current
    switcher.cleanup_tmp(root)
    link.set(version)

    # 健康门（阶段 3）：切过去之后必须验证「新版本真能跑」，否则自动回退
    hc = health_check or _health_check
    rc, note = hc(root, version, health_duration)
    if rc != 0:
        switcher.cleanup_tmp(root)
        if cur:
            link.set(cur)
        elif os.path.islink(link.path) or os.path.isfile(link.path):
            os.remove(link.path)
        _audit(root, "activate-rollback",
               "%s -> %s 健康门失败 rc=%d，已回退 %s"
               % (cur or "(空)", version, rc, cur or "(空)"))
        st.save({
            "status": state_mod.STATUS_FAILED,
            "version": version,
            "prev_version": cur,
            "error": "健康门未通过 rc=%d：%s" % (rc, note.strip()[-200:]),
            "at": _now(),
        })
        print("[FAIL] 健康门未通过（rc=%d），已自动回退到 %s" % (rc, cur or "(空)"))
        return 1

    _audit(root, "activate", "%s -> %s%s" % (cur or "(空)", version,
                                             (" reason=" + reason) if reason else ""))
    st.save({
        "status": state_mod.STATUS_DONE,
        "version": version,
        "prev_version": cur,
        "at": _now(),
    })
    print("[ACTIVATE OK] current 已切换 %s -> %s（健康门通过）" % (cur or "(空)", version))
    return 0


def cmd_rollback(root: str) -> int:
    st = _state(root)
    s = st.load()
    prev = s.get("prev_version")
    if not prev:
        print("[FAIL] 没有可回滚的上一个版本（state 里无 prev_version）")
        return 2

    link = switcher.CurrentLink(root)
    cur = link.read()
    if cur == prev:
        print("[ROLLBACK] 当前已是 %s" % prev)
        return 0

    target = os.path.join(root, switcher.RELEASES_DIR, prev)
    if not os.path.isdir(target):
        print("[FAIL] 上一版本目录不存在：%s" % target)
        return 1

    switcher.cleanup_tmp(root)
    link.set(prev)

    _audit(root, "rollback", "%s -> %s" % (cur or "(空)", prev))
    st.save({"status": state_mod.STATUS_DONE, "version": prev, "prev_version": None,
             "at": _now()})
    print("[ROLLBACK OK] current 已回滚 %s -> %s" % (cur or "(空)", prev))
    return 0


def cmd_status(root: str) -> int:
    st = _state(root)
    s = st.load()
    link = switcher.CurrentLink(root)
    print("current     : %s" % (link.read() or "(无)"))
    print("state       : %s" % s.get("status"))
    if s.get("version"):
        print("version     : %s（prev=%s）" % (s.get("version"), s.get("prev_version")))
    print("releases    : %s" % (", ".join(switcher.list_versions(root)) or "(空)"))
    print("incoming    : %s" % ("有" if os.path.isdir(_incoming(root)) else "无"))
    print("staging     : %s" % ("有" if os.path.isdir(_staging(root)) else "无"))
    if s.get("error"):
        print("error       : %s" % s.get("error"))
    return 0


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="22/ 离线升级器（OTA 阶段 2~5）")
    ap.add_argument("--root", required=True, help="安装根目录（如 /opt/ems）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="解包到 staging + 备份库 + 记录当前版本")
    p_prep.add_argument("package", help="升级包 .tar 路径")
    p_prep.add_argument("--skip-precheck", action="store_true",
                        help="显式绕过升级前置条件门（会记审计，仅供现场应急）")

    p_ver = sub.add_parser("verify", help="验签 + 逐文件对账，通过后移到 incoming")
    p_ver.add_argument("--key", required=True, help="验签密钥文件")

    p_act = sub.add_parser("activate", help="切换 current 到新版本")
    p_act.add_argument("--allow-downgrade", action="store_true")
    p_act.add_argument("--reason", default="")
    p_act.add_argument("--health-duration", type=float, default=30.0,
                       help="健康门跑多少秒（默认 30）")
    p_act.add_argument("--task", default=None, help="升级任务 JSON（灰度白名单+窗口校验）")
    p_act.add_argument("--station", default=None, help="本装置站号（默认 OTA_STATION_ID）")

    p_fetch = sub.add_parser("fetch", help="阶段4：从区内源拉包到 staging")
    p_fetch.add_argument("source", help="区内源（本地目录 / 内网 HTTP URL）")
    p_fetch.add_argument("--sha256", default="", help="整包 sha256 期望值（hex）")

    p_issue = sub.add_parser("issue", help="阶段5：签发升级任务（仅 admin）")
    p_issue.add_argument("--role", required=True, help="操作者角色（admin/其他）")
    p_issue.add_argument("--version", required=True, help="目标版本")
    p_issue.add_argument("--stations", default="", help="灰度白名单站号，逗号分隔")
    p_issue.add_argument("--window-start", default="")
    p_issue.add_argument("--window-end", default="")
    p_issue.add_argument("--out", default="ota-task.json", help="任务文件输出路径")

    p_audit = sub.add_parser("audit", help="阶段5：审计导出")
    p_audit.add_argument("export", help="子命令（export）")
    p_audit.add_argument("--out", default="ota-audit.csv", help="导出 CSV 路径")

    sub.add_parser("rollback", help="回滚到上一个版本")
    sub.add_parser("status", help="显示当前状态")

    args = ap.parse_args(argv)

    try:
        if args.cmd == "prepare":
            return cmd_prepare(args.root, args.package,
                               skip_precheck=args.skip_precheck)
        if args.cmd == "verify":
            return cmd_verify(args.root, args.key)
        if args.cmd == "activate":
            return cmd_activate(args.root, args.allow_downgrade, args.reason,
                                health_duration=args.health_duration,
                                task_path=args.task, station_id=args.station)
        if args.cmd == "fetch":
            out = fetch.fetch(args.source, _staging(args.root), args.sha256)
            print("[FETCH OK] %s -> %s" % (args.source, out))
            return 0
        if args.cmd == "issue":
            stations = [s.strip() for s in args.stations.split(",") if s.strip()]
            try:
                tk = task.issue_task(args.role, args.version, stations,
                                     args.window_start, args.window_end)
            except PermissionError as e:
                print("[FAIL] %s" % e)
                return 3
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(tk, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.write("\n")
            print("[ISSUE OK] 任务已签发到 %s（role=%s，站号 %d 台）"
                  % (args.out, args.role, len(stations)))
            return 0
        if args.cmd == "audit":
            n = task.export_audit(os.path.join(_ota_dir(args.root), "audit.log"),
                                  args.out)
            print("[AUDIT OK] 导出 %d 条 -> %s" % (n, args.out))
            return 0
        if args.cmd == "rollback":
            return cmd_rollback(args.root)
        if args.cmd == "status":
            return cmd_status(args.root)
    except (OSError, ValueError, RuntimeError, tarfile.TarError, fetch.FetchError) as e:
        print("[FAIL] %s" % e)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
