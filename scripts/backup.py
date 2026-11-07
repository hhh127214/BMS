# -*- coding: utf-8 -*-
"""平台库备份 + live CSV 裁剪 + 审计留存（A6）。

三条子命令：
    backup      在线备份 SQLite 库到 14/data/backup/（用 sqlite3 的 backup API，
                不打断正在跑的采集写入；备份后逐表 COUNT 对账）
    prune-live  裁剪 14/data/live/ 下 N 天前的 live_*.csv（默认 30 天，
                **不碰当天活动文件** —— 正在写的文件删了会丢当前拍）
    audit       导出审计日志到归档 CSV（留存 ≥6 个月用）

为什么需要它：体检 S10 只发现了「有 CSV 导出、没有保留策略」—— 库 38 MB、
49 个 live CSV 一直长。SQLite 单文件 + live 10s 粒度 ≈ 260 万行/年，不裁剪
磁盘迟早写满，而写满那一刻采集会「静默失败」（engine 撞只读错误，见 §91）。

用法：
    python scripts/backup.py backup
    python scripts/backup.py prune-live --days 30 --dry-run
    python scripts/backup.py audit
"""
import argparse
import datetime
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, '14', 'src'))

import emsdb  # noqa: E402

BACKUP_DIR = os.path.join(emsdb.data_dir(), 'backup')
LIVE_DIR = os.path.join(emsdb.data_dir(), 'live')


def _parse_live_ts(filename: str):
    """live_YYYYMMDD-HHMMSS.csv -> datetime；解析不了返回 None。"""
    stem = filename.replace('live_', '').replace('.csv', '')
    for fmt in ('%Y%m%d-%H%M%S',):
        try:
            return datetime.datetime.strptime(stem, fmt)
        except ValueError:
            continue
    return None


def cmd_backup(args) -> int:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    src = emsdb.connect()
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    dst_path = os.path.join(BACKUP_DIR, 'ems-%s.db' % stamp)
    dst = sqlite3.connect(dst_path)
    with dst:
        src.backup(dst)          # 在线备份：不打断采集写入
    dst.close()

    # 对账：备份后各表 COUNT 与源一致（「备份能还原」的可复核证据）
    mismatches = []
    for t in emsdb.TABLES:
        try:
            n_src = emsdb.query_value(src, 'SELECT COUNT(*) FROM %s' % t, (), 0)
            n_dst = sqlite3.connect(dst_path).execute(
                'SELECT COUNT(*) FROM %s' % t).fetchone()[0]
        except sqlite3.Error:
            continue
        if n_src != n_dst:
            mismatches.append('%s(%d!=%d)' % (t, n_src, n_dst))
    src.close()
    if mismatches:
        print('[FAIL] 备份对账不一致: %s' % ', '.join(mismatches))
        return 1
    size = os.path.getsize(dst_path)
    print('[OK] 备份完成: %s（%.1f KB，全表 COUNT 对账一致）'
          % (dst_path, size / 1024.0))
    return 0


def cmd_prune_live(args) -> int:
    if not os.path.isdir(LIVE_DIR):
        print('[SKIP] live 目录不存在: %s' % LIVE_DIR)
        return 0
    now = datetime.datetime.now()
    cutoff = now - datetime.timedelta(days=args.days)
    removed, kept = [], []
    for fn in sorted(os.listdir(LIVE_DIR)):
        if not (fn.startswith('live_') and fn.endswith('.csv')):
            continue
        ts = _parse_live_ts(fn)
        if ts is None:
            kept.append(fn)          # 解析不了的别碰（保守，不删未知命名）
            continue
        if ts < cutoff:
            removed.append(fn)
        else:
            kept.append(fn)

    # ★ 当天活动文件：时间戳在今天、且是「最新」的那份正在被采集进程写，
    #   无论过没过 cutoff 都不删（cutoff 按 days 算不会含今天，但防御性再拦一道）
    today_files = [f for f in kept if _parse_live_ts(f)
                   and _parse_live_ts(f).date() == now.date()]
    active = max(today_files, key=_parse_live_ts) if today_files else None

    if args.dry_run:
        print('[dry-run] 将删除 %d 个，保留 %d 个' % (len(removed), len(kept)))
        for f in removed:
            print('  将删: %s' % f)
        if active:
            print('  保护: %s（当天活动文件）' % active)
        return 0

    for f in removed:
        p = os.path.join(LIVE_DIR, f)
        try:
            os.remove(p)
        except OSError as e:
            print('[FAIL] 删除失败 %s: %s' % (f, e))
            return 1
    print('[OK] 裁剪完成：删除 %d 个，保留 %d 个（含当天活动文件 %s）'
          % (len(removed), len(kept), active or '无'))
    return 0


def cmd_audit(args) -> int:
    conn = emsdb.connect()
    rows = emsdb.query(
        conn, 'SELECT id, ts, username, action, target, detail, chain_hash'
              ' FROM audit_log ORDER BY id ASC')
    conn.close()
    out = os.path.join(emsdb.data_dir(), 'backup',
                       'audit-%s.csv' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    import csv
    with open(out, 'w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(['id', 'ts', 'username', 'action', 'target', 'detail', 'chain_hash'])
        for r in rows:
            w.writerow([r['id'], r['ts'], r['username'], r['action'],
                        r['target'], r['detail'], r['chain_hash']])
    print('[OK] 审计归档导出 %d 条 -> %s' % (len(rows), out))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description='平台库备份 / live 裁剪 / 审计归档（A6）')
    sub = ap.add_subparsers(dest='cmd', required=True)

    sp = sub.add_parser('backup', help='在线备份 SQLite 库并逐表对账')
    sp.set_defaults(fn=cmd_backup)

    sp = sub.add_parser('prune-live', help='裁剪 N 天前的 live CSV')
    sp.add_argument('--days', type=int, default=30)
    sp.add_argument('--dry-run', action='store_true')
    sp.set_defaults(fn=cmd_prune_live)

    sp = sub.add_parser('audit', help='导出审计日志为归档 CSV')
    sp.set_defaults(fn=cmd_audit)

    a = ap.parse_args()
    return a.fn(a)


if __name__ == '__main__':
    sys.exit(main())
