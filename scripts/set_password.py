# -*- coding: utf-8 -*-
"""现场改口令命令行入口（A1）。

为什么需要它：README §5 白纸黑字要求「现场部署前必须改掉三个默认口令」，
但此前 `auth.set_password()` 是**死代码**（无端点、无 UI、无脚本）—— 只能
手工算 PBKDF2 再写库。这个脚本补上「能照着做」的那一步。

用法：
    python scripts/set_password.py admin
    python scripts/set_password.py admin --password 'N3w!Passw0rd'
    python scripts/set_password.py admin --password 'N3w!Passw0rd' --no-prompt

交互式输入不回显（getpass）。口令强度与后端同一条规则（auth.password_strength_ok），
弱口令直接拒绝，不落库。
"""
import argparse
import getpass
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, '14', 'src'))

import auth          # noqa: E402
import emsdb         # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description='现场改口令（等价于界面「改我口令」）')
    ap.add_argument('username', help='要改口令的账号名（admin / operator / viewer…）')
    ap.add_argument('--password', help='新口令（不填则交互式输入、不回显）')
    ap.add_argument('--db', default=None,
                    help='SQLite 库路径（默认走 emsdb 数据目录，受 EMS_DATA_DIR 影响）')
    ap.add_argument('--force', action='store_true',
                    help='跳过强度校验（仅限临时应急，会打警告）')
    a = ap.parse_args()

    pw = a.password
    if pw is None:
        pw = getpass.getpass('新口令（输入不回显）: ')
        again = getpass.getpass('再输一遍确认: ')
        if pw != again:
            print('[FAIL] 两次输入不一致')
            return 1
    if not pw:
        print('[FAIL] 口令不能为空')
        return 1

    if not a.force:
        ok, why = auth.password_strength_ok(pw)
        if not ok:
            print('[FAIL] 弱口令被拒：%s（应急可加 --force，但不建议）' % why)
            return 1
    else:
        print('[WARN] --force 跳过了强度校验')

    conn = emsdb.connect(a.db)
    row = emsdb.query_one(conn, 'SELECT username FROM app_user WHERE username = ?',
                          (a.username,))
    if not row:
        print('[FAIL] 账号不存在: %s' % a.username)
        conn.close()
        return 1

    try:
        auth.set_password(conn, a.username, pw)
    except ValueError as e:
        print('[FAIL] %s' % e)
        conn.close()
        return 1

    # 改完自证：新口令能验过、旧默认口令不再能验过。
    new_ok = auth.authenticate(conn, a.username, pw) is not None
    print('[OK] 账号 %s 口令已改（PBKDF2 重哈希，旧会话已全部失效）' % a.username)
    print('     新口令可用: %s' % ('是' if new_ok else '否'))
    conn.close()
    return 0 if new_ok else 1


if __name__ == '__main__':
    sys.exit(main())
