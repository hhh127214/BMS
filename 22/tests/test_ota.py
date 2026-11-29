# -*- coding: utf-8 -*-
"""22/ 离线升级器测试 —— 覆盖阶段 2 验收 5 条（含反证）。

验收映射：
  ① 全流程后 current 指向新版本 + shared/ 数据逐字节不变
  ② rollback 回到旧版本 + 库字节不变
  ③ 坏签名 → verify 失败 → activate 拒绝且 current 不变（反证）
  ④ 切换中断（中间态）→ 重入续完，不卡半切换（反证）
  外加：降级防护、from_version 约束、路径穿越拒绝、MANIFEST 双向对账。

输出末尾必须印 PASS=n FAIL=n（全量基线靠这一行加总）。
"""
import http.server
import json
import os
import shutil
import socketserver
import sys
import tarfile
import tempfile
import threading

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)

import fetch  # noqa: E402
import manifest  # noqa: E402
import pack  # noqa: E402
import ota  # noqa: E402
import sig  # noqa: E402
import switcher  # noqa: E402
import task  # noqa: E402

os.environ["OTA_SKIP_BACKUP"] = "1"

g_pass = 0
g_fail = 0


def check(cond, msg):
    global g_pass, g_fail
    if cond:
        g_pass += 1
    else:
        g_fail += 1
        print("  FAIL  %s" % msg)


def sha256_file(path):
    return manifest.sha256_file(path)


def write_key(path, key):
    with open(path, "wb") as f:
        f.write(key)


def _fake_health(rc):
    """造一个假健康门：返回固定 rc（0=健康，2=启动即崩）。"""
    def hc(root, version, duration):
        return rc, "fake-health-rc-%d" % rc
    return hc


def make_root(version):
    """造假 /opt/ems：releases/<version> + shared/data/ems.db + current 指针。"""
    root = tempfile.mkdtemp(prefix="ota_t_")
    rel = os.path.join(root, "releases", version)
    os.makedirs(rel)
    with open(os.path.join(rel, "app.txt"), "w", encoding="utf-8") as f:
        f.write("version %s\n" % version)
    shared = os.path.join(root, "shared", "data")
    os.makedirs(shared)
    with open(os.path.join(shared, "ems.db"), "wb") as f:
        f.write(("db-bytes-" + version).encode())
    switcher.CurrentLink(root).set(version)
    return root


def make_version_dir(version):
    d = tempfile.mkdtemp(prefix="ota_v_")
    with open(os.path.join(d, "app.txt"), "w", encoding="utf-8") as f:
        f.write("version %s\n" % version)
    return d


def test_full_flow(key):
    """验收 ①：全流程 + shared 数据不变。"""
    root = make_root("v1")
    db_before = sha256_file(os.path.join(root, "shared", "data", "ems.db"))
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)

    check(ota.cmd_prepare(root, pkg) == 0, "① prepare")
    check(ota.cmd_verify(root, _keyfile(v2, key)) == 0, "① verify")
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0)) == 0, "① activate")
    check(switcher.CurrentLink(root).read() == "v2", "① current 指向 v2")
    check(sha256_file(os.path.join(root, "shared", "data", "ems.db")) == db_before,
          "① shared/ems.db 字节不变")
    shutil.rmtree(root, ignore_errors=True)


def test_rollback(key):
    """验收 ②：rollback 回旧版 + 库字节不变。"""
    root = make_root("v1")
    db_before = sha256_file(os.path.join(root, "shared", "data", "ems.db"))
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)
    ota.cmd_prepare(root, pkg)
    ota.cmd_verify(root, _keyfile(v2, key))
    ota.cmd_activate(root, False, "", health_check=_fake_health(0))
    check(switcher.CurrentLink(root).read() == "v2", "② 先到 v2")

    check(ota.cmd_rollback(root) == 0, "② rollback")
    check(switcher.CurrentLink(root).read() == "v1", "② 回到 v1")
    check(sha256_file(os.path.join(root, "shared", "data", "ems.db")) == db_before,
          "② 库字节不变")
    shutil.rmtree(root, ignore_errors=True)


def test_bad_signature(key):
    """验收 ③ 反证：坏签名 → 拒绝且不改 current。"""
    root = make_root("v1")
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)

    check(ota.cmd_prepare(root, pkg) == 0, "③ prepare")
    bad_keyfile = os.path.join(v2, "bad.key")
    write_key(bad_keyfile, b"wrong-key-wrong-key-wrong-key!")
    check(ota.cmd_verify(root, bad_keyfile) != 0, "③ verify 坏签名必须失败")
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0)) != 0, "③ activate 被拒")
    check(switcher.CurrentLink(root).read() == "v1", "③ current 不变")
    shutil.rmtree(root, ignore_errors=True)


def test_interrupt_resume(key):
    """验收 ④ 反证：切换中断（payload 已移、current 未切）→ 重入续完。"""
    root = make_root("v1")
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)
    ota.cmd_prepare(root, pkg)
    ota.cmd_verify(root, _keyfile(v2, key))

    # 手动构造中间态：payload 已移成 releases/v2，但 current 还是 v1（模拟 kill -9）
    incoming_payload = os.path.join(root, "ota", "incoming", "payload")
    os.replace(incoming_payload, os.path.join(root, "releases", "v2"))
    check(switcher.CurrentLink(root).read() == "v1", "④ 中间态 current 仍 v1")

    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0)) == 0, "④ 重入 activate 续完")
    check(switcher.CurrentLink(root).read() == "v2", "④ current 续到 v2")
    shutil.rmtree(root, ignore_errors=True)


def test_downgrade_guard(key):
    """降级防护（硬规则 3）：默认拒绝，--allow-downgrade 放行。"""
    root = make_root("v2")
    v1 = make_version_dir("v1")
    pkg = os.path.join(v1, "v1.tar")
    pack.build_package(v1, "v1", pkg, key)
    ota.cmd_prepare(root, pkg)
    ota.cmd_verify(root, _keyfile(v1, key))

    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0)) != 0, "降级默认拒绝")
    check(switcher.CurrentLink(root).read() == "v2", "降级被拒后 current 不变")
    check(ota.cmd_activate(root, True, "回退测试", health_check=_fake_health(0)) == 0, "降级 --allow-downgrade 放行")
    check(switcher.CurrentLink(root).read() == "v1", "降级放行后到 v1")
    shutil.rmtree(root, ignore_errors=True)


def test_from_version(key):
    """from_version 约束：前提版本不符 → activate 拒绝。"""
    root = make_root("v1")
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key, from_version="v9")
    ota.cmd_prepare(root, pkg)
    ota.cmd_verify(root, _keyfile(v2, key))
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0)) != 0, "from_version 不符拒绝")
    check(switcher.CurrentLink(root).read() == "v1", "from_version 拒绝后 current 不变")
    shutil.rmtree(root, ignore_errors=True)


def test_traversal_rejected(key):
    """路径穿越：包内含 ../ 成员 → prepare 拒绝。"""
    root = make_root("v1")
    d = tempfile.mkdtemp(prefix="ota_trav_")
    evil = os.path.join(d, "evil.tar")
    with tarfile.open(evil, "w") as tf:
        data = b"x"
        info = tarfile.TarInfo("../escape.txt")
        info.size = len(data)
        import io
        tf.addfile(info, io.BytesIO(data))
    try:
        rc = ota.cmd_prepare(root, evil)
        check(rc != 0, "路径穿越拒绝（rc=%d）" % rc)
    except Exception as e:
        check(True, "路径穿越抛异常：%s" % e)
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(d, ignore_errors=True)


def test_manifest_bidirectional():
    """MANIFEST 对账是双向的：包内多文件 / 缺文件都报。"""
    d = tempfile.mkdtemp(prefix="ota_m_")
    with open(os.path.join(d, "a.txt"), "w") as f:
        f.write("a")
    m = manifest.build_manifest(d, "v1", "")
    # 一致
    check(manifest.verify_manifest(m, d) == [], "对账一致")
    # 包内多出未记录文件
    with open(os.path.join(d, "b.txt"), "w") as f:
        f.write("b")
    check(len(manifest.verify_manifest(m, d)) == 1, "对账发现多余文件")
    # 缺失文件
    os.remove(os.path.join(d, "a.txt"))
    os.remove(os.path.join(d, "b.txt"))
    check(len(manifest.verify_manifest(m, d)) == 1, "对账发现缺失文件")
    shutil.rmtree(d, ignore_errors=True)


def test_version_parse():
    check(switcher.parse_version("v1.16.0") == (1, 16, 0), "parse v1.16.0")
    check(switcher.parse_version("2.0") == (2, 0), "parse 2.0")
    check(switcher.parse_version("garbage") is None, "parse 非法返回 None")


def test_health_gate(key):
    """阶段 3 验收 ①②：健康门通过 → good；启动即崩 → 自动回退 + 审计。"""
    # 正常：健康门 rc=0
    root = make_root("v1")
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)
    ota.cmd_prepare(root, pkg)
    ota.cmd_verify(root, _keyfile(v2, key))
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0)) == 0,
          "健康门通过 → good")
    check(switcher.CurrentLink(root).read() == "v2", "健康门通过后 current=v2")
    check(ota._state(root).load()["status"] == "DONE", "健康门通过 state=DONE")
    shutil.rmtree(root, ignore_errors=True)

    # 启动即崩：健康门 rc=2 → 自动回退 + 审计
    root = make_root("v1")
    v2b = make_version_dir("v2")
    pkg2 = os.path.join(v2b, "v2.tar")
    pack.build_package(v2b, "v2", pkg2, key)
    ota.cmd_prepare(root, pkg2)
    ota.cmd_verify(root, _keyfile(v2b, key))
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(2)) != 0,
          "启动即崩 → activate 失败")
    check(switcher.CurrentLink(root).read() == "v1", "启动即崩后自动回退到 v1")
    audit = open(os.path.join(root, "ota", "audit.log"), encoding="utf-8").read()
    check("activate-rollback" in audit, "审计记录 activate-rollback")
    check(ota._state(root).load()["status"] == "FAILED", "启动即崩后 state=FAILED")
    shutil.rmtree(root, ignore_errors=True)


def test_health_gate_real():
    """阶段 3 验收 ③ 反向守卫：真实 supervisor 能抓住「启动即崩」（rc=2）。

    若健康门被弱化成「pid 在就算成功」，这个启动即崩的进程会被误判健康；
    而真健康门（复用 supervisor run 的退出码）会返回 2。这就是防止判据被绕过的守卫。
    """
    rel = tempfile.mkdtemp(prefix="ota_hc_")
    conf = os.path.join(rel, "conf")
    os.makedirs(conf)
    cfg = {
        "poll_s": 0.3,
        "backoff": {"base_s": 0.2, "factor": 1.5, "max_s": 1.0, "stable_s": 60.0},
        "processes": [
            {"name": "boom", "exe": sys.executable,
             "args": ["-c", "import sys; sys.exit(1)"],
             "cwd": ".", "ready_pattern": "NEVER_READY", "ready_timeout_s": 1.0,
             "depends_on": [], "essential": True}
        ],
    }
    with open(os.path.join(conf, "supervisor.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)

    root = tempfile.mkdtemp(prefix="ota_root_")
    releases = os.path.join(root, "releases")
    os.makedirs(releases)
    shutil.copytree(rel, os.path.join(releases, "v9"))

    rc, note = ota._health_check(root, "v9", duration=3.0)
    check(rc == 2, "真实 supervisor 抓住启动即崩（rc=%d，预期 2）" % rc)

    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(rel, ignore_errors=True)


# ---------------------------------------------------------------------
# 阶段 4：区内拉取
# ---------------------------------------------------------------------
def test_fetch_internal():
    """阶段4 验收④：出网判定。公网拒绝、内网/本地允许。"""
    check(fetch.is_internal_source("C:/data/pkg.tar") is True, "本地路径允许")
    check(fetch.is_internal_source("http://127.0.0.1/pkg.tar") is True, "回环允许")
    check(fetch.is_internal_source("http://192.168.1.10/pkg.tar") is True, "私有网段允许")
    check(fetch.is_internal_source("http://10.0.0.5/pkg.tar") is True, "10.x 允许")
    check(fetch.is_internal_source("http://8.8.8.8/pkg.tar") is False, "公网 IP 拒绝")
    check(fetch.is_internal_source("http://example.com/pkg.tar") is False, "公网域名拒绝")


def test_fetch_file():
    """阶段4：本地文件拉取 + 整包 sha256 校验。"""
    d = tempfile.mkdtemp(prefix="ota_f_")
    src = os.path.join(d, "pkg.tar")
    with open(src, "wb") as f:
        f.write(b"hello-ota-package")
    out = tempfile.mkdtemp(prefix="ota_fout_")
    sha = fetch._sha256_file(src)
    dest = fetch.fetch(src, out, expected_sha256=sha)
    check(os.path.isfile(dest), "本地拉取落盘")
    check(fetch._sha256_file(dest) == sha, "sha256 一致")
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)


def test_fetch_bad_sha():
    """阶段4 验收②：整包 sha256 不符 → 丢弃重下/报错，不落 staging。"""
    d = tempfile.mkdtemp(prefix="ota_fb_")
    src = os.path.join(d, "pkg.tar")
    with open(src, "wb") as f:
        f.write(b"hello-ota-package")
    out = tempfile.mkdtemp(prefix="ota_fbout_")
    try:
        fetch.fetch(src, out, expected_sha256="0" * 64, max_retry=1)
        check(False, "坏 sha256 应报错")
    except fetch.FetchError:
        check(True, "坏 sha256 报错")
    check(not os.path.isfile(os.path.join(out, "pkg.tar")), "坏包不落 staging")
    check(not os.path.isfile(os.path.join(out, "pkg.tar.part")), "坏包 part 被删")
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)


def test_fetch_resume():
    """阶段4 验收①：断点续传（本地文件）。中断 → 重跑续传 → 完整。"""
    d = tempfile.mkdtemp(prefix="ota_fr_")
    src = os.path.join(d, "pkg.tar")
    data = os.urandom(300000)
    with open(src, "wb") as f:
        f.write(data)
    out = tempfile.mkdtemp(prefix="ota_frout_")
    sha = fetch._sha256_file(src)

    stop = [len(data) // 2]

    def hook(downloaded):
        if downloaded >= stop[0]:
            stop[0] = 1 << 40
            return True
        return False

    try:
        fetch.fetch(src, out, expected_sha256=sha, interrupt_hook=hook,
                    block_size=10000)
        check(False, "第一次应中断")
    except fetch.Interrupted:
        check(True, "第一次中断")
    part = os.path.join(out, "pkg.tar.part")
    check(os.path.isfile(part), "中断后 .part 保留")
    check(0 < os.path.getsize(part) < len(data), "中断点在中途")

    dest = fetch.fetch(src, out, expected_sha256=sha, block_size=10000)
    check(os.path.isfile(dest), "续传完成")
    check(fetch._sha256_file(dest) == sha, "续传后 sha256 一致")
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)


def _serve_range(dir_path, port):
    class H(http.server.BaseHTTPRequestHandler):
        def translate_path(self, path):
            return os.path.join(dir_path, os.path.basename(path))

        def do_GET(self):
            p = self.translate_path(self.path)
            if not os.path.isfile(p):
                self.send_error(404)
                return
            size = os.path.getsize(p)
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=")[1].split("-")[0])
                self.send_response(206)
                self.send_header("Content-Range",
                                 "bytes %d-%d/%d" % (start, size - 1, size))
                self.send_header("Content-Length", str(size - start))
                self.end_headers()
                with open(p, "rb") as f:
                    f.seek(start)
                    shutil.copyfileobj(f, self.wfile)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(p, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)

        def log_message(self, *a):
            pass

    return socketserver.TCPServer(("127.0.0.1", port), H)


def test_fetch_http_range():
    """阶段4 验收①：HTTP Range 断点续传（本地支持 Range 的服务器）。"""
    d = tempfile.mkdtemp(prefix="ota_fh_")
    data = os.urandom(200000)
    with open(os.path.join(d, "pkg.tar"), "wb") as f:
        f.write(data)
    sha = fetch._sha256_file(os.path.join(d, "pkg.tar"))

    httpd = _serve_range(d, 0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    url = "http://127.0.0.1:%d/pkg.tar" % port
    out = tempfile.mkdtemp(prefix="ota_fhout_")

    try:
        hit = [False]

        def hook(downloaded):
            if downloaded >= len(data) // 2 and not hit[0]:
                hit[0] = True
                return True
            return False

        try:
            fetch.fetch(url, out, expected_sha256=sha, interrupt_hook=hook,
                        block_size=10000)
        except fetch.Interrupted:
            pass
        part = os.path.join(out, "pkg.tar.part")
        check(os.path.isfile(part) and 0 < os.path.getsize(part) < len(data),
              "HTTP 中断后 .part 保留在中途")
        dest = fetch.fetch(url, out, expected_sha256=sha, block_size=10000)
        check(fetch._sha256_file(dest) == sha, "HTTP 续传后 sha256 一致")
    finally:
        httpd.shutdown()
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)


# ---------------------------------------------------------------------
# 阶段 5：灰度 + 窗口 + 审计 + 权限
# ---------------------------------------------------------------------
def test_task_check():
    """阶段5 验收①④：站号白名单 + 窗口校验。"""
    import datetime
    tk = {"schema": 1, "version": "v2", "allow_stations": ["s1", "s3"],
          "window_start": "2026-01-01T00:00:00", "window_end": "2026-12-31T23:59:59"}
    now = datetime.datetime(2026, 6, 1, 12, 0, 0)
    check(task.check_task(tk, "s1", now) == [], "白名单内 + 窗口内 → 通过")
    check(len(task.check_task(tk, "s9", now)) == 1, "名单外 → 拒绝")
    check(len(task.check_task(dict(tk, window_end="2026-01-02T00:00:00"),
                              "s1", now)) == 1, "窗口外（已过）→ 拒绝")
    check(len(task.check_task(dict(tk, window_start="2026-12-01T00:00:00"),
                              "s1", now)) == 1, "窗口外（未到）→ 拒绝")


def test_task_issue_403():
    """阶段5 验收③：非 admin 签发拒绝（403 语义）。"""
    try:
        task.issue_task("viewer", "v2", ["s1"])
        check(False, "viewer 应被拒")
    except PermissionError:
        check(True, "viewer 签发被拒")
    tk = task.issue_task("admin", "v2", ["s1"])
    check(tk["version"] == "v2", "admin 签发成功")


def test_task_audit_export():
    """阶段5 验收②：审计可导出举证。"""
    d = tempfile.mkdtemp(prefix="ota_au_")
    log = os.path.join(d, "audit.log")
    with open(log, "w", encoding="utf-8") as f:
        f.write("2026-11-01 13:00:00  activate  v1 -> v2\n")
        f.write("2026-11-01 13:01:00  activate-rollback  v2 -> v1 健康门失败\n")
    out = os.path.join(d, "audit.csv")
    n = task.export_audit(log, out)
    check(n == 2, "导出 2 条")
    check(os.path.isfile(out), "CSV 落盘")
    check("activate-rollback" in open(out, encoding="utf-8").read(), "CSV 含 rollback 记录")
    shutil.rmtree(d, ignore_errors=True)


def test_activate_task_gate(key):
    """阶段5 验收①④：activate 带任务校验（名单外/窗口外拒绝）。"""
    # 名单外
    root = make_root("v1")
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)
    ota.cmd_prepare(root, pkg)
    ota.cmd_verify(root, _keyfile(v2, key))
    tk_path = os.path.join(v2, "task.json")
    with open(tk_path, "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "version": "v2", "allow_stations": ["other"],
                   "window_start": "", "window_end": ""}, f)
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0),
                           task_path=tk_path, station_id="s1") != 0,
          "名单外 activate 拒绝")
    check(switcher.CurrentLink(root).read() == "v1", "名单外 current 不变")
    shutil.rmtree(root, ignore_errors=True)

    # 窗口外
    root = make_root("v1")
    v2b = make_version_dir("v2")
    pkg2 = os.path.join(v2b, "v2.tar")
    pack.build_package(v2b, "v2", pkg2, key)
    ota.cmd_prepare(root, pkg2)
    ota.cmd_verify(root, _keyfile(v2b, key))
    tk2_path = os.path.join(v2b, "task.json")
    with open(tk2_path, "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "version": "v2", "allow_stations": ["s1"],
                   "window_start": "2000-01-01T00:00:00",
                   "window_end": "2000-01-02T00:00:00"}, f)
    check(ota.cmd_activate(root, False, "", health_check=_fake_health(0),
                           task_path=tk2_path, station_id="s1") != 0,
          "窗口外 activate 拒绝")
    check(switcher.CurrentLink(root).read() == "v1", "窗口外 current 不变")
    shutil.rmtree(root, ignore_errors=True)


def _keyfile(basedir, key):
    p = os.path.join(basedir, "key.bin")
    write_key(p, key)
    return p



def test_precheck(key):
    """M5 升级前置条件门：缺数据明确拒绝，不 0 填充；既有部署不受影响。"""
    v2 = make_version_dir("v2")
    pkg = os.path.join(v2, "v2.tar")
    pack.build_package(v2, "v2", pkg, key)

    def fresh(with_rule=True, state=None):
        r = make_root("v1")
        if with_rule:
            os.makedirs(os.path.join(r, "ota"), exist_ok=True)
            with open(os.path.join(r, "ota", "precheck.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"min_soc_pct": 20, "require_idle": True}, f)
        if state is not None:
            os.makedirs(os.path.join(r, "shared"), exist_ok=True)
            with open(os.path.join(r, "shared", "run_state.json"), "w",
                      encoding="utf-8") as f:
                json.dump(state, f)
        return r

    def audit_of(r):
        p = os.path.join(r, "ota", "audit.log")
        return open(p, "r", encoding="utf-8").read() if os.path.isfile(p) else ""

    # ① 老部署没有规则文件：保持原行为，但必须明确公告 + 记审计（不静默）
    r = fresh(with_rule=False)
    check(ota.cmd_prepare(r, pkg) == 0,
          "M5① 未投放规则文件时 prepare 保持原行为")
    check("precheck_disabled" in audit_of(r),
          "M5① 未配置规则时明确记审计（不是静默跳过）")
    shutil.rmtree(r, ignore_errors=True)

    # ② 规则已投放但运行态输入缺失 → 明确拒绝，不假设 SOC
    r = fresh(with_rule=True, state=None)
    check(ota.cmd_prepare(r, pkg) == 2,
          "M5② 缺 shared/run_state.json 时拒绝升级（rc=2）")
    check("precheck_reject" in audit_of(r), "M5② 拒绝动作进审计")
    shutil.rmtree(r, ignore_errors=True)

    # ③~⑥ 五种运行态：缺 soc / 低 SOC / 未停机 / 条件满足 / 缺 running 字段
    cases = [
        ("缺 soc_pct 不 0 填充", {"running": False}, 2),
        ("SOC 10% 低于阈值", {"soc_pct": 10, "running": False}, 2),
        ("设备仍在运行", {"soc_pct": 50, "running": True}, 2),
        ("条件满足放行", {"soc_pct": 50, "running": False}, 0),
        ("缺 running 字段按停机处理", {"soc_pct": 50}, 0),
    ]
    for name, state, want in cases:
        r = fresh(with_rule=True, state=state)
        check(ota.cmd_prepare(r, pkg) == want,
              "M5 " + name + " -> rc=%d" % want)
        shutil.rmtree(r, ignore_errors=True)

    # ⑦ 非法规则文件 → 拒绝（不静默当成「没配置」）
    r = fresh(with_rule=False)
    os.makedirs(os.path.join(r, "ota"), exist_ok=True)
    with open(os.path.join(r, "ota", "precheck.json"), "w",
              encoding="utf-8") as f:
        f.write("{not-json")
    check(ota.cmd_prepare(r, pkg) == 2, "M5⑦ 非法规则 JSON 被拒（不静默放过）")
    shutil.rmtree(r, ignore_errors=True)

    # ⑧ 显式绕过必须留痕
    r = fresh(with_rule=True, state={"soc_pct": 5, "running": True})
    check(ota.cmd_prepare(r, pkg, skip_precheck=True) == 0,
          "M5⑧ 显式 --skip-precheck 可绕过")
    check("precheck_skipped" in audit_of(r), "M5⑧ 绕过动作进审计")
    shutil.rmtree(r, ignore_errors=True)

    shutil.rmtree(v2, ignore_errors=True)


def main():
    key = b"test-secret-key-0123456789abcdef"
    test_full_flow(key)
    test_rollback(key)
    test_bad_signature(key)
    test_interrupt_resume(key)
    test_downgrade_guard(key)
    test_from_version(key)
    test_traversal_rejected(key)
    test_manifest_bidirectional()
    test_version_parse()
    test_health_gate(key)
    test_health_gate_real()
    test_fetch_internal()
    test_fetch_file()
    test_fetch_bad_sha()
    test_fetch_resume()
    test_fetch_http_range()
    test_task_check()
    test_task_issue_403()
    test_task_audit_export()
    test_activate_task_gate(key)
    test_precheck(key)

    print("")
    print("ALL TESTS PASSED" if g_fail == 0 else "SOME TESTS FAILED")
    print("PASS=%d FAIL=%d" % (g_pass, g_fail))
    return 0 if g_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
