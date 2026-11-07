# 22/ 离线升级器（OTA 阶段 2~5）

> 状态：**阶段成果**（阶段 2~5 已实现并自测通过；挂进 build_all 待集成方统一执行。
> 阶段 4~5 端到端上线仍需甲方「区内只读目录」接口约定 + 签名算法 X.509/SM2 拍板，见 §6）。

## 1. 它在整个工程里的位置

```
（构建机）                          （现场装置）
pack.py ──打包──▶ ems-ota-vX.tar ──fetch──▶ staging ──verify──▶ incoming ──activate──▶ current → releases/vX
              （区内源，分块续传）   （验签 + 对账）                    （切软链 + 健康门 + 灰度窗口校验）
                                                                                  rc=0 → mark good
                                                                                  rc≠0 → 自动回滚 ◀── rollback
```

- **上游**：阶段 0 的 `EMS_DATA_DIR`/`EMS_POINT_MAP_DIR`（数据外置）、阶段 1 的 `VERSION`（版本号）。
- **阶段 3 已落地**：`activate` 切软链后跑健康门，rc≠0 自动回退 + 审计。
- **阶段 4 已落地**：`fetch` 从**区内源**（本地目录/内网 HTTP）拉包，分块 + Range 断点续传 + 整包 sha256 校验；**公网源一律拒绝**（装置永不主动出网）。
- **阶段 5 已落地**：升级任务（灰度白名单 + 审批窗口）+ activate 前校验 + 审计导出 + 签发权限（非 admin 拒绝）。

## 2. 设计决策与「为什么」

1. **离线、零第三方依赖**（同 14/）：用 `tarfile`（标准库）而非 zstd；用 `hmac`（标准库）做验签占位。
2. **current 指针跨平台抽象**（`switcher.CurrentLink`）：Linux 用真软链（`os.symlink`），
   Windows 测试用指针文件（内容 = 版本目录名）。两者都走「tmp + os.replace」原子替换，
   所以**任意时刻 kill -9，current 要么旧值要么新值，绝无半切换**。
3. **每一步的目录搬移都是原子 rename**：`staging → incoming`、`incoming/payload → releases/vX`
   都用 `os.replace`，配合状态机落盘（`ota/state.json`），重入时按 status 决定「续做 / 拒绝 / 幂等返回」。
4. **数据永不碰**：本 CLI 只动 `releases/` + `current` + `ota/`，绝不写 `shared/`。
   「升级不碰数据」在打包侧（pack 只收不可变文件）与切换侧（不碰 shared/）双重保证。
5. **降级防护**（调研 §2.4 硬规则 3）：默认拒绝降到更低版本，`--allow-downgrade` + 必填 `--reason` 才放行。

## 3. 签名：验签结构的占位实现

`sig.py` 当前是 **HMAC-SHA256（对称）**，不是最终签名算法。涉网后要按 27 号令第十二条换
**X.509 数字证书 / 国密 SM2**（见调研 §5.4，待甲方安全方案拍板）。**替换点 = `sig.sign` / `sig.verify`**
两个函数，上层（pack.py / ota.py）不用动。

## 4. 目录结构与命令

```
22/
├── src/
│   ├── ota.py        现场 CLI（prepare/verify/activate/rollback/status/fetch/issue/audit）
│   ├── pack.py       构建机打包（目录 → tar：MANIFEST.json + MANIFEST.sig + payload/）
│   ├── fetch.py      阶段4 区内拉取（分块 + Range 续传 + 整包 sha256 + 出网拒绝）
│   ├── task.py       阶段5 升级任务（灰度白名单 + 窗口 + 审计导出 + 签发权限）
│   ├── manifest.py   MANIFEST.json 读写 + 逐文件 sha256 双向对账
│   ├── sig.py        签名/验签（HMAC 占位，接口可替换）
│   ├── switcher.py   current 指针 + 版本发现 + 版本号比较
│   └── state.py      状态机持久化（ota/state.json）
├── tests/test_ota.py
├── scripts/build_test.bat
└── docs/README.md
```

命令：
```bash
python 22/src/pack.py <src> v2 --out v2.tar --key ota.key            # 构建机
python 22/src/ota.py --root <root> fetch http://区内/pkg.tar --sha256 <hex>   # 阶段4
python 22/src/ota.py --root <root> prepare v2.tar                    # 现场
python 22/src/ota.py --root <root> verify --key ota.key
python 22/src/ota.py --root <root> activate [--task task.json --station s1] [--allow-downgrade]
python 22/src/ota.py --root <root> rollback
python 22/src/ota.py --root <root> status
python 22/src/ota.py --root <root> issue --role admin --version v2 --stations s1,s2   # 阶段5
python 22/src/ota.py --root <root> audit export --out ota-audit.csv
```

## 5. 测试清单与验收（阶段 2~5 判据）

| 用例 | 覆盖 | 关键断言 |
|---|---|---|
| 全流程 | 阶段2 验收① | current 指新版本 + `shared/ems.db` 字节不变 |
| rollback | 阶段2 验收② | 回旧版 + 库字节不变 |
| 坏签名 | 阶段2 验收③（反证） | verify 失败 → activate 拒绝 → current 不变 |
| 中断重入 | 阶段2 验收④（反证） | 中间态 → 重入续完 |
| 降级防护 / from_version / 路径穿越 / MANIFEST 对账 | 硬约束 + 安全 | 见阶段 2 |
| 健康门通过 / 崩溃 / 反向守卫 | 阶段3 验收①②③ | rc=0→good；rc=2→回退+审计；真实 supervisor 抓启动即崩 |
| 出网判定 | 阶段4 验收④ | 公网 IP/域名拒绝，内网/回环/本地允许 |
| 本地拉取 + 坏包重下 | 阶段4 验收② | sha256 不符 → 丢弃重下，不落 staging |
| 断点续传（本地 + HTTP Range） | 阶段4 验收① | 中断 → 重跑续传 → sha256 一致 |
| 站号白名单 + 窗口校验 | 阶段5 验收①④ | 名单外/窗口外 → activate 拒绝 |
| 签发权限 | 阶段5 验收③ | 非 admin 签发拒绝（403） |
| 审计导出 | 阶段5 验收② | audit.log → CSV 举证 |

当前自测：`PASS=68 FAIL=0`。

## 6. 已知边界（诚实）

1. **签名是 HMAC 占位**，非最终算法（见 §3）。涉网后换 X.509/国密 SM2，待甲方安全方案拍板。
2. **「区内只读目录」的具体协议未定**：`fetch` 的源做成了可配置（本地目录 / 内网 HTTP URL），
   但甲方给的实际协议/格式（是共享目录、是内网 HTTP、还是别的）尚未拿到 —— 端到端上线前必须闭合。
3. **健康门 = supervisor 的 rc 语义**，但 Linux 软链 + 真三进程端到端尚未上板实测。
4. **备份库是 hook**：`prepare` 里调 `scripts/backup.py backup`，测试用 `OTA_SKIP_BACKUP=1` 跳过。
5. **审计是 append 文本 + 导出 CSV**，不是阶段 5 理想态「数据库审计表 + 在线导出」—— 够举证，但非完整审计系统。
6. **「普通账号 403」是 CLI 级角色校验**（`issue --role`），不是 14/ 平台 HTTP 接口的鉴权 ——
   若升级入口最终挂在 14/ 平台上，需接 `auth.py` 的角色体系（那属 14/ 的改动，不在 22/ 内）。
7. **逐块 sha256 简化为整包 sha256 校验**：语义等价（坏数据不落 staging），块级重取是弱网效率优化，未做。
