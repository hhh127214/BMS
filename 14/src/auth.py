"""14/ — 用户、会话与权限

对应架构 §24 里 E（后端·用户权限）与 F（前端·登录）两岗的要求。

三个角色（与现场实际职责对齐，不是照抄通用 RBAC）：
    viewer    只读：运行人员看状态、曲线、告警、收益
    operator  可写运行参数与下发指令：值班长
    admin     全部：含用户管理与策略启停

口令用 pbkdf2_hmac(sha256) + 每用户随机盐，不用明文、不用裸 sha256。
会话是随机 token，落在 session 表里，可撤销、有期限。
所有写操作都进 audit_log —— 「换人不靠口头交接」。
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import emsdb  # noqa: E402

ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
ROLE_ADMIN = "admin"

# 角色等级：数值越大权限越高
ROLE_LEVEL = {ROLE_VIEWER: 1, ROLE_OPERATOR: 2, ROLE_ADMIN: 3}

PBKDF2_ITERATIONS = 120_000
TOKEN_TTL_HOURS = 12

# 口令策略（等保 2.0 三级「身份鉴别」要求）：
#   ≥8 位，且大小写字母 / 数字 / 特殊字符四类里至少含三类。
MIN_PASSWORD_LEN = 8
PASSWORD_STRENGTH_LEVELS = 3   # 至少三类字符

# 登录失败锁定：连续错 N 次锁 M 分钟（等保「登录失败处理」）。
#   阈值与锁定时长都可配，改这里即可（写进常量不散落字面量）。
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_MINUTES = 5

# 首次初始化时建的默认账号。**现场部署必须改口令**（见 docs/README.md §5）
DEFAULT_USERS = [
    ("admin",    "admin123",    ROLE_ADMIN,    "系统管理员"),
    ("operator", "operator123", ROLE_OPERATOR, "值班长"),
    ("viewer",   "viewer123",   ROLE_VIEWER,   "运行人员"),
]


# ---------------------------------------------------------------------
# 口令策略校验
# ---------------------------------------------------------------------
def password_strength_ok(password: str) -> tuple[bool, str]:
    """口令强度校验。返回 (是否合格, 不合格原因)。

    判据：长度 ≥ MIN_PASSWORD_LEN，且大小写字母/数字/特殊字符四类里
    至少含 PASSWORD_STRENGTH_LEVELS 类。默认口令 admin123 只有「小写+数字」
    两类，天然过不了 —— 逼着现场改掉弱口令。
    """
    if len(password) < MIN_PASSWORD_LEN:
        return False, f"口令至少 {MIN_PASSWORD_LEN} 位"
    cats = 0
    if any(c.islower() for c in password):
        cats += 1
    if any(c.isupper() for c in password):
        cats += 1
    if any(c.isdigit() for c in password):
        cats += 1
    if any(not c.isalnum() for c in password):
        cats += 1
    if cats < PASSWORD_STRENGTH_LEVELS:
        return False, f"口令需含大写/小写/数字/特殊字符至少 {PASSWORD_STRENGTH_LEVELS} 类"
    return True, ""


# ---------------------------------------------------------------------
# 口令
# ---------------------------------------------------------------------
def hash_password(password: str, salt: str | None = None,
                  iterations: int = PBKDF2_ITERATIONS) -> tuple[str, str, int]:
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), iterations)
    return dk.hex(), salt, iterations


def verify_password(password: str, password_hash: str, salt: str,
                    iterations: int) -> bool:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), int(iterations))
    return hmac.compare_digest(dk.hex(), password_hash)


# ---------------------------------------------------------------------
# 用户
# ---------------------------------------------------------------------
def ensure_default_users(conn) -> int:
    """首次运行建默认账号。已存在则不动（不会覆盖改过的口令）。

    ★ 默认账号以**弱初始口令 + must_change=1** 建立：初始口令是「能进得去
      第一道门」的钥匙（所以必须是固定弱口令 admin123），但一登录就强制改密
      （等保「首次登录强制改」）。主动改密 / 管理员新建则一律走强校验。
    """
    n = 0
    for username, pw, role, disp in DEFAULT_USERS:
        if emsdb.query_one(conn, "SELECT 1 FROM app_user WHERE username = ?",
                           (username,)):
            continue
        create_user(conn, username, pw, role, disp,
                    allow_weak=True, must_change=True)
        n += 1
    return n


def create_user(conn, username: str, password: str, role: str,
                display_name: str = "", allow_weak: bool = False,
                must_change: bool = False) -> int:
    if role not in ROLE_LEVEL:
        raise ValueError(f"未知角色: {role}")
    if not allow_weak:
        ok, why = password_strength_ok(password)
        if not ok:
            raise ValueError(why)
    ph, salt, iters = hash_password(password)
    uid = emsdb.execute(
        conn,
        "INSERT INTO app_user(username, password_hash, salt, iterations, role,"
        " display_name, enabled, created_at, password_changed_at, must_change)"
        " VALUES(?,?,?,?,?,?,1,?,?,?)",
        (username, ph, salt, iters, role, display_name or username,
         _now(), _now(), 1 if must_change else 0),
    )
    conn.commit()
    return uid


def set_password(conn, username: str, new_password: str,
                 must_change: bool = False) -> bool:
    """改某用户口令。弱口令抛 ValueError；改完清 must_change、记时间戳、
    并把该用户所有已签发 token 作废（口令一改，旧会话立即失效）。"""
    ok, why = password_strength_ok(new_password)
    if not ok:
        raise ValueError(why)
    ph, salt, iters = hash_password(new_password)
    cur = conn.execute(
        "UPDATE app_user SET password_hash=?, salt=?, iterations=?,"
        " must_change=?, password_changed_at=?"
        " WHERE username = ?",
        (ph, salt, iters, 1 if must_change else 0, _now(), username))
    if cur.rowcount == 0:
        conn.commit()
        return False
    # 口令变更 ⇒ 旧 token 全部失效（防止改口令后旧会话仍可继续用）。
    conn.execute(
        "DELETE FROM session WHERE user_id ="
        " (SELECT user_id FROM app_user WHERE username = ?)", (username,))
    conn.commit()
    return True


def _parse_ts(s: str) -> datetime.datetime:
    """把库里的 'YYYY-MM-DD HH:MM:SS' 解析回 datetime（坏值返回 epoch）。"""
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return datetime.datetime(1970, 1, 1)


def is_locked(conn, username: str) -> bool:
    """该账号此刻是否被锁定（在锁定期内）。"""
    row = emsdb.query_one(
        conn, "SELECT locked_until FROM app_user WHERE username = ?",
        (username,))
    if not row or not row.get("locked_until"):
        return False
    return _parse_ts(row["locked_until"]) > datetime.datetime.now()


def register_failed_login(conn, username: str) -> bool:
    """记录一次登录失败。达到阈值则设锁定截止时刻。

    返回 True 表示「这次失败导致刚被锁定」。
    账号不存在时不记（避免用「账号是否存在」做时间侧信道）。
    """
    row = emsdb.query_one(
        conn, "SELECT failed_attempts FROM app_user WHERE username = ?",
        (username,))
    if not row:
        return False
    n = int(row.get("failed_attempts") or 0) + 1
    if n >= LOGIN_MAX_FAILURES:
        until = _now(datetime.datetime.now()
                     + datetime.timedelta(minutes=LOGIN_LOCK_MINUTES))
        conn.execute("UPDATE app_user SET failed_attempts=0, locked_until=?"
                     " WHERE username = ?", (until, username))
        conn.commit()
        return True
    conn.execute("UPDATE app_user SET failed_attempts=? WHERE username = ?",
                 (n, username))
    conn.commit()
    return False


def clear_failed_login(conn, username: str) -> None:
    """登录成功后清零失败计数、解除锁定。"""
    conn.execute("UPDATE app_user SET failed_attempts=0, locked_until=NULL"
                 " WHERE username = ?", (username,))
    conn.commit()


def authenticate(conn, username: str, password: str) -> dict | None:
    u = emsdb.query_one(conn, "SELECT * FROM app_user WHERE username = ?",
                        (username,))
    if not u or not u["enabled"]:
        return None
    if not verify_password(password, u["password_hash"], u["salt"],
                           u["iterations"]):
        return None
    return {"user_id": u["user_id"], "username": u["username"],
            "role": u["role"], "display_name": u["display_name"],
            "must_change": bool(u.get("must_change"))}


def list_users(conn) -> list[dict]:
    return emsdb.query(
        conn,
        "SELECT user_id, username, role, display_name, enabled, created_at"
        " FROM app_user ORDER BY user_id")


# ---------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------
def issue_token(conn, user_id: int, ttl_hours: int = TOKEN_TTL_HOURS) -> str:
    token = secrets.token_urlsafe(24)
    now = datetime.datetime.now()
    conn.execute(
        "INSERT INTO session(token, user_id, created_at, expires_at)"
        " VALUES(?,?,?,?)",
        (token, user_id, _now(now),
         _now(now + datetime.timedelta(hours=ttl_hours))),
    )
    conn.commit()
    return token


def resolve_token(conn, token: str) -> dict | None:
    if not token:
        return None
    row = emsdb.query_one(
        conn,
        "SELECT s.token, s.expires_at, u.user_id, u.username, u.role,"
        "       u.display_name, u.enabled"
        " FROM session s JOIN app_user u ON u.user_id = s.user_id"
        " WHERE s.token = ?", (token,))
    if not row or not row["enabled"]:
        return None
    try:
        exp = datetime.datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    if exp < datetime.datetime.now():
        conn.execute("DELETE FROM session WHERE token = ?", (token,))
        conn.commit()
        return None
    return {"user_id": row["user_id"], "username": row["username"],
            "role": row["role"], "display_name": row["display_name"]}


def revoke_token(conn, token: str) -> None:
    conn.execute("DELETE FROM session WHERE token = ?", (token,))
    conn.commit()


def purge_expired(conn) -> int:
    cur = conn.execute("DELETE FROM session WHERE expires_at < ?", (_now(),))
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------
# 权限判定
# ---------------------------------------------------------------------
def has_role(user: dict | None, min_role: str) -> bool:
    if not user:
        return False
    return ROLE_LEVEL.get(user.get("role", ""), 0) >= ROLE_LEVEL.get(min_role, 99)


def require(user: dict | None, min_role: str) -> tuple[bool, str]:
    """返回 (是否放行, 拒绝原因)。拒绝原因直接给前端展示。"""
    if not user:
        return False, "未登录或会话已过期"
    if not has_role(user, min_role):
        return False, f"权限不足：需要 {min_role} 及以上，当前 {user.get('role')}"
    return True, ""


# ---------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------
def _chain_digest(prev_hash: str, ts: str, username: str, action: str,
                  target: str, detail: str) -> str:
    """哈希链的一环：sha256(prev_hash || ts || username || action || target || detail)。

    用「上一环哈希 + 本环全部内容」做摘要，任何一环被改，其后所有环都算不回
    原值 —— 篡改会被 verify_audit_chain 检出。
    """
    material = "\x1f".join([prev_hash, ts, username, action, target, detail])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def audit(conn, username: str, action: str, target: str = "",
          detail: str = "") -> None:
    """写一条审计，并接上哈希链（防篡改，A5）。

    ★ 为什么不并发安全：平台是「少量写」，audit 与业务写共用同一连接、同一线程
      提交，SQLite 串行化写天然排队；链哈希依赖「上一条」，用 LAST_INSERT_ID 之前
      先取当前最大 id 的 chain_hash，再插入。跨线程并发写 audit 的场景本项目没有
      （audit 只在请求线程内被调用），故不做额外加锁 —— 但要在这里写清这个前提。
    """
    ts = _now()
    row = emsdb.query_one(
        conn,
        "SELECT chain_hash FROM audit_log WHERE chain_hash IS NOT NULL"
        " ORDER BY id DESC LIMIT 1")
    prev = row["chain_hash"] if row else ""
    ch = _chain_digest(prev, ts, username or "-", action, target, detail)
    conn.execute(
        "INSERT INTO audit_log(ts, username, action, target, detail, chain_hash)"
        " VALUES(?,?,?,?,?,?)",
        (ts, username or "-", action, target, detail, ch))
    conn.commit()


def verify_audit_chain(conn) -> tuple[bool, int]:
    """校验审计哈希链是否被篡改。返回 (是否完好, 首处断链的记录 id)。

    从最早一条有 chain_hash 的记录起逐条重算，任一条重算值与库里的不符即断链。
    （老库迁移前的记录 chain_hash 为 NULL，不参与校验 —— 那是「无链」不是「断链」。）
    """
    rows = emsdb.query(
        conn,
        "SELECT id, ts, username, action, target, detail, chain_hash"
        " FROM audit_log WHERE chain_hash IS NOT NULL ORDER BY id ASC")
    prev = ""
    for r in rows:
        expect = _chain_digest(prev, r["ts"], r["username"], r["action"],
                               r["target"], r["detail"])
        if not hmac.compare_digest(expect, r["chain_hash"]):
            return False, r["id"]
        prev = r["chain_hash"]
    return True, 0


def list_audit(conn, limit: int = 100) -> list[dict]:
    return emsdb.query(
        conn, "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (int(limit),))


def _now(dt: datetime.datetime | None = None) -> str:
    return (dt or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
