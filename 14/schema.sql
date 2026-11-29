-- =====================================================================
-- 14/ — 平台层数据库 schema
--
-- 依据：docs/architecture.md §22「系统数据库设计」定义的六张表
--       device / realtime_data / strategy_config / control_command /
--       alarm / energy_statistics
--
-- 本文件在 §22 之上补齐平台运行所必需的部分：
--   step_record   时序明细（10/ timeseries.csv 全字段，供历史曲线）
--   scenario      仿真场景（normal / fault）
--   economics     经济性核算（10/ summary.json 的 economics 段）
--   invariant     不变量计数（10/ summary.json 的 invariants 段）
--   app_user      用户（架构 §24 的 E 后端 / F 前端 要求「用户权限」）
--   session       登录会话（token）
--   audit_log     操作审计
--
-- 本文件在 v1.2 追加（设备接入闭环）：
--   device_conn       设备接入参数（IP/端口/从站号/轮询节奏）
--   device_point_map  Modbus 点表（32 行，13/ 的现场点表在平台侧的存档）
--
-- 本文件在 v1.4 追加（「运行模式 / 仿真模式」双模式）：
--   sim_run   仿真运行台账（谁在什么时候跑了多长的仿真、产出了哪个场景）
--
-- 本文件在 v1.5 追加（上端第二份输入闭环）：
--   upstream_point_map  IOA 转发表的平台侧存档（全站一张，见本文件 §表定义处）
--
-- 约定
--   * 时刻一律用仿真时刻 t_s（秒，REAL）；time_str 是 "HH:MM" 便于展示
--     **例外（v1.2）**：scenario.time_base = 'wall' 的场景（真机实时），
--     其 t_s 是 Unix 墙钟秒、time_str 是完整日期时间。两者不可混算。
--   * 布尔一律 INTEGER 0/1
--   * 涉及点表口径的字段取自 07/src/rtdb/ems_point_table.h，不另抄一份
--     （手抄常量出过一次「24 个点全灰」的事故，见 P3/docs/README.md §7.1）
--     v1.2 的点表同样**不另抄**：14/ 以 13/docs/point_map_template.csv 为基线，
--     而该文件本身被判据 T20 断言「与 13/ 内置默认表逐字段一致」。
-- =====================================================================

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------
-- §22 device —— 设备台账
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS device (
    device_id      TEXT PRIMARY KEY,
    device_type    TEXT NOT NULL,          -- PCS / BMS / METER / PV / TRANSFORMER / LOAD
    manufacturer   TEXT,
    model          TEXT,
    rated_power_kw REAL,                   -- PCS/电表/光伏/变压器：额定功率 kW
    capacity_kwh   REAL,                   -- BMS/电池：额定容量 kWh（其余留 NULL）
    status         TEXT DEFAULT 'offline', -- online / offline / fault / standby
    location       TEXT,
    note           TEXT
);

-- ---------------------------------------------------------------------
-- device_conn —— 设备接入参数（对下 Modbus TCP，v1.2）
--
-- 为什么与 device 台账分开：
--   台账是「这台设备是什么」（型号/容量/位置），接入参数是「怎么连上它」
--   （IP/端口/从站号）。现场常常先登记台账、后调试接入，混在一张表里会让
--   「设备已录入」和「设备已接通」两件事分不开。
--
-- 粒度：**一条连接一份点表**。
--   13/ 的 ModbusDeviceIO::Config 只有一组 host/port/unit_id
--   （注释原话「从站地址（现场一台设备一个）」），所以一次装配 = 一组接
--   入参数 + 一份点表。现实中 PCS / BMS / 关口电表 是三台设备、三条连接，
--   那时就是三行 device_conn、三份 device_point_map。本表按 device_id 建主键，
--   天然支持多条；v1.2 先落一条。
--
-- point_map_path 为空 = 该设备尚未配置点表，13/ 会用编译期内置默认表。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS device_conn (
    device_id       TEXT PRIMARY KEY,
    protocol        TEXT NOT NULL DEFAULT 'modbus_tcp',
    -- 对端形态（v1.5）：'real' = 现场设备；'sim' = 模拟源。
    -- ★ 为什么形态要落在**每台设备**上而不是整站一个开关：
    --   下端是主站，EMS 一轮询一个从站地址。"这台接的是真机、那台接的是模拟器"
    --   在调试期是**常态**（PCS 已到货、电表还在等），整站一个开关表达不了。
    -- ★ 两种形态走的是**同一套 Modbus 主站代码**，差别只在连谁 —— 所以
    --   'sim' 不是另一条代码路径，只是把目标地址换成模拟器。
    source_kind     TEXT NOT NULL DEFAULT 'real',   -- real / sim
    sim_host        TEXT,                  -- source_kind='sim' 时端侧实际连的模拟器
    sim_port        INTEGER DEFAULT 1502,  -- 17/ 高保真模拟器默认端口
    host            TEXT,                  -- 设备 IP（厂家协议文档里给）
    port            INTEGER DEFAULT 502,
    unit_id         INTEGER DEFAULT 1,     -- 从站号
    poll_period_ms  INTEGER DEFAULT 100,   -- 轮询周期（与控制周期对齐）
    timeout_ms      INTEGER DEFAULT 1000,  -- 单次请求超时
    auto_reconnect  INTEGER DEFAULT 1,
    enabled         INTEGER DEFAULT 1,
    point_map_path  TEXT,                  -- 点表落盘路径（13/ 启动时读它）
    point_map_rows  INTEGER DEFAULT 0,     -- 点表行数（0 = 未配置）
    point_map_saved_at TEXT,               -- 点表最后保存时刻
    updated_at      TEXT,
    note            TEXT,
    FOREIGN KEY (device_id) REFERENCES device(device_id)
);

-- ---------------------------------------------------------------------
-- upstream_link —— 上端（调度侧）链路装配（v1.5）
--
-- 为什么不与 device_conn 合用一张表：
--   两端**结构不同**，合用只能靠一堆 NULL 列，读的人分不清哪列对哪端有意义：
--     · 下端 EMS 是**主站**：主动连设备，一台设备一份参数（一对多）；
--     · 上端 EMS 是**从站**：在 2404 上等调度连进来，全站只有**一条**链路，
--       参数是「监听口 / 公共地址 / 允许谁连」（一对一）。
--
-- kind：'real' = 上级调度主站连进来；'sim' = P3/iec104_master.exe 当模拟调度。
--   两者跑的是**同一套从站代码**，差别只在"谁来连" —— 与下端的处理一致。
--
-- ★ 必须落盘（active.upstream）而不是只存库：
--   P3/ 的 iec104_gateway 是独立进程，只认命令行 --port/--ca 或这份文件。
--   只存库就会出现「界面上 2404、现场敲 2405，两边都不报错」—— 与 v1.2
--   引入 active.conn 时一模一样的处境（见 14/src/connconf.py 文件头）。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS upstream_link (
    link_id      TEXT PRIMARY KEY DEFAULT 'dispatch',  -- 全站唯一：一个从站一条链路
    kind         TEXT NOT NULL DEFAULT 'real',         -- real / sim
    protocol     TEXT NOT NULL DEFAULT 'iec104',
    bind_host    TEXT DEFAULT '0.0.0.0',               -- 监听网卡（现场双网时填指定网卡）
    listen_port  INTEGER DEFAULT 2404,                 -- 2404 = IEC 60870-5-104 标准端口
    common_addr  INTEGER DEFAULT 1,                    -- ASDU 公共地址 CA，须与调度转发表一致
    master_host  TEXT,                                 -- kind='sim' 时模拟主站地址
    enabled      INTEGER DEFAULT 1,
    updated_at   TEXT,
    username     TEXT,
    note         TEXT
);

-- ---------------------------------------------------------------------
-- device_point_map —— Modbus 点表存档（v1.2）
--
-- 这是 13/ 现场点表在平台侧的**权威副本**。客户在 15/ 界面上改的就是它，
-- 保存时由 14/ 连同落盘的 CSV 一起更新，13/ 启动时读那份 CSV。
--
-- 行序即索引：idx 0..31 与 13/ 的 EMS_* 枚举、与 EMS_POINT_NAMES 的
--   前 32 项（设备侧区段，EMS_EXT_BEGIN 之前）一一对应。**不允许删行/换行**。
-- name 列是两侧对齐的锚点，改它等于换了点表，必须连同 C++ 侧一起改。
--
-- 取值域与 13/src/modbus_point_map.h 的 table_code()/encoding_code()/
--   word_order_code() 完全一致，不另发明写法：
--     table      IR / HR / DI / CO
--     encoding   f32 / u16 / i16 / bit
--     word_order low / high        （仅 f32 有意义，现场第一大坑）
--     scale      f32 与 bit 必须为 0；u16/i16 必须 > 0（物理值 = raw / scale）
--     writable   rw / ro
--   scale 存 REAL 而不是 TEXT，是为了能直接参与比较与展示；
--   写入时的合法性由 14/src/pointmap.py 与 13/ 的 validate_map() 双重把关。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS device_point_map (
    device_id   TEXT NOT NULL,
    idx         INTEGER NOT NULL,          -- 0..31，行序即索引
    name        TEXT NOT NULL,             -- 点名（两侧对齐的锚点）
    table_kind  TEXT NOT NULL,             -- IR / HR / DI / CO
    address     INTEGER NOT NULL,          -- 0 起算（厂家手册 30001/40001 要减基数）
    encoding    TEXT NOT NULL,             -- f32 / u16 / i16 / bit
    word_order  TEXT NOT NULL DEFAULT 'high',
    scale       REAL NOT NULL DEFAULT 0,
    writable    INTEGER NOT NULL DEFAULT 0,
    unit        TEXT,
    note        TEXT,
    PRIMARY KEY (device_id, idx),
    FOREIGN KEY (device_id) REFERENCES device(device_id)
);

CREATE INDEX IF NOT EXISTS idx_pmap_dev ON device_point_map(device_id, idx);

-- ---------------------------------------------------------------------
-- §22 realtime_data —— 实时数据
--   一次写入包含「值 + 品质 + 时刻」三要素，与 RT_DB 的写入模型一致
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS realtime_data (
    ts            REAL NOT NULL,           -- 仿真时刻 t_s
    device_id     TEXT NOT NULL,
    power_kw      REAL,
    voltage_v     REAL,
    current_a     REAL,
    soc           REAL,
    temperature_c REAL,
    status        TEXT,
    quality_ok    INTEGER DEFAULT 1,       -- 0 = 本拍数据不可信（丢帧/越界）
    PRIMARY KEY (ts, device_id),
    FOREIGN KEY (device_id) REFERENCES device(device_id)
);

CREATE INDEX IF NOT EXISTS idx_rt_ts  ON realtime_data(ts);
CREATE INDEX IF NOT EXISTS idx_rt_dev ON realtime_data(device_id, ts);

-- ---------------------------------------------------------------------
-- run_mode —— 运行模式（独立顶层业务概念，非「数据场景」）
--   区分「电池在干哪种生意」，与 scenario（哪份数据）正交：
--     scenario  = normal / fault   —— 描述今天工况好不好（数据维度）
--     run_mode  = 套利 / 削峰填谷 / 辅助服务 / 保电备电 —— 描述商业模式（业务维度）
--   每种模式有：目标函数（最大化什么）、核心约束、结算口径（钱怎么算）、
--   绑定的策略组（切换模式即联动启停 strategy_config）、适用的客户类型。
--   一套 EMS 支持四种模式，是同一套软件、不是四个割裂的产品。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS run_mode (
    mode_id          TEXT PRIMARY KEY,        -- arbitrage / peak_shaving / ancillary / backup
    name             TEXT NOT NULL,           -- 峰谷套利 / 削峰填谷 / 辅助服务 / 保电备电
    customer_type    TEXT NOT NULL,           -- 卖电型 / 自用型 / 卖电型 / 保供型
    objective        TEXT NOT NULL,           -- 目标函数（一句话）
    constraints      TEXT,                    -- 核心约束（JSON 数组）
    settlement       TEXT NOT NULL,           -- 结算口径：钱怎么算
    kpi_key          TEXT NOT NULL,           -- 主 KPI 字段名（前端按此切口径）
    bound_strategies TEXT NOT NULL,           -- 绑定的策略 ID（JSON 数组，切换时联动启停）
    applicable_scene TEXT NOT NULL DEFAULT 'normal',  -- 适用场景（可多个，逗号分隔）
    is_default       INTEGER DEFAULT 0,       -- 默认模式
    active           INTEGER DEFAULT 0,       -- 当前激活（全局唯一激活）
    description      TEXT
);

-- ---------------------------------------------------------------------
-- §22 strategy_config —— 策略配置（对应 04/ 的 9 个策略）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS strategy_config (
    strategy_id   TEXT PRIMARY KEY,
    strategy_type TEXT NOT NULL,           -- 策略类名
    priority      TEXT NOT NULL,           -- L0 / L1 / L2 / L3
    enabled       INTEGER DEFAULT 1,
    parameters    TEXT,                    -- JSON 文本
    description   TEXT,
    updated_at    TEXT,
    mode_id       TEXT DEFAULT NULL        -- 归属的运行模式（安全底座策略为 NULL，全模式共用）
);

-- ---------------------------------------------------------------------
-- §22 control_command —— 控制指令（下发 vs 实际）
--   result 口径与 07/ StepRecord 的四个布尔对齐：
--     ok / clamped / safety_clip / state_gated / hold_last
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS control_command (
    scenario_id     TEXT NOT NULL DEFAULT 'normal',
    ts              REAL NOT NULL,
    device_id       TEXT NOT NULL,
    target_power_kw REAL,                  -- 指令值 p_cmd
    actual_power_kw REAL,                  -- 实际值 p_actual
    p_lower_kw      REAL,                  -- 本拍权限下界
    p_upper_kw      REAL,                  -- 本拍权限上界
    result          TEXT,                  -- ok / clamped / gated / hold_last
    reason          TEXT,
    PRIMARY KEY (scenario_id, ts, device_id),
    FOREIGN KEY (device_id) REFERENCES device(device_id)
);

CREATE INDEX IF NOT EXISTS idx_cmd_ts ON control_command(ts);

-- ---------------------------------------------------------------------
-- §22 alarm —— 告警（来源：10/ alarms.csv + P2 的 SOE）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS alarm (
    alarm_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    time_str    TEXT,
    level       TEXT NOT NULL,             -- INFO / WARNING / DERATED / FAULT / EMERGENCY
    source      TEXT,
    device_id   TEXT,
    alarm_type  TEXT,
    description TEXT,
    status      TEXT DEFAULT 'active',     -- active / cleared
    scenario_id TEXT DEFAULT 'normal',
    -- v1.9 故障确认闭环（手册 #98）：关闭故障必须留处理意见与批次
    ack_state   TEXT NOT NULL DEFAULT 'unacked',  -- unacked / acked
    ack_by      TEXT DEFAULT '',
    ack_at      TEXT DEFAULT '',
    ack_note    TEXT DEFAULT '',
    ack_batch   TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_alarm_ts    ON alarm(ts);
CREATE INDEX IF NOT EXISTS idx_alarm_level ON alarm(level);

-- ---------------------------------------------------------------------
-- §22 energy_statistics —— 能量统计（按日）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS energy_statistics (
    date            TEXT NOT NULL,         -- YYYY-MM-DD
    scenario_id     TEXT NOT NULL DEFAULT 'normal',
    charge_kwh      REAL DEFAULT 0,
    discharge_kwh   REAL DEFAULT 0,
    pv_kwh          REAL DEFAULT 0,
    load_kwh        REAL DEFAULT 0,
    grid_kwh        REAL DEFAULT 0,
    export_kwh      REAL DEFAULT 0,
    peak_grid_kw    REAL DEFAULT 0,
    net_benefit_cny REAL DEFAULT 0,
    PRIMARY KEY (date, scenario_id)
);

-- ---------------------------------------------------------------------
-- step_record —— 时序明细（曲线页的数据源）
--   字段与 10/ timeseries.csv 逐列对应，顺序也一致
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS step_record (
    scenario_id  TEXT NOT NULL DEFAULT 'normal',
    t_s          REAL NOT NULL,
    time_str     TEXT,
    state        TEXT,
    p_load_kw    REAL,
    p_pv_kw      REAL,
    p_grid_kw    REAL,
    p_cmd_kw     REAL,
    p_actual_kw  REAL,
    soc          REAL,
    temp_c       REAL,
    p_lower_kw   REAL,
    p_upper_kw   REAL,
    plan_target  REAL,
    correction   REAL,
    clamped      INTEGER,
    safety_clip  INTEGER,
    state_gated  INTEGER,
    hold_last    INTEGER,
    fault_bits   INTEGER,
    reason       TEXT,
    PRIMARY KEY (scenario_id, t_s)
);

CREATE INDEX IF NOT EXISTS idx_step_state ON step_record(scenario_id, state);

-- ---------------------------------------------------------------------
-- scenario —— 数据场景
--   time_base 区分时刻口径（v1.2）：
--     'sim'  = 10/ 离线仿真，t_s 是一天内的秒（0..86400），10 秒一拍
--     'wall' = 07/ 现场进程实录（--record），t_s 是 Unix 墙钟秒
--   为什么必须有这个字段：两套时间轴不可混算。仿真场景按"一天的第几秒"画
--   曲线是对的，真机数据按同一套逻辑画就是错的（它跨月、跨年，还没有
--   "第 0 秒"）。加字段而不是换算法，是为了让**仿真场景原样保留**。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS scenario (
    scenario_id      TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    source_dir       TEXT,
    time_base        TEXT NOT NULL DEFAULT 'sim',   -- sim / wall
    steps            INTEGER,
    log_rows         INTEGER,
    wall_s           REAL,
    ok               INTEGER,
    alarms_total     INTEGER,
    alarms_fault     INTEGER,
    fault_ticks      INTEGER,
    invariants_all_ok INTEGER,
    imported_at      TEXT
);

-- ---------------------------------------------------------------------
-- sim_run —— 仿真运行台账（v1.4）
--
--   为什么单独一张表，而不是复用 scenario：
--     scenario 描述的是**数据**（有一份时序、一份经济性），
--     sim_run 描述的是**一次运行**（谁、什么时候、按什么时长与粒度跑的）。
--     一次运行产出一个数据集。混在一张表里，以后想加"运行参数快照"
--     就只能往 scenario 上继续堆列，而 scenario 也被 07/ 现场实录共用着。
--
--   status：running（跑着） / ok（正常结束） / failed（失败，error 有原因）
--   log_every：日志降采样（单位=控制拍）。日/周=10（10 s 粒度），
--              月=60（60 s）—— 粒度存在台账里，界面才能显示**真实**粒度，
--              而不是让人以为月报也是 10 s 的。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sim_run (
    run_id        TEXT PRIMARY KEY,          -- d001 / w002 / m003
    kind          TEXT NOT NULL,             -- day / week / month
    scenario_id   TEXT NOT NULL,             -- sim-d001
    fault         INTEGER NOT NULL DEFAULT 0,
    duration_s    REAL NOT NULL,
    dt_s          REAL NOT NULL,
    log_every     INTEGER NOT NULL,
    status        TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    wall_s        REAL,
    steps         INTEGER,
    log_rows      INTEGER,
    alarms_total  INTEGER,
    net_benefit_cny   REAL,
    saving_total_cny  REAL,
    invariants_all_ok INTEGER,
    artifact_dir  TEXT,
    username      TEXT,
    error         TEXT
);

CREATE INDEX IF NOT EXISTS idx_simrun_started ON sim_run(started_at);

-- ---------------------------------------------------------------------
-- economics —— 经济性核算（10/ summary.json 的 economics 段）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS economics (
    scenario_id          TEXT PRIMARY KEY,
    e_import_kwh         REAL, e_export_kwh      REAL,
    e_charge_kwh         REAL, e_discharge_kwh   REAL,
    throughput_kwh       REAL, equiv_cycles      REAL,
    pv_self_use_kwh      REAL,
    peak_grid_kw         REAL, peak_grid_base_kw REAL,
    cost_energy_cny      REAL, cost_demand_cny   REAL,
    revenue_feed_in_cny  REAL,
    cost_total_cny       REAL,
    cost_energy_base_cny REAL, cost_demand_base_cny REAL,
    revenue_feed_in_base_cny REAL,
    cost_total_base_cny  REAL,
    saving_energy_cny    REAL, saving_demand_cny REAL,
    saving_total_cny     REAL,
    cost_degradation_cny REAL, net_benefit_cny   REAL,
    saving_pct           REAL
);

-- ---------------------------------------------------------------------
-- invariant —— 不变量计数（安全红线，全 0 才算过）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS invariant (
    scenario_id         TEXT PRIMARY KEY,
    out_of_interval     INTEGER,   -- 指令越出权限区间
    over_limit          INTEGER,   -- 越设备限值
    gated_nonzero       INTEGER,   -- 门控期仍有非零输出
    grid_breach         INTEGER,   -- 关口越契约需量
    grid_breach_soc_limited INTEGER,
    tr_breach           INTEGER,   -- 变压器越限
    soc_violation       INTEGER,   -- SOC 越界
    hard_ok             INTEGER,
    safety_ok           INTEGER,
    all_ok              INTEGER
);

-- ---------------------------------------------------------------------
-- v1.5 上端第二份输入：IOA 转发表（IEC104「IOA ↔ EMS 点名」的平台侧存档）
--
-- ★ 与 device_point_map（每台一份、行序即索引）不同：这张表**全站只有一张**，
--   且行序没有意义 —— IEC104 靠 IOA 定位，所以可以任意增删排序。
--
-- ★ 为什么既要库又要文件：`config/point-map/` 整个目录是 gitignore 的运行时
--   产物，丢掉重来要拿着调度给的纸质转发表重填 30 行；而文件是 P3 网关真的
--   会去读的那一份，两者都要有（这与下端点表的处理方式一致：库是存档，
--   文件是通道）。二者不一致时界面会把不一致显示出来，而不是默认哪个对。
--
-- ★ grp / offset_v：group 与 offset 在 SQL 里是保留字/易混词，换名字比到处
--   加引号可靠 —— 与 device_point_map 把 table 列存成 table_kind 同理。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS upstream_point_map (
    ioa      INTEGER PRIMARY KEY,   -- IEC104 信息对象地址，全表唯一
    kind     TEXT    NOT NULL,      -- 9 个 token 之一，见 upmapconf.KINDS
    grp      INTEGER NOT NULL DEFAULT 1,
    name     TEXT    NOT NULL,      -- 中文名（给人看）
    src      TEXT    NOT NULL DEFAULT '',   -- EMS 点名；下行点留空
    scale    REAL    NOT NULL DEFAULT 1.0,  -- 工程量 × scale + offset = 协议值
    offset_v REAL    NOT NULL DEFAULT 0.0,
    unit     TEXT    NOT NULL DEFAULT '',
    note     TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_uppm_src ON upstream_point_map(src);

-- ---------------------------------------------------------------------
-- app_user / session / audit_log —— 用户与权限
--   role: admin（全部）/ operator（可写配置与指令）/ viewer（只读）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app_user (
    user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,        -- pbkdf2_hmac(sha256)
    salt          TEXT NOT NULL,
    iterations    INTEGER NOT NULL,
    role          TEXT NOT NULL DEFAULT 'viewer',
    display_name  TEXT,
    enabled       INTEGER DEFAULT 1,
    created_at    TEXT,
    must_change   INTEGER DEFAULT 0,        -- 1 = 下次登录强制改口令（等保「首次登录改密」）
    password_changed_at TEXT,               -- 上次改口令时刻（供更换周期提醒）
    failed_attempts INTEGER DEFAULT 0,      -- 连续登录失败计数
    locked_until  TEXT                      -- 锁定截止时刻（NULL = 未锁定）
);

CREATE TABLE IF NOT EXISTS session (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    created_at TEXT,
    expires_at TEXT,
    FOREIGN KEY (user_id) REFERENCES app_user(user_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT,
    username   TEXT,
    action     TEXT,
    target     TEXT,
    detail     TEXT,
    chain_hash TEXT                     -- 哈希链（防篡改）：hash(前一条 chain_hash + 本条内容)
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
-- ★ 这里**不许**建 chain_hash 的索引：新列用 ALTER TABLE 补（见 emsdb.MIGRATIONS），
--   而 executescript(schema.sql) 跑在 migrate() **之前** —— 老库上 `CREATE TABLE
--   IF NOT EXISTS` 被跳过、列还没补上，此刻建索引会报 `no such column: chain_hash`
--   并把整个 schema 脚本炸掉（importer 随之失败）。
--   该索引改在 emsdb.migrate() 补完列之后再建。

-- ---------------------------------------------------------------------
-- soe_event —— 事件顺序记录（SOE，v1.7）
--
-- 数据来源：20/src/soe_store.h 落盘的 soe.log（稳定文本契约，一行一事件）。
--   seq,t,level,source,code,kind,value,message
-- 这是**运行时产物**（11/ 主站或 20/alarm_demo.exe 跑出来的），不是 10/build
-- 的仿真三件套 —— 所以导入走独立的 import_soe()，不进 import_all()。
--
-- level 口径对齐 soe_store.h 的 SoeLevel：DEBUG/INFO/WARN/ERROR/FATAL。
--   ★ 注意与 alarm.level（INFO/WARNING/DERATED/FAULT/EMERGENCY）是**两套**：
--     20/README §2.1 明确写了这个分界，SOE 走日志口径、告警走平台库口径。
-- kind：SET / CLEAR（事件发生 / 恢复）。seq 单调递增，是文件内唯一真相源。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS soe_event (
    seq       INTEGER PRIMARY KEY,          -- 文件内单调递增序号（真相源，重开文件接着上一个）
    ts        REAL NOT NULL,                -- 事件时刻（秒，%.6f）
    level     TEXT NOT NULL,                -- DEBUG / INFO / WARN / ERROR / FATAL
    source    TEXT NOT NULL,                -- SYSTEM/FSM/SAFETY/COORD/STRATEGY/DEVICE/COMM/CONFIG/ECON
    code      TEXT NOT NULL,                -- 事件码名（如 COMM_LOST_BMS）
    kind      TEXT NOT NULL,                -- SET / CLEAR
    value     REAL NOT NULL DEFAULT 0,
    message   TEXT NOT NULL DEFAULT '',
    imported_at TEXT                         -- 导入平台库的时刻（区别于事件自身 ts）
);

CREATE INDEX IF NOT EXISTS idx_soe_ts    ON soe_event(ts);
CREATE INDEX IF NOT EXISTS idx_soe_level ON soe_event(level);

-- ---------------------------------------------------------------------
-- aux_point —— 辅助系统（消防/温控/安防/开关）点表存档（v1.7）
--
-- 数据来源：17/data/mod_fire|hvac|sec|switch.json（选配模块点表，26 点）。
-- 这是**点表定义层**的存档，与 device_point_map 同一性质：平台侧记录
-- 「系统支持哪些辅助点、各是什么类型/单位/默认值」，供运维对账。
--
-- ★ 运行值不在这里：辅助点的实时值由 17/ 模拟器经 PointSink 发布到 RT_DB，
--   平台（Python）读 RT_DB 需要跨进程桥接（与 C1「平台→07 下发」同源的那条
--   架构决策），尚未闭合。所以本表只有定义，没有 value 列 —— 不伪造「有值」。
--   前端按「点表已定义、运行值待桥接」如实展示。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS aux_point (
    name      TEXT PRIMARY KEY,          -- 点名（如 ALM.FIRE.SMOKE），两侧对齐的锚点
    device    TEXT NOT NULL,             -- fire / hvac / sec / switch
    zone      TEXT NOT NULL,             -- meas / sta / alm / cmd / cfg
    ptype     TEXT NOT NULL,             -- analog / digital
    unit      TEXT NOT NULL DEFAULT '',
    lo        REAL NOT NULL DEFAULT 0,   -- range 下界
    hi        REAL NOT NULL DEFAULT 0,   -- range 上界
    def_val   REAL NOT NULL DEFAULT 0,   -- 默认值
    note      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_aux_dev ON aux_point(device);

-- ---------------------------------------------------------------------
-- 元信息：记录导入来源与版本，便于「换人不靠口头交接」
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);


-- =====================================================================
-- v1.9 —— 按《iSolarCloud 阳光云 O&M 用户手册》关联对照表落地的配置能力
--
-- ★ 为什么全部用 CREATE TABLE IF NOT EXISTS 且**不建索引**：
--   现场 41 MB 老库是 executescript() 整份跑的。历史教训是「依赖
--   migrate() 补出来的列」上建 CREATE INDEX 会让老库整份挂掉；
--   这几张都是全新表、无历史数据、单表行数个位数，索引没有收益，
--   索性一条都不加。老表的补列一律走 emsdb.MIGRATIONS。
--
-- ★ 层位：全部是**平台层**配置。07/ 0.1 s 实时循环与平台库之间没有
--   配置下发通道（见 aux_point 注释），因此这些表不会自动改变实时控制
--   结果。每项是否真正接入运行时，见 14/src/opsconfig.py: BINDINGS。
-- =====================================================================

-- A1 通信异常后的业务层处置档位（手册 #78 异常处置）
CREATE TABLE IF NOT EXISTS comm_fallback_policy (
    policy_id      TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    trigger        TEXT NOT NULL DEFAULT 'uplink_lost',
    action         TEXT NOT NULL DEFAULT 'hold',   -- hold / zero_power / stop / safe_plan
    hold_value_kw  REAL DEFAULT 0,
    enabled        INTEGER DEFAULT 1,
    note           TEXT DEFAULT '',
    updated_at     TEXT,
    updated_by     TEXT
);

-- A3 告警规则配置化（手册 #131 智能告警分析设置）
CREATE TABLE IF NOT EXISTS alarm_rule (
    rule_id      TEXT PRIMARY KEY,
    level        TEXT NOT NULL DEFAULT 'WARNING',
    source       TEXT DEFAULT '',
    alarm_type   TEXT DEFAULT '',
    enabled      INTEGER DEFAULT 1,
    notify_scope TEXT DEFAULT 'none',       -- none / operator / admin
    copy_from    TEXT DEFAULT '',          -- 复制到多站的源站点
    note         TEXT DEFAULT '',
    updated_at   TEXT,
    updated_by   TEXT
);

-- A4 计划 / 模板编排（手册 #54 配置分时功率模板 / #51 时间计划）
CREATE TABLE IF NOT EXISTS schedule_template (
    tpl_id        TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    granularity_s INTEGER DEFAULT 1800,    -- 时间带粒度（秒）
    slots         TEXT NOT NULL DEFAULT '[]',  -- JSON: [{start,end,power_kw}, ...]
    enabled       INTEGER DEFAULT 1,
    note          TEXT DEFAULT '',
    updated_at    TEXT,
    updated_by    TEXT
);

-- M1 分时电价模板（手册 #82）：把 07/ 写死的 0.30/0.90 变成可配模板
CREATE TABLE IF NOT EXISTS tou_tariff (
    tpl_id         TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    segments       TEXT NOT NULL DEFAULT '[]',  -- JSON: [{key,label,price_cny_kwh,start,end}]
    effective_date TEXT DEFAULT '',
    enabled        INTEGER DEFAULT 1,
    note           TEXT DEFAULT '',
    updated_at     TEXT,
    updated_by     TEXT
);

-- A7 参数任务与回读值回执（手册 #116 整站参数）
CREATE TABLE IF NOT EXISTS param_task (
    task_id        TEXT PRIMARY KEY,
    device_id      TEXT NOT NULL,
    param_name     TEXT NOT NULL,
    target_value   TEXT DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'pending',  -- pending/sent/acked/timeout/failed
    timeout_s      INTEGER DEFAULT 30,
    readback_value TEXT DEFAULT '',
    note           TEXT DEFAULT '',
    created_at     TEXT,
    finished_at    TEXT,
    updated_at     TEXT,
    updated_by     TEXT
);

-- M2 收益预期目标（手册 #96）：economics 已有「无储能基线」，这里补预期目标
CREATE TABLE IF NOT EXISTS econ_target (
    scenario_id          TEXT PRIMARY KEY,
    expected_benefit_cny REAL DEFAULT 0,
    expected_saving_pct  REAL DEFAULT 0,
    note                 TEXT DEFAULT '',
    updated_at           TEXT,
    updated_by           TEXT
);

-- M3/M5 通用键值配置：调试档位 / 升级前置门 / 目标采样粒度 / 策略回溯开关
CREATE TABLE IF NOT EXISTS ops_config (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    note       TEXT DEFAULT '',
    updated_at TEXT,
    updated_by TEXT
);

-- ---------------------------------------------------------------------
-- v1.10 厂家型号模板库（需求②）
--
-- 解决的问题：每接一款电表，客户要在界面上手抄 32 行寄存器。同一厂家同一
-- 型号装 3 台，就要抄 3 遍 —— 而抄错一个地址的表现是"读得出数、但全是错的"。
--
-- 模板 = **一款型号的定义**（型号/表类型/协议默认参数/32 行寄存器），
-- 不是一台设备的配置。新增设备时选模板 → 一次性把点表抄进
-- device_point_map / <设备号>.csv，之后那台设备就与模板解耦：
--   改模板**不**回头改已建好的设备（现场往往已经按旧表调试过）。
--   要同步，走「按模板重建点表」这个显式动作，让变化可见。
--
-- ★ 为什么行存成独立表而不是一列 JSON：
--   · 校验规则与 device_point_map 完全一致（pointmap.validate 逐行判），
--     独立表可以逐行搬、逐行比对；
--   · PDF 提取的产物需要能"改一行"再确认，JSON blob 做不到行级修订；
--   · 查询"哪些模板用了 IR 区 40001"是现场核对时的真实需求。
--
-- ★ 为什么 template_id 用归一化字符串而不是自增整数：
--   导出的模板 JSON、PDF 提取结果、现场沟通都用同一个可读 id
--   （如 `sdm_dtsd1352`），自增号换台机器就变，无法对账。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meter_template (
    template_id   TEXT PRIMARY KEY,          -- 归一化：小写字母数字下划线
    vendor        TEXT NOT NULL,             -- 厂家
    model         TEXT NOT NULL,             -- 型号
    meter_type    TEXT DEFAULT '',           -- 表类型（如 三相四线多功能表）
    -- ★ v1.11 设备角色（32 行是站级口径后的落点，用户 2026-11-22 拍板路线1）：
    --   station   完整 32 行站级主控表（默认，向后兼容存量模板）
    --   meter/pcs/bms/inverter  稀疏档模板，只含该角色手册里真有的点
    --   档模板**不能直接建台**（C++ validate_map 硬锁 32 行）；先拼装成站级视图。
    role          TEXT NOT NULL DEFAULT 'station',
    protocol      TEXT NOT NULL DEFAULT 'modbus_tcp',
    default_port  INTEGER DEFAULT 502,
    default_unit  INTEGER DEFAULT 1,
    point_count   INTEGER DEFAULT 0,         -- 行数缓存（真值以 point 表为准）
    source        TEXT DEFAULT '',           -- 来源（手册文件名 / 页码），可追溯
    note          TEXT DEFAULT '',
    created_at    TEXT,
    updated_at    TEXT,
    username      TEXT,
    UNIQUE (vendor, model)
);

CREATE TABLE IF NOT EXISTS meter_template_point (
    template_id TEXT NOT NULL,
    idx         INTEGER NOT NULL,            -- 基线索引（0..31），稀疏档跳着存、不重排
    name        TEXT NOT NULL,               -- 逐字等于基线点名
    table_kind  TEXT NOT NULL,               -- IR / HR / DI / CO
    address     INTEGER NOT NULL,            -- 0 起算（手册 40001 要减基数）
    encoding    TEXT NOT NULL,               -- f32 / u16 / i16 / bit
    word_order  TEXT NOT NULL DEFAULT 'high',
    scale       REAL NOT NULL DEFAULT 0,
    writable    INTEGER NOT NULL DEFAULT 0,
    unit        TEXT,
    note        TEXT,
    PRIMARY KEY (template_id, idx),
    FOREIGN KEY (template_id) REFERENCES meter_template(template_id)
        ON DELETE CASCADE
);

-- ---------------------------------------------------------------------
-- v1.12 需求响应 VPP 场景包（算力中心 · 场景包层）
--
-- ★ 层位：平台层台账与考核，不是实时控制回路。07/ 的 0.1 s 循环**不读**这三张表
--   —— 调度功率设定走现有 EXT 契约（IOA 6001，见 P3/rtdb_ext_sink.h 与
--   07/src/rtdb/ext_setpoints.h），本组表只承载「事件台账 / 分钟采样 / 考核结果」。
--   按 opsconfig.py 的 runtime_bound 口径如实标注为「平台侧生效、实时链路待桥接」。
--
-- ★ 三态（dr_package_state，存 ops_config）：unconfigured / configured / verified。
--   未 verified 时 dr_settlement.passed 一律留 NULL（不判达标）——
--   防止「配置一半就对外宣称能参与 VPP」。
--
-- ★ 全部 IF NOT EXISTS 且**不建索引**（沿用 v1.9 纪律：老库 executescript 整份跑，
--   在依赖 migrate 补列的表上建索引会把老库整份炸掉）；本组行数个位数到千级，无收益。
-- ---------------------------------------------------------------------

-- 需求响应事件（一次调度指令 = 一行）
CREATE TABLE IF NOT EXISTS dr_event (
    event_id      TEXT PRIMARY KEY,          -- 事件 ID（调度下发或平台生成）
    start_ts      REAL NOT NULL,             -- 响应开始时刻（Unix 墙钟秒，与 EXT.TS 同源）
    end_ts        REAL,                      -- 响应结束时刻（NULL = 进行中）
    baseline_kw   REAL,                      -- 基线负荷（NULL = 未提供，不 0 填充）
    target_kw     REAL,                      -- 目标功率（正=放电/降负荷，负=充电）
    regulation_mw REAL,                      -- 调节容量 MW（≥ dr_min_regulation_mw=5）
    aggregate_mw  REAL,                      -- 聚合容量 MW（≥ dr_min_aggregate_mw=10）
    status        TEXT NOT NULL DEFAULT 'planned',  -- planned/active/completed/cancelled
    username      TEXT,
    note          TEXT DEFAULT '',
    created_at    TEXT,
    updated_at    TEXT
);

-- 事件内的分钟采样（响应曲线 + 偏差）
CREATE TABLE IF NOT EXISTS dr_sample (
    event_id      TEXT NOT NULL,
    ts            REAL NOT NULL,             -- 采样时刻（墙钟秒），间隔按 dr_sample_interval_s=60
    target_kw     REAL,                      -- 该时刻应达到的功率
    actual_kw     REAL,                      -- 该时刻实际功率（缺测留 NULL，不 0 填充）
    deviation_kw  REAL,                      -- actual - target（NULL = 缺测）
    deviation_pct REAL,                      -- 偏差百分比（NULL = 缺测）
    PRIMARY KEY (event_id, ts),
    FOREIGN KEY (event_id) REFERENCES dr_event(event_id) ON DELETE CASCADE
);

-- 考核结果（passed 允许 NULL = 三态未 verified 不判达标）
CREATE TABLE IF NOT EXISTS dr_settlement (
    event_id       TEXT PRIMARY KEY,
    window_start   REAL,                     -- 考核窗口起（墙钟秒）
    window_end     REAL,                     -- 考核窗口止
    response_time_s REAL,                    -- 首次达到目标的时延（秒），≤120 达标
    max_dev_pct    REAL,                     -- 窗口内最大 |偏差|%，≤10 达标
    avg_dev_pct    REAL,                     -- 窗口内平均 |偏差|%
    passed         INTEGER,                  -- NULL=未判定 / 1 达标 / 0 不达标
    rule           TEXT DEFAULT '',          -- 考核规则快照（阈值来源，可追溯）
    evaluated_at   TEXT,
    FOREIGN KEY (event_id) REFERENCES dr_event(event_id) ON DELETE CASCADE
);

-- =====================================================================
-- v1.13 场景包 B · 智算功率协同（不动 40 点表索引）
-- =====================================================================
-- GPU 负荷信号采样：算力侧推来的功率信号（秒级对齐后），本表只记录，
-- 07/ 的 0.1s 实时循环不读。source 显式标注来源，缺测由调用方留 NULL。
CREATE TABLE IF NOT EXISTS compute_load_sample (
    sample_id     TEXT PRIMARY KEY,
    ts            REAL NOT NULL,             -- 墙钟秒
    gpu_power_kw  REAL,                      -- GPU 集群实时功率（缺测 NULL，不 0 填充）
    source        TEXT DEFAULT '',           -- 信号来源：算力调度平台 / 人工录入 / 未接入
    granularity_s REAL,                      -- 原始采样粒度；实际由数据算出，不伪造
    note          TEXT DEFAULT ''
);

-- 秒级功率包络：GPU 高频负荷 -> 秒级功率设定（写入 EXT.P_SETPOINT 的候选）。
-- 爬坡约束在平台层做包络限速（秒级），毫秒脉冲仍归 PCS/BBU 固件。
CREATE TABLE IF NOT EXISTS compute_power_envelope (
    envelope_id   TEXT PRIMARY KEY,
    ts            REAL NOT NULL,
    raw_target_kw REAL,                      -- 聚合后的原始目标（未限速）
    limited_kw    REAL,                      -- 经爬坡率限速后的目标（EMS 可用的秒级包络）
    ramp_kw_per_s REAL,                      -- 本次使用的爬坡率快照（可追溯）
    applied       INTEGER DEFAULT 0,         -- 是否经下发通道真正下发（0=仅计算）
    note          TEXT DEFAULT ''
);

-- =====================================================================
-- v1.14 VPP 完整化：资源档案 + 负荷预测（运营商侧能力，平台只记录不伪造）
-- =====================================================================
-- 聚合资源档案：VPP 可调资源登记。aggregate_mw 由聚合商汇总，平台只做登记与下限校验。
CREATE TABLE IF NOT EXISTS vpp_resource (
    resource_id   TEXT PRIMARY KEY,
    name          TEXT DEFAULT '',
    resource_type TEXT DEFAULT '',           -- energy_storage / load / pv / unknown
    capacity_mw   REAL,                      -- 可调容量（缺测 NULL，不 0 填充）
    device_id     TEXT DEFAULT '',           -- 关联的本方设备（可空：外部聚合资源）
    status        TEXT DEFAULT 'registered', -- registered / active / retired
    note          TEXT DEFAULT '',
    created_at    TEXT,
    updated_at    TEXT
);

-- 负荷/出力预测：日前/日内/超短期。预测值由外部模型提供，平台只存与评估偏差。
CREATE TABLE IF NOT EXISTS vpp_forecast (
    forecast_id   TEXT PRIMARY KEY,
    horizon       TEXT NOT NULL,             -- day_ahead / intra_day / ultra_short
    target_ts     REAL NOT NULL,             -- 预测对应的时刻（墙钟秒）
    pred_kw       REAL,                      -- 预测值（缺测 NULL）
    actual_kw     REAL,                      -- 实际值（缺测 NULL，事后回填）
    source        TEXT DEFAULT '',           -- 预测来源：外部模型 / 未接入
    created_at    TEXT
);

