/* =====================================================================
   15/ — 平台接口客户端
   与 14/ 的 REST 接口一一对应。零依赖（fetch + localStorage）。
   ===================================================================== */

const API = (() => {
  const TOKEN_KEY = 'ems_platform_token';
  const USER_KEY  = 'ems_platform_user';

  let token = localStorage.getItem(TOKEN_KEY) || '';
  let user  = null;
  try { user = JSON.parse(localStorage.getItem(USER_KEY) || 'null'); } catch (e) { user = null; }

  // 登录失效时的回调（由 app.js 注入，避免这里依赖 DOM）
  let onUnauthorized = null;
  const setUnauthorizedHandler = (fn) => { onUnauthorized = fn; };

  function setSession(t, u) {
    token = t || '';
    user  = u || null;
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
    if (user) localStorage.setItem(USER_KEY, JSON.stringify(user));
    else localStorage.removeItem(USER_KEY);
  }

  function url(path, params) {
    const u = new URL(path, window.location.origin);
    if (params) {
      Object.entries(params).forEach(([k, v]) => {
        if (v !== undefined && v !== null && v !== '') u.searchParams.set(k, v);
      });
    }
    // ★ 不再把 token 塞进 URL 查询串（A8）：token 走查询参数会进浏览器历史 /
    //   代理日志 / Referer（CWE-598）。鉴权统一走 Authorization: Bearer 头。
    return u.toString();
  }

  async function call(method, path, { body, params } = {}) {
    const opt = { method, headers: {} };
    if (token) opt.headers['Authorization'] = 'Bearer ' + token;
    if (body !== undefined) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
    const res = await fetch(url(path, params), opt);
    let data = null;
    const ct = res.headers.get('content-type') || '';
    if (ct.includes('application/json')) {
      data = await res.json();
    } else {
      data = await res.text();
    }
    if (res.status === 401) {
      setSession('', null);
      if (onUnauthorized) onUnauthorized(data && data.error ? data.error : '会话已过期');
      const e401 = new Error((data && data.error) || '未登录');
      e401.status = 401;
      throw e401;
    }
    if (!res.ok) {
      // ★ 把 HTTP 状态挂到错误对象上（2026-10-16 补）。
      //   调用方必须能区分「这一刻没有数据（404）」与「真的坏了（5xx）」：
      //   两者该说的话完全不同 —— 前者要告诉用户"去哪拿数据"，后者才是"加载失败"。
      //   没有 status 时前端只能按 error 文案猜，而后端文案是自由文本，
      //   改一个字判断就错 —— 这正是本项目反复踩过的"靠字符串当契约"。
      const err = new Error((data && data.error) || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  const get  = (path, params) => call('GET', path, { params });
  const post = (path, body)   => call('POST', path, { body });
  const put  = (path, body)   => call('PUT', path, { body });
  /* v1.9：DELETE 也允许带查询参数（配置删除要传 kind / id）。
     保留单参数调用形态 —— 既有的 del(单路径) 不受影响。
     ★ 注释里不要写带引号的 /api 占位串：selftest.js 的接口契约检查会把
       所有引号内的 /api 字面量当成真实调用点，占位串会被判成后端缺路由。 */
  const del  = (path, params) => call('DELETE', path, { params });

  // ---- 具体接口 ----
  return {
    setUnauthorizedHandler,
    setSession,
    get token() { return token; },
    get user()  { return user; },

    health:          ()          => get('/api/health'),
    login:           (u, p)      => post('/api/login', { username: u, password: p }),
    logout:          ()          => post('/api/logout', { token }),
    me:              ()          => get('/api/me'),

    overview:        (sc, t)     => get('/api/overview',  { scenario: sc, t }),
    realtime:        (sc, t)     => get('/api/realtime',  { scenario: sc, t }),
    series:          (sc, keys, points) =>
                                    get('/api/series', { scenario: sc, keys: (keys || []).join(','), points }),
    steps:           (sc, p)     => get('/api/steps',     Object.assign({ scenario: sc }, p)),
    commands:        (sc, p)     => get('/api/commands',  Object.assign({ scenario: sc }, p)),
    alarms:          (sc, p)     => get('/api/alarms',    Object.assign({ scenario: sc }, p)),
    // 交叉筛选：传 level / source 时，各维度的计数会带上**另一个**维度的筛选，
    // 但不带自己那份（否则选中 FAULT 后 WARNING 变 0，就再也点不回去了）。
    // 与后端 h_alarm_summary 的 _where() 同一口径。
    alarmSummary:    (sc, p)     => get('/api/alarms/summary', Object.assign({ scenario: sc }, p)),
    // SOE 事件流（20/ soe.log 接入后）：无 scenario 维度，是「站里发生过什么」的
    // 按时间线性记录。空表 = 该链路尚未接入，前端按 0 行显式标「未接入」。
    soe:             (p)         => get('/api/soe', p),
    // OTA 状态与版本（22/ 离线升级器的只读视图）：平台不驱动升级，只看
    // 「当前版本 / 升级状态 / 可用版本」。未部署时 deployed=false。
    otaStatus:       ()          => get('/api/ota/status'),
    // 进程健康（19/ supervisor 落的 procs.json 只读视图）：supervising=false
    // = 守护器没在跑，如实报，不伪造「4 进程都在跑」。
    procHealth:      ()          => get('/api/proc/health'),
    // 辅助系统点表（17/ 选配模块 mod_*.json 定义层）：只含定义，运行值待桥接。
    auxPoints:       ()          => get('/api/aux-points'),

    devices:         ()          => get('/api/devices'),

    // ---- 接入装配（v1.5）：上端 = 调度侧 IEC104 从站；下端 = 设备侧 Modbus 主站 ----
    access:          ()          => get('/api/access'),
    saveUpstream:    (body)      => put('/api/access/upstream', body),
    // 上端第二份输入：IOA 转发表（v1.6 起**可保存**：平台校验后原子落盘到
    // config/point-map/active.pointmap.csv，网关启动时按约定路径读它）
    upstreamPointMap:()          => get('/api/upstream/point-map'),
    saveUpstreamPointMap:(rows)  => put('/api/upstream/point-map', { rows }),
    resetUpstreamPointMap:()     => del('/api/upstream/point-map'),
    upstreamPointMapCsvUrl:(tpl) => url('/api/upstream/point-map.csv',
                                        tpl ? { template: 1 } : undefined),

    // ---- 「接入调度主站」九步向导（v1.14） ----
    // ★ 字段定义（哪步有哪些格、哪些必填）由后端 GET 一起返回，前端**不写死**。
    //   前端只按 schema 画；完成校验也只由后端判，前端把 400 的消息原样给它看。
    //   理由见 CHANGES.md §94：同一份清单两处分头维护，迟早不一致。
    accessDraft:     ()          => get('/api/access-draft'),
    saveAccessDraft: (body)      => put('/api/access-draft', body),
    resetAccessDraft:()          => del('/api/access-draft'),
    /* step = 第几步：带上是「本步那份」，不带是九步总台账。
       每一份的文件名与列都由后端 export_step 决定，前端不拼。 */
    accessDraftCsvUrl:(step)      => url('/api/access-draft.csv'
                                          + (step ? ('?step=' + step) : '')),
    device:          (id)        => get(`/api/devices/${encodeURIComponent(id)}`),

    // ---- 设备接入（schema v1.2）：通信参数 + 点表 ----
    // 点表保存是"先校验 → 落盘 → 写库"，任一步失败服务端整体回滚，
    // 所以前端只需处理"成功 / 报错"两种结果，不必自己补偿。
    createDevice:    (body)      => post('/api/devices', body),
    // ---- 厂家型号模板库（schema v1.10）：一款型号一份定义，建台时直接选 ----
    // 列表**不带**点表行（32 行 × N 份会把弹层拖死），要看行数用模板详情。
    meterTemplates:  ()          => get('/api/meter-templates'),
    meterTemplate:   (id)        => get(`/api/meter-templates/${encodeURIComponent(id)}`),
    createTemplate:  (body)      => post('/api/meter-templates', body),
    // 导入现成模板文件：前端把 JSON 文本解析成对象直接传（文本文件，无需 base64）。
    // 与 createTemplate 走同一个后端校验/入库判据；table_kind→table 由后端归一化。
    importTemplate:  (body)      => post('/api/meter-templates/import', body),
    updateTemplate:  (id, body)  => put(`/api/meter-templates/${encodeURIComponent(id)}`, body),
    deleteTemplate:  (id)        => del(`/api/meter-templates/${encodeURIComponent(id)}`),
    // 角色分档（schema v1.11）：多份稀疏档按 idx 拼成站级 32 行**只读对账视图**。
    // 只读：不建台、不改设备点表；冲突由后端 409 显式报，前端不吞。
    assembleTemplates: (ids) =>
      post('/api/meter-templates/assemble', { template_ids: ids }),
    // 模板 → 设备：显式重建这台的点表（改模板不会自动改已建好的设备）
    pointsFromTemplate: (id, tid) =>
      post(`/api/devices/${encodeURIComponent(id)}/point-map/from-template`,
           { template_id: tid }),
    // 同型号批量实例化（v1.12）：一款型号一次落到多台，逐台各自原子。
    // 返回 {applied[], failed[], active_written} —— 前端必须把 failed 说出来，
    // 否则"十台套了九台"会显示成全部成功。
    applyTemplateBatch: (tid, ids) =>
      post(`/api/meter-templates/${encodeURIComponent(tid)}/apply`,
           { device_ids: ids }),
    pointMap:        (id)        => get(`/api/devices/${encodeURIComponent(id)}/point-map`),
    savePointMap:    (id, rows)  => put(`/api/devices/${encodeURIComponent(id)}/point-map`, { rows }),
    saveConn:        (id, body)  => put(`/api/devices/${encodeURIComponent(id)}/conn`, body),
    // CSV 导出走直链（带 token 查询参数），交给浏览器下载，不经 fetch
    pointMapCsvUrl:  (id, tpl)   => url(`/api/devices/${encodeURIComponent(id)}/point-map.csv`,
                                        tpl ? { template: 1 } : undefined),

    strategies:      ()          => get('/api/strategies'),
    updateStrategy:  (id, body)  => put(`/api/strategies/${encodeURIComponent(id)}`, body),

    modes:           ()          => get('/api/modes'),
    activateMode:    (modeId)    => post('/api/modes/activate', { mode_id: modeId }),

    // ---- 引擎双模式（schema v1.4）：运行模式 = 实时引擎；仿真模式 = 离线批量仿真 ----
    // GET /api/engine 是"当前引擎模式 + 实时引擎状态 + 可选数据源"的唯一出处，
    // 也是界面上"现在跑的是模型、不是真机"这句话的出处（sources[].available/why）。
    engine:          ()          => get('/api/engine'),
    setEngine:       (eng)       => post('/api/engine', { engine: eng }),
    liveStart:       (body)      => post('/api/engine/live/start', body || {}),
    liveStop:        ()          => post('/api/engine/live/stop', {}),
    liveReset:       ()          => post('/api/engine/live/reset', {}),

    // ---- 数据源（设备管理页唯一的开关）----
    // 一次决定两端：模拟数据源 = 下端设备替身 + 上端模拟调度；
    // 现场数据源 = 下端真实设备 + 上端上级调度。
    // 其他页面**不调用**这两个接口 —— 它们只认"有没有数据"。
    dataSource:      ()          => get('/api/data-source'),
    // 两端是各自独立的开关：一次只切一端（end 必填，后端会拒掉没带 end 的请求）
    setDataSource:   (end, kind) => post('/api/data-source', { end, kind }),
    // 模拟源**总开关**（v1.7）：一个开关管两端 + 一键换一套。
    //   enable=true  两端一起切 sim，并把①的模拟专用字段按当前套填好
    //   enable=false 两端一起切回 real（真实值一直在，不会被清）
    //   rotate=true  套号 +1（循环）
    // ★ 与 setDataSource 的分工：那个是"逐端微调"，这个是"一键进入联调态"。
    simSource:       ()          => get('/api/sim-source'),
    setSimSource:    (body)      => post('/api/sim-source', body),
    // ★ 进程与配置分开两条通道：simProc 改的是"谁在跑"，setSimSource 改的是"表"。
    //   合成一条就会重演「点了启用、表变了、进程没变、页面还是空的」。
    simProc:         (body)      => post('/api/sim-source/proc', body),

    simRuns:         (limit)     => get('/api/sim/runs', { limit }),
    simStart:        (body)      => post('/api/sim/runs', body),
    simRun:          (id)        => get(`/api/sim/runs/${encodeURIComponent(id)}`),
    simDelete:       (id)        => del(`/api/sim/runs/${encodeURIComponent(id)}`),

    economics:       ()          => get('/api/economics'),
    energy:          ()          => get('/api/energy'),
    report:          (sc, period)=> get('/api/report', { scenario: sc, period }),
    invariants:      ()          => get('/api/invariants'),

    sendCommand:     (body)      => post('/api/control/command', body),

    audit:           (limit)     => get('/api/audit', { limit }),
    auditVerify:     ()          => get('/api/audit/verify'),
    users:           ()          => get('/api/users'),
    createUser:      (body)      => post('/api/users', body),
    // A1/A3 强制改密：当前用户改自己的口令（验旧口令，改完旧 token 全失效）
    changeOwnPassword:(oldPw, newPw) => post('/api/me/password',
                                              { old_password: oldPw, new_password: newPw }),
    // 管理员重置他人口令（可强制对方下次登录改密）
    resetUserPassword:(id, newPw, mustChange) => put(`/api/users/${encodeURIComponent(id)}/password`,
                                                     { new_password: newPw, must_change: mustChange }),

    // ---- 需求响应 VPP 场景包（schema v1.12）：只读监控 + 结算考核 ----
    // 三态由后端给出；未 verified 时考核 passed 留 NULL（前端据此显示"未判定"，不伪造达标）。
    // 路径与 14/src/api.py 的 ROUTES 一一对应，接口契约自检会逐条比对。
    drOverview:   ()          => get('/api/dr/overview'),
    drEvents:     ()          => get('/api/dr/events'),
    drEvent:      (id)        => get(`/api/dr/events/${encodeURIComponent(id)}`),
    drSetStatus:  (id, status)=> put(`/api/dr/events/${encodeURIComponent(id)}/status`, { status }),
    drAddSample:  (id, body)  => post(`/api/dr/events/${encodeURIComponent(id)}/samples`, body),
    drSettle:     (id)        => post(`/api/dr/events/${encodeURIComponent(id)}/settle`, {}),

    // 走 fetch + Bearer + Blob 下载（A8）：CSV 导出不再依赖 ?token= 查询串。
    // 返回 {ok, error} 供调用方判断（后端会鉴权，401 时不能假装下载成功）。
    downloadFile:     (path, params, filename) => new Promise((resolve) => {
      const opt = { method: 'GET', headers: {} };
      if (token) opt.headers['Authorization'] = 'Bearer ' + token;
      fetch(url(path, params), opt).then((res) => {
        if (!res.ok) return res.text().then((t) => resolve({ ok: false, error: t }));
        return res.blob().then((blob) => {
          const a = document.createElement('a');
          a.href = URL.createObjectURL(blob);
          a.download = filename || 'export.csv';
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(() => URL.revokeObjectURL(a.href), 1000);
          resolve({ ok: true });
        });
      }).catch((e) => resolve({ ok: false, error: String(e) }));
    }),


    // ---- v1.9 策略与运维配置中心（关联手册 12 项能力）----
    // 字段定义由 GET /api/ops/overview 下发，前端不写死第二份清单。
    opsOverview:     ()          => get('/api/ops/overview'),
    opsSavePolicy:   (kind, item)=> post('/api/ops/policies', { kind, item }),
    opsDelPolicy:    (kind, id)  => del('/api/ops/policies', { kind, id }),
    opsSetConfig:    (body)      => put('/api/ops/config', body),
    opsReview:       (sc)        => get('/api/ops/review', { scenario: sc }),
    opsAckAlarms:    (body)      => post('/api/ops/alarms/ack', body),
    // 两个导出走 __raw__ 文件通道（fetch + Bearer + Blob），不是直链
    opsTouHeader:    ()          => API.downloadFile(
      '/api/ops/export/tou-header', {}, 'tou_config.h'),
    opsPrecheck:     ()          => API.downloadFile(
      '/api/ops/export/ota-precheck', {}, 'precheck.json'),

    // ---- 设备管理页：PDF → 点表向导（会话步骤，最终入库复用 createTemplate）----
    // PDF 用 base64 JSON 上传：server.py 只解析 JSON，改 multipart 会动到公共服务。
    p2mUpload:    (b)   => post('/api/pdf2meter/sessions', b),
    p2mSession:   (sid) => get(`/api/pdf2meter/sessions/${encodeURIComponent(sid)}`),
    p2mExtract:   (sid) => post(`/api/pdf2meter/sessions/${encodeURIComponent(sid)}/extract`, {}),
    p2mQc:        (sid) => post(`/api/pdf2meter/sessions/${encodeURIComponent(sid)}/qc`, {}),
    p2mSkeleton:  (sid) => post(`/api/pdf2meter/sessions/${encodeURIComponent(sid)}/skeleton`, {}),
    p2mTemplate:  (sid, b) => post(`/api/pdf2meter/sessions/${encodeURIComponent(sid)}/template`, b),
    p2mDiscard:   (sid) => del(`/api/pdf2meter/sessions/${encodeURIComponent(sid)}`, {}),

    download:        (kind, sc)  => API.downloadFile(
      `/api/export/${kind}`, { scenario: sc }, `${kind}_${sc}.csv`),
  };
})();
