/* =====================================================================
   15/assets/orbit3d.js — 可嵌入的三维视图引擎（零依赖 / 无网络请求）

   ★ 为什么不是 iframe：总览 / 装配视图都在 LIVE_PAGES，每 5 s 整页重建。
     iframe 被移除再插入会重新加载，相机姿态、拖拽手势、选中态全丢。
     这里用「同文档 canvas + 按 key 缓存实例」：重渲染时把画布节点搬到
     新容器（DOM 节点移动不重载），acquire() 复用同一个实例，姿态全保留。

   ★ 为什么整段包进工厂：原型里相机 / 面片 / 标签都是顶层变量，
     三个宿主同时存在会互相覆盖。包进 create() 后每实例一份闭包状态。

   交互约定同轨道控制器：左键旋转 / 滚轮缩放 / 右键平移 / 双击复位。
   动态内容一律 textContent + 节点构造，不做字符串拼接注入。
   ===================================================================== */
'use strict';
window.Orbit3D = (function () {
  /* 引擎版本戳 —— 改本文件必须 bump。
     ★ 起因：改了引擎，页面里跑的还是旧内存实例（5 s 刷新只重建 DOM，不重载脚本），
       只能靠 Ctrl+F5。以前没有任何外部标记能区分「页面是旧的」和「代码没生效」，
       只能猜。现在 `Orbit3D.ver` 与 console.info 直接给出答案。
     ★ bump 后要同步 15/tests/selftest.js 里的 ENGINE_VER 断言，忘 bump 会红。 */
  const ENGINE_VER = '2026-11-21.3';
  const CACHE = new Map();

  function create(key, host, opts) {
    opts = opts || {};
    if (typeof console !== 'undefined' && console.info) {
      console.info('[Orbit3D] engine ' + ENGINE_VER + ' · ' + key);
    }
    const scene0 = opts.scene === 'cabinet' ? 'cabinet' : 'site';
    let onPick = typeof opts.onPick === 'function' ? opts.onPick : null;

    /* ---- 实例 DOM（全部挂在 el 上，节点可跨重渲染搬移） ---- */
    const el = document.createElement('div');
    el.className = 'o3d-host';
    const sty = document.createElement('style');
    sty.textContent =
      '.o3d-host{position:relative;width:100%;height:100%;min-height:320px;overflow:hidden;' +
      'border-radius:10px;background:radial-gradient(ellipse at 50% 35%,#132038 0%,#0a1020 65%,#070c17 100%)}' +
      '.o3d-cv{position:absolute;inset:0;width:100%;height:100%;display:block;touch-action:none;cursor:grab}' +
      '.o3d-cv.dragging{cursor:grabbing}' +
      '.o3d-hud{position:absolute;right:12px;top:10px;text-align:right;pointer-events:none;' +
      'font:11px/1.7 ui-monospace,Consolas,monospace;color:#8ea6c8;text-shadow:0 1px 3px #000}' +
      '.o3d-hud b{color:#dbe8fb;font-weight:600}' +
      '.o3d-state{position:absolute;left:12px;top:10px;pointer-events:none;' +
      'font:11px/1.6 -apple-system,"PingFang SC",sans-serif;color:#9fe0f0;' +
      'background:rgba(10,24,40,.72);border:1px solid #2f7f9d;border-radius:6px;padding:3px 8px}' +
      '.o3d-state.bad{color:#ff8a9c;border-color:#7a3040}' +
      '.o3d-bar{position:absolute;left:12px;bottom:10px;display:flex;flex-wrap:wrap;gap:5px;' +
      'align-items:center;max-width:calc(100% - 24px)}' +
      '.o3d-btn,.o3d-tip{font:11px/1.5 -apple-system,"PingFang SC",sans-serif;' +
      'color:#bcd0ea;background:rgba(16,30,52,.85);border:1px solid #2b3f5e;' +
      'border-radius:5px;padding:3px 7px;cursor:pointer}' +
      '.o3d-btn.on{color:#0a1020;background:#4fc3f7;border-color:#4fc3f7}' +
      '.o3d-tip{cursor:default;color:#8ea6c8;border-color:transparent;background:rgba(10,20,36,.6)}' +
      '.o3d-exp{display:flex;align-items:center;gap:5px;color:#9fb4d2;font:11px/1.5 sans-serif;' +
      'background:rgba(16,30,52,.85);border:1px solid #2b3f5e;border-radius:5px;padding:2px 7px}' +
      '.o3d-exp input{width:92px;accent-color:#4fc3f7}';
    el.appendChild(sty);

    const cv = document.createElement('canvas');
    cv.className = 'o3d-cv';
    el.appendChild(cv);
    const ctx = cv.getContext('2d');

    const stateEl = document.createElement('div');
    stateEl.className = 'o3d-state';
    stateEl.textContent = '数据接入中…';
    el.appendChild(stateEl);

    const hudEl = document.createElement('div');
    hudEl.className = 'o3d-hud';
    el.appendChild(hudEl);

    const barEl = document.createElement('div');
    barEl.className = 'o3d-bar';
    el.appendChild(barEl);

    let expRange = null;
    let W = 1, H = 1, DPR = 1, fitted = false, raf = 0, alive = true, ro = null;
    /* 几何容器提前声明：resize() 要按「几何是否已建好」决定能否定距；
       若放在向量工具之后，ResizeObserver 早于初始化触发时会撞 TDZ。 */
    let F = [], L = [], SP = [], LAB = [], HOT = [], FLOW = [];
    let fitDiag = null;   /* 定距可观测：几何初值 / 像素反馈结果，由 peek() 暴露 */
    let fitting = false;  /* 定距反馈测量期间置真：标签/潮流标注是亮色文字，会被 measureFill 误计入模型包围盒（用户「时好时坏」截图的根因之一） */

    /* fitCamera 只在首次拿到真实尺寸时定距；之后 resize 只改画布，
       绝不重置相机 —— 否则用户缩放 / 旋转会被 5 s 重建悄悄打回默认值。 */
    function resize() {
      const r = cv.getBoundingClientRect();
      /* ★ 未布局时 r.width=0：acquire() 搬移节点后同步调 resize()，此刻新宿主
         尚未完成布局，读到 0 就 fallback 到 640 会把位图错设为 640*DPR 的尺寸，
         下一帧对账又改回正确值 —— 两次位图重设、两次清空，就是「刷新闪屏」。
         实测：CSS 恒 593.1，位图却在 890(正确)↔960(640*1.5 兜底) 间跳。
         未布局直接跳过本次（保留现有位图），由 frame() 每 32 帧的对账纠正。 */
      if (r.width <= 0 || r.height <= 0) return;
      /* 下限 1.5：普通屏 DPR=1 时位图只有 1×，放大查看必然糊；
         超采样让线条/文字在放大后仍有物理像素支撑。上限 2 控住 1GB 工控机填充量。 */
      DPR = Math.min(Math.max(window.devicePixelRatio || 1, 1.5), 2);
      W = Math.max(1, Math.round(r.width));
      H = Math.max(1, Math.round(r.height));
      /* ★ 只有位图尺寸真的变了才重设 cv.width/height：Canvas 规范规定给
         width/height 赋值（哪怕是相同值）都会**清空位图**。5 s 自动刷新时
         acquire() 会调 resize()，若无条件重设，位图被清空、下一帧 rAF 才重画，
         中间合成一帧就是用户看到的「刷新闪屏」。尺寸不变则跳过，位图保留。 */
      const pw = Math.round(W * DPR), ph = Math.round(H * DPR);
      if (cv.width !== pw || cv.height !== ph) {
        cv.width = pw; cv.height = ph;
        ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
      }
      /* fitCamera 现在遍历真实顶点：几何空集合会算出安全值却把 fitted 置 true，
         之后容器尺寸确定也不会重算。必须等 buildAll() 之后才定距。 */
      if (el.isConnected && !fitted && F.length > 0) { fitCamera(); fitted = true; }
    }
    window.addEventListener('resize', resize);
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => { if (alive && el.isConnected) resize(); });
      ro.observe(el);
    }
    host.appendChild(el);
    /* ★ resize() 不能在此时调用：fitCamera() 要读 CORE1 里的 cam/DEFAULT，
       那些 const/let 还没执行到，会撞 TDZ。首次 resize 放到实例收尾处。 */


/* ---------- 向量 ---------- */
const V = (x,y,z) => ({x,y,z});
const add = (a,b) => V(a.x+b.x, a.y+b.y, a.z+b.z);
const sub = (a,b) => V(a.x-b.x, a.y-b.y, a.z-b.z);
const mul = (a,s) => V(a.x*s, a.y*s, a.z*s);
const dot = (a,b) => a.x*b.x + a.y*b.y + a.z*b.z;
const cross = (a,b) => V(a.y*b.z-a.z*b.y, a.z*b.x-a.x*b.z, a.x*b.y-a.y*b.x);
const norm = a => { const l = Math.hypot(a.x,a.y,a.z) || 1; return mul(a,1/l); };
const mid = ps => mul(ps.reduce((s,p)=>add(s,p), V(0,0,0)), 1/ps.length);
const clamp = (v,a,b) => Math.max(a, Math.min(b, v));
const C = hex => [parseInt(hex.slice(1,3),16), parseInt(hex.slice(3,5),16), parseInt(hex.slice(5,7),16)];
const css = (c,k,a) => 'rgba(' + clamp(Math.round(c[0]*k),0,255) + ',' + clamp(Math.round(c[1]*k),0,255)
  + ',' + clamp(Math.round(c[2]*k),0,255) + ',' + (a===undefined?1:a) + ')';

const PAL = {
  pv:C('#4e8cff'), bat:C('#35e08c'), load:C('#ffb547'), grid:C('#a78bfa'),
  bus:C('#3ee6ff'), steel:C('#8fa8cc'), dark:C('#22334f'), ink:C('#e6edf7'),
  cabinet:C('#7fa6d8'), cell:C('#2fd39a'), elec:C('#ffc76b'), aux:C('#b39cf5'),
  fire:C('#ff5b5b'), shell:C('#cfdbea'), hvac:C('#8fb6e8'), white:C('#e8eef6'),
  rack:C('#26364c'), pack:C('#28c9a0'), red:C('#e84545')
};

/* ---------- 轨道相机 ---------- */
const DEFAULT = { yaw:-0.78, pitch:0.46, dist:340, tx:0, ty:0, tz:14 };
const cam = {
  yaw:DEFAULT.yaw, pitch:DEFAULT.pitch, dist:DEFAULT.dist,
  target:V(DEFAULT.tx,DEFAULT.ty,DEFAULT.tz), fov:44*Math.PI/180,
  vyaw:0, vpitch:0
};
let flagRotate = false, flagGrid = true, flagLabel = true, flagDamp = false, explode = 0;
let scene = scene0, selected = null, hovered = null;

function camPos(){
  const cp = Math.cos(cam.pitch), sp = Math.sin(cam.pitch);
  return V(cam.target.x + cam.dist*cp*Math.cos(cam.yaw),
           cam.target.y + cam.dist*cp*Math.sin(cam.yaw),
           cam.target.z + cam.dist*sp);
}
function basis(){
  const cp = camPos();
  const f = norm(sub(cam.target, cp));
  const r = norm(cross(f, V(0,0,1)));
  const u = cross(r, f);
  return {cp,f,r,u};
}
function project(p, B){
  const d = sub(p, B.cp), z = dot(d, B.f);
  if (z < 3) return null;
  const s = (H/2) / Math.tan(cam.fov/2);
  return {x: W/2 + s*dot(d,B.r)/z, y: H/2 - s*dot(d,B.u)/z, z, s:s/z};
}
function lightDir(B){ return norm(add(add(mul(B.r,-0.34), mul(B.u,0.62)), mul(B.f,-0.70))); }
/* 定距两步：几何二分给保守初值 → 用「画布上可见实体」的像素填充率反馈收敛。
   为什么必须加第二步：几何包围盒含背面剔除面、暗面、描边与半透明装饰，
   与肉眼所见差一截 —— 实测「包围盒填满 86% 时，实体亮像素只有 52.8%」。
   只按几何定距，模型永远挤在中间一小团；改用任何系数去补偿都是在猜。
   以画布像素为判据，site / cabinet、任意视角、任意窗口尺寸都自动适配。
   ★ 排除：owner=null 的地面网格/阴影（铺到 ±150，会把相机顶到 350+）、
     a<0.30 的半透明底板/玻璃装饰（诊断出的主导点就是它的四角 (65,±23,-5)）。 */
function fitCamera(){
  const pts=[];
  /* ★ 底板（a=0.20）也纳入定距包络：它是半透明的，但被裁掉时人会看到一条硬边，
     与「图被切了」的观感一致。像素口径（alpha>90）测不到它，所以只能在这里保。 */
  for(let i=0;i<F.length;i++){
    if(F[i].owner===null) continue;
    const ps=F[i].pts; for(let j=0;j<ps.length;j++) pts.push(ps[j]);
  }
  for(let i=0;i<L.length;i++){
    if(L[i].owner===null) continue;
    const ps=L[i].pts; for(let j=0;j<ps.length;j++) pts.push(ps[j]);
  }
  if(!pts.length){ cam.dist=170; return; }   // 几何未建好时不猜测

  /* ① 以引擎自己的 project() 为判据二分，保证设备顶点都不落到相机背后 */
  const needX=Math.max(1,(W/2)*0.90), needY=Math.max(1,(H/2)*0.86);
  const fits=d=>{
    cam.dist=d;
    const B=basis();
    for(let i=0;i<pts.length;i++){
      const q=project(pts[i],B);
      if(!q) return false;
      if(Math.abs(q.x-W/2)>needX || Math.abs(q.y-H/2)>needY) return false;
    }
    return true;
  };
  let lo=50, hi=800;
  for(let i=0;i<26;i++){ const m=(lo+hi)/2; if(fits(m)) hi=m; else lo=m; }
  const geoDist=clamp(hi*1.03, 95, 700);

  /* ② 像素反馈：量画布上实体亮像素的包围盒，按目标填充率拉近，最多 4 轮。
        ratio>1 表示已经超出目标（要推远），<1 表示还小（要拉近）。
        取两个方向里较大的 ratio = 保守，避免一个方向被切掉。 */
  /* 目标留足白边：标签带屏幕空间 dx/dy 外推，贴边就会被切掉。
     alpha 口径把深色柜体也计入包围盒，同距离下「亮色观感填充」比旧口径低一截
     （实测 0.52 vs 0.64）—— 目标相应上调，观感对齐用户认可的图2。 */
  const targetW=0.74, targetH=0.70;
  let dist=geoDist, fw=0, fh=0, rounds=0, clipped=false;
  fitting=true;
  for(let k=0;k<4;k++){
    cam.dist=dist;
    render(0);
    const m=measureFill();
    if(!m) break;
    fw=m.w; fh=m.h; rounds=k+1;
    /* ★ 贴边 = 已经裁切。此时量到的填充率是虚高的（被裁掉的部分看不见），
       必须推远并停，不能拿它当「还差一点」继续拉近。 */
    if(m.clipped){
      /* 推远后必须复测一次：不复测等于假设「12% 一定够」。几何横向占比高时
         可能不够，而 fitDiag.clipped 会一直留着 true —— 把「曾经裁过」当成
         「现在仍裁」，诊断就不可信，调参时会被自己误导。 */
      dist=clamp(dist*1.12, 110, 700);
      cam.dist=dist; render(0);
      const m2=measureFill();
      if(m2){
        fw=m2.w; fh=m2.h; clipped=m2.clipped;
        if(clipped) dist=clamp(dist*1.12, 110, 700);
      } else clipped=true;
      break;
    }
    const ratio=Math.max(m.w/targetW, m.h/targetH);
    if(Math.abs(ratio-1)<0.06) break;
    dist=clamp(dist*ratio, 110, 700);
  }
  fitting=false;
  /* ★ 下限兜底：像素口径测的是 alpha>90 的实体，半透明底板（alpha≈51）测不到，
     于是循环会一路拉近、把底板切出画面却报 clipped=false（实测站点场景顶点已到画布 106%）。
     几何包络（fits()）含底板，按它留 6% 余量作下限 —— 观感尺寸让位于「不切」。
     ★ 但只在「确实存在像素测不到的半透明大面」时才兜底：舱体剖视没有这种底板，
       无条件套下限会把舱体拉远、整舱变小（实测填充率掉一档）。 */
  const loopDist=dist;
  const ghost = F.some(f=>f.owner!==null && f.a<0.30);
  const floor = ghost ? geoDist*0.94 : 0;
  if(ghost) dist=Math.max(dist, floor);
  cam.dist=dist;
  /* loopDist / floor / ghost 一并外露：只看 dist 无法区分「兜底生效」与
     「像素反馈恰好收敛到同一距离」—— 两者只差 0.04 时靠一位小数反推是自欺，
     诊断字段本身必须能证明自己生效了。 */
  fitDiag={geoDist:+geoDist.toFixed(1), loopDist:+loopDist.toFixed(1),
           floor:+floor.toFixed(1), ghost:ghost, dist:+dist.toFixed(1),
           fillW:+fw.toFixed(3), fillH:+fh.toFixed(3), rounds:rounds, clipped:clipped};
}

/* 量「肉眼可见实体」占画布的比例：白壳 / 青绿电池簇 / 红色消防件。
   暗蓝背景、地面网格、半透明装饰不计入；1%~99% 分位数抑制文字标签等离群亮点。 */
function measureFill(){
  let d;
  try{ d=ctx.getImageData(0,0,cv.width,cv.height).data; }catch(e){ return null; }
  const cw=cv.width, ch=cv.height, xs=[], ys=[], step=4;
  const ex=Math.max(2,Math.round(cw*0.015)), ey=Math.max(2,Math.round(ch*0.015));
  let obj=0, edgeObj=0;
  for(let y=0;y<ch;y+=step) for(let x=0;x<cw;x+=step){
    const i=(y*cw+x)*4;
    /* 「物体像素」按 alpha 判：实体面 alpha>=90；背景晕光在边缘带 <=~53、
       网格/玻璃等低 alpha 装饰 <90 不计入。深色电池柜(#26364c)也计入 ——
       只看亮色会漏判「暗色部件被裁切」（用户图1 实锤：柜体裁出画面却判为未裁）。 */
    if(d[i+3]>90){
      obj++;
      if(x<ex||x>cw-ex||y<ey||y>ch-ey) edgeObj++;
      xs.push(x); ys.push(y);
    }
  }
  if(obj<150) return null;
  const q=(a,p)=>{ const b=a.slice().sort((u,v)=>u-v); return b[Math.floor(b.length*p)]; };
  /* 裁切判据：边缘带物体像素占比（标签已隐、低 alpha 装饰不计）。 */
  return {w:(q(xs,.99)-q(xs,.01))/cw, h:(q(ys,.99)-q(ys,.01))/ch,
          clipped: edgeObj/Math.max(1,obj)>0.02};
}

/* ---------- 几何容器 ---------- */
/* F/L/... 已在实例顶部声明（见 resize 处的说明）。 */
function resetGeo(){ F=[]; L=[]; SP=[]; LAB=[]; HOT=[]; FLOW=[]; }

function face(pts, c, o){
  o = o || {};
  const n = o.n || norm(cross(sub(pts[1],pts[0]), sub(pts[2],pts[0])));
  F.push({pts, n, c, a:o.a===undefined?1:o.a, owner:o.owner||null,
          ex:o.ex||null, edge:!!o.edge, dbl:!!o.dbl, glow:!!o.glow});
}
function line(a,b,c,o){
  o=o||{};
  L.push({pts:[a,b], c, w:o.w||1.2, a:o.a===undefined?1:o.a,
          owner:o.owner||null, ex:o.ex||null, glow:!!o.glow, frame:!!o.frame});
}
function box(cx,cy,z0,w,d,h,c,o){
  o=o||{};
  const a=cx-w/2,b=cx+w/2,p=cy-d/2,q=cy+d/2,z1=z0+h;
  const ex=o.ex||null, own=o.owner||null, al=o.a===undefined?1:o.a;
  const mk=(pts,n)=>face(pts,c,{n,a:al,owner:own,ex,edge:o.edge!==false});
  mk([V(a,p,z1),V(b,p,z1),V(b,q,z1),V(a,q,z1)], V(0,0,1));
  mk([V(a,q,z0),V(b,q,z0),V(b,q,z1),V(a,q,z1)], V(0,1,0));
  mk([V(b,p,z0),V(b,q,z0),V(b,q,z1),V(b,p,z1)], V(1,0,0));
  mk([V(a,p,z0),V(a,q,z0),V(a,q,z1),V(a,p,z1)], V(-1,0,0));
  mk([V(a,p,z0),V(b,p,z0),V(b,p,z1),V(a,p,z1)], V(0,-1,0));
  mk([V(a,p,z0),V(b,p,z0),V(b,q,z0),V(a,q,z0)], V(0,0,-1));
}
function plate(cx,cy,w,d,c,o){
  o=o||{};
  box(cx,cy,-5,w,d,5,c,{a:o.a===undefined?0.20:o.a,owner:o.owner,edge:true});
  // 地块顶面高亮描边
  const a=cx-w/2,b=cx+w/2,p=cy-d/2,q=cy+d/2,z=0.05;
  const pts=[V(a,p,z),V(b,p,z),V(b,q,z),V(a,q,z)];
  for(let i=0;i<4;i++) line(pts[i],pts[(i+1)%4],c,{w:1,a:0.42,owner:o.owner});
}
/* 接触阴影：三层同心多边形由外到内叠加。单层实心圆看起来像贴纸，
   三层才有真实的软边（每层都是低 alpha，不进像素定距口径）。 */
function shadow(cx,cy,r){
  [[1.0,0.11],[0.70,0.10],[0.42,0.11]].forEach(([s,a],li)=>{
    const pts=[];
    /* 三层各抬高 5‰：同 z 会共面打架，排序不稳时会闪 */
    const z=0.075+li*0.005;
    for(let i=0;i<16;i++){const t=i/16*Math.PI*2;pts.push(V(cx+Math.cos(t)*r*s,cy+Math.sin(t)*r*s,z));}
    face(pts, C('#04070f'), {n:V(0,0,1),a:a,dbl:true,edge:false});
  });
}

/* ---------- 场地构造小工具（站级场景专用） ----------
   ★ owner 一律 'ground'：render() 在定距测量期间会整层跳过它。
     定距（measureFill）量的是「设备占了画布多少」，铺装/标线是背景，
     一旦参与测量，整块场地就把包围盒撑满、相机被推远、设备缩成小团。
     —— 早期版本靠「把地面 α 压到 ≤0.30 让它达不到 alpha>90 阈值」来规避，
        那是数值巧合，标线因此常年灰得看不见。改成按图层排除后，
        地面可以按观感需要画到 α 0.4~0.75。
   ★ 抬升 GZ：底板顶面在 z=0，铺装/标线必须抬高一点点，否则共面闪烁。 */
const GZ = { pad:0.06, mark:0.10 };
function gpad(x1,y1,x2,y2,c,a){
  face([V(x1,y1,GZ.pad),V(x2,y1,GZ.pad),V(x2,y2,GZ.pad),V(x1,y2,GZ.pad)],
       c,{n:V(0,0,1),a:(a===undefined?0.42:a),owner:'ground',edge:false});
}
function gmark(x1,y1,x2,y2,c,a,w){
  line(V(x1,y1,GZ.mark),V(x2,y2,GZ.mark),c,
       {w:w||1.1,a:(a===undefined?0.60:a),owner:'ground'});
}
/* 黄黑警示带：沿矩形边界交替短段（段间留空即"黑"，不另画黑块） */
function hazardBand(cx,cy,w,d,c,step){
  step=step||6; const on=step*0.46;
  const run=(x1,y1,x2,y2)=>{
    const len=Math.hypot(x2-x1,y2-y1)||1, n=Math.max(1,Math.floor(len/step));
    const ux=(x2-x1)/len, uy=(y2-y1)/len;
    for(let i=0;i<n;i++){
      const s=i*step+step*0.16;
      gmark(x1+ux*s,y1+uy*s,x1+ux*(s+on),y1+uy*(s+on),c,0.72,1.7);
    }
  };
  run(cx-w/2,cy-d/2,cx+w/2,cy-d/2); run(cx+w/2,cy-d/2,cx+w/2,cy+d/2);
  run(cx+w/2,cy+d/2,cx-w/2,cy+d/2); run(cx-w/2,cy+d/2,cx-w/2,cy-d/2);
}
/* 直梯：两根立杆 + 横档（舱体端部、厂房外墙都用这个） */
function ladder(x,y,z0,h,c,own){
  line(V(x,y,z0),V(x,y,z0+h),c,{w:1.7,a:0.55,owner:own});
  line(V(x,y+1.7,z0),V(x,y+1.7,z0+h),c,{w:1.7,a:0.55,owner:own});
  const n=Math.max(2,Math.round(h/1.7));
  for(let i=0;i<=n;i++){
    const z=z0+h*i/n;
    line(V(x,y,z),V(x,y+1.7,z),c,{w:1.2,a:0.42,owner:own});
  }
}
/* 电缆桥架：两条边线 + 横档，沿 XY 任意方向（box 只能轴对齐，桥架多是斜的） */
function trayRun(x1,y1,x2,y2,z,w,c,own){
  const dx=x2-x1, dy=y2-y1, L=Math.hypot(dx,dy)||1;
  const ux=-dy/L*(w/2), uy=dx/L*(w/2);
  line(V(x1+ux,y1+uy,z),V(x2+ux,y2+uy,z),c,{w:1.4,a:0.50,owner:own});
  line(V(x1-ux,y1-uy,z),V(x2-ux,y2-uy,z),c,{w:1.4,a:0.50,owner:own});
  const n=Math.max(2,Math.round(L/4.5));
  for(let i=0;i<=n;i++){
    const t=i/n, px=x1+dx*t, py=y1+dy*t;
    line(V(px+ux,py+uy,z),V(px-ux,py-uy,z),c,{w:1,a:0.32,owner:own});
  }
}
/* 围栏：立柱 + 上下两道横杆（护栏不画网片：站级尺度上看不清，只会糊成灰面） */
function fenceRun(x1,y1,x2,y2,own,step){
  step=step||11;
  const c=C('#5b7292'), len=Math.hypot(x2-x1,y2-y1)||1;
  const n=Math.max(1,Math.round(len/step));
  for(let i=0;i<=n;i++){
    const t=i/n;
    line(V(x1+(x2-x1)*t,y1+(y2-y1)*t,0),V(x1+(x2-x1)*t,y1+(y2-y1)*t,5.2),
         c,{w:1.5,a:0.32,owner:own});
  }
  line(V(x1,y1,4.9),V(x2,y2,4.9),c,{w:1.1,a:0.26,owner:own});
  line(V(x1,y1,2.6),V(x2,y2,2.6),c,{w:1.1,a:0.22,owner:own});
}
/* 路灯：杆 + 悬臂 + 灯头 + 光晕（光晕用 sprite，比发光多边形便宜得多）
   ★ 杆身必须压暗（a≤0.36）：站级尺度下 30 单位高的立柱在画面里又粗又亮，
     会抢在设备前面变成几根白棍子 —— 灯杆是配景，不是主角。 */
function lampPost(x,y,h,own){
  const c=C('#6f86a6');
  line(V(x,y,0),V(x,y,h),c,{w:2.0,a:0.34,owner:own});
  line(V(x,y,h),V(x+4.4,y,h+0.5),c,{w:1.3,a:0.32,owner:own});
  face([V(x+4.4,y-1.1,h+0.5),V(x+6.3,y-1.1,h+0.5),V(x+6.3,y+1.1,h+0.5),V(x+4.4,y+1.1,h+0.5)],
       C('#ffe9b0'),{n:V(0,0,-1),a:0.62,owner:own,edge:false,dbl:true});
  sprite(V(x+5.3,y,h+0.2),5.0,C('#ffd47a'),0.10);
}
/* 监控立杆：杆 + 横臂 + 摄像机（枪机用一个短面片，不做盒子） */
function camPole(x,y,h,dirX,own){
  const c=C('#6f86a6');
  line(V(x,y,0),V(x,y,h),c,{w:1.7,a:0.38,owner:own});
  line(V(x,y,h),V(x+dirX*4,y,h+0.2),c,{w:1.2,a:0.34,owner:own});
  face([V(x+dirX*4,y-0.7,h+0.2),V(x+dirX*5.9,y-0.7,h+0.2),
        V(x+dirX*5.9,y+0.7,h+0.7),V(x+dirX*4,y+0.7,h+0.7)],
       C('#c9d9ea'),{n:V(0,0,-1),a:0.70,owner:own,edge:true,dbl:true});
}
function label(p,text,c,o){
  o=o||{};
  LAB.push({p,text,c:o.c||c||PAL.ink,size:o.size||12,sub:o.sub||'',
            owner:o.owner||null,ex:o.ex||null,dx:o.dx||0,
            dy:o.dy===undefined?(o.sub?-12:0):o.dy,bold:o.bold!==false,keep:!!o.keep});
}
function hot(p,owner,r){ HOT.push({p,owner,r:r||18}); }
function sprite(p,r,c,a){ SP.push({p,r,c,a:a===undefined?0.3:a}); }
function flow(a,b,c,dir,labelTxt,off){
  /* off 可选：屏幕像素偏移 {dx,dy}。四条潮流在某一拍可能并行靠得很近，
     标注固定打在中点下方就会互相压住 —— 让几何去迁就排版是本末倒置，
     这里给调用方一个显式的错位量。默认 0，不影响其它场景。 */
  FLOW.push({a,b,c,dir,label:labelTxt,off:off||null}); }

/* ---------- 平台数据（唯一真相源：当前数据集） ----------
   取不到量测时一律显示「未接入」，不用演示值或 0 冒充正常读数。 */
const NO_DATA = '未接入';
const LIVE = { pv:null, bat:null, load:null, grid:null, soc:null,
               time:'—', state:'—', scenario:'—', connected:false };
function fmtKw(v){
  if(v===null || v===undefined || v==='' || !isFinite(Number(v))) return NO_DATA;
  return Number(v).toFixed(1) + ' kW';
}
function fmtSoc(v){
  if(v===null || v===undefined || v==='' || !isFinite(Number(v))) return NO_DATA;
  const s = Number(v);
  return (s<=1 ? s*100 : s).toFixed(1) + ' %';
}
/* 系统运行状态码 → 中文。HUD 直接印 NORMAL / FAULT 的话，看屏的人得先背码表；
   与 ui.js 的 STATE_KIND（配色）同源，这里只管文字。 */
const STATE_CN = { NORMAL:'正常', READY:'就绪', INIT:'初始化', SELF_CHECK:'自检中',
  WARNING:'预警', DERATED:'降额', FAULT:'故障', EMERGENCY:'紧急',
  HOLD_LAST:'保持上一拍', OFFLINE:'离线' };
function stateCn(s){
  const k = String(s==null?'':s).toUpperCase();
  return STATE_CN[k] || s || '—';
}
function batState(v){
  if(v===null || v===undefined || !isFinite(Number(v))) return '—';
  return Number(v)>0.5 ? '放电' : Number(v)<-0.5 ? '充电' : '待机';
}
function gridState(v){
  if(v===null || v===undefined || !isFinite(Number(v))) return '—';
  return Number(v)>0.5 ? '受电' : Number(v)<-0.5 ? '反送' : '平衡';
}
function dirOf(v, base){
  return (v!==null && v!==undefined && isFinite(Number(v)) && Number(v)<0) ? -base : base;
}

/* ---------- 场景 A：站级能流（等轴测几何 + 可旋转透视相机） ----------
   布置口径（2026-11-21 按实物照片重定，参照 refs/station-20261116/）：
   · 光伏不独立占地 —— 工商业项目绝大多数是厂房屋面光伏（rooftoppv-02），
     铺在负荷厂房的坡屋面上，与厂房同一地块。但 pv_kw 是独立计量支路，
     所以屋面单独留一个可点热点，读数不并入负荷（合并的是占地，不是数据）。
   · 「并网关口」不画格构铁塔 —— subst-03 那种塔属于 110 kV 以上输电网语言。
     工商业园区侧的真实进线是：10 kV 电缆 → 进线柜（环网柜）→ 计量 → 用户侧箱变，
     对应 boxsub-03 / switchroom-02。铁塔会让懂行的人一眼看出场景画错了。
   · 三块设备区围绕中央母线：左储能、右下厂区（含屋面光伏）、右上配电。
   ★ 所有自建 face 一律显式给法向 n：坡屋面两侧的顶点顺序天然相反，
     靠 pts 顺序推法向必然有一坡错成背光（k=0.30），蓝板会糊成黑块。
   ------------------------------------------------------------------------------ */
const SITE = {
  bat:{x:-74,y:2,z:12},          // 储能舱阵列 + PCS 一体机
  load:{x:74,y:-38,z:12},        // 厂区：主厂房（坡屋面铺光伏）+ 附楼
  grid:{x:74,y:40,z:12},         // 配电：进线柜 + 箱式变电站
  bus:{x:0,y:0,z:16},            // 交流母线
  pv:{x:74,y:-38,z:22}           // 屋面光伏锚点：与 load 同一地块，不单独占地
};
/* 只有这四块画底板与投影；pv 并入 load，重复画会出现双重暗影 */
const LOTS = ['bat','load','grid','bus'];
const SITE_INFO = {
  pv:{name:'屋面光伏', en:'ROOFTOP PV', val:NO_DATA, st:'—', c:PAL.pv,
      pts:['光伏功率','辐照度','逆变器状态'],
      note:'铺于厂区主厂房坡屋面的光伏阵列；占地与厂房合并，但计量独立——读数不并入负荷。'},
  bat:{name:'储能系统', en:'BESS / PCS', val:NO_DATA, st:'—', c:PAL.bat,
      pts:['储能功率','SOC','簇电压 / 温度'],
      note:'预制舱与 PCS 升压一体机成对布置，中间留检修通道；约定放电为正，读数来自平台当前数据集。'},
  load:{name:'厂区负荷', en:'LOAD', val:NO_DATA, st:'—', c:PAL.load,
      pts:['负荷功率','需量','分项计量'],
      note:'主厂房（坡屋面铺光伏）与辅助建筑；读数来自平台当前数据集。'},
  grid:{name:'并网关口', en:'GRID / BOX SUB', val:NO_DATA, st:'—', c:PAL.grid,
      pts:['关口功率','关口表','功率因数'],
      note:'10 kV 进线柜与箱式变电站；约定 >0 为受电。不画格构铁塔——那是输电网语言。'},
  bus:{name:'交流母线', en:'AC BUS', val:NO_DATA, st:'—', c:PAL.bus,
      pts:['母线电压','频率','绝缘监测'],
      note:'汇流柱与顶盖；各路潮流在此汇接。平台当前数据集未提供母线电压测点。'}
};
/* ---------- 场地总平面（铺装 / 标线 / 大门 / 围栏 / 附属设施） ----------
   参照 refs/station-20261116/stationsol-01：真实储能站最抢眼的不是设备本身，
   而是「大块铺装 + 黄白标线 + 灯杆围栏」这一套场地语言。没有它，三个设备区
   就像悬在空中的模型；有了它，同样的设备才有尺度感与"有人在这儿运维"的可信度。
   全部走 owner='ground' 图层：定距测量时整层隐藏，正常显示时按真实对比度画。 */
function buildGround(){
  const cLine=C('#e9f1fb'), cWarn=C('#ffc76b'), cRoad=C('#060e18'), cJoint=C('#2a405e');
  /* ① 铺装：分块浇筑。★ 必须切块：铺满全场的一张大四边形在画家算法里只有
     一个深度值，会把远处设备底板整片盖住（远景看起来"雾掉/发灰"）；
     切成 8×5 块后每块按自身深度排序，遮挡关系才正确。
     顺带让每块 alpha 差 2% —— 混凝土浇筑本来就有色差，比纯色更像地坪。 */
  (()=>{
    const NX=8, NY=5, AW=200, AD=116;
    for(let ix=0;ix<NX;ix++)for(let iy=0;iy<NY;iy++){
      const x0=-100+AW*ix/NX, y0=-58+AD*iy/NY;
      const tint=(ix*3+iy*5)%4;
      gpad(x0+0.2,y0+0.2,x0+AW/NX-0.2,y0+AD/NY-0.2,C('#33465f'),0.50+tint*0.02);
    }
  })();
  /* ①b 混凝土分块缝：20 m 一道。这是最便宜的"质感"——大片空地上有了缝，
     才读得出是浇筑地坪而不是一块黑色背景。 */
  for(let gx=-80;gx<=80;gx+=20) gmark(gx,-56,gx,56,cJoint,0.34,1.0);
  for(let gy=-40;gy<=40;gy+=20) gmark(-98,gy,98,gy,cJoint,0.34,1.0);
  /* ② 场界：白色实线（红线内退 1 m） */
  const bx=99, by=57;
  gmark(-bx,-by,bx,-by,cLine,0.72,1.5); gmark(-bx,by,bx,by,cLine,0.72,1.5);
  gmark(-bx,-by,-bx,by,cLine,0.72,1.5); gmark(bx,-by,bx,by,cLine,0.72,1.5);

  /* ③ 进站道路：南侧引入，两侧路缘 + 黄色中线虚线 */
  for(let i=0;i<5;i++) gpad(-8,-58+i*8,8,-58+(i+1)*8-0.2,cRoad,0.86);
  gmark(-8.3,-58,-8.3,-18,cLine,0.60,1.2); gmark(8.3,-58,8.3,-18,cLine,0.60,1.2);
  for(let i=0;i<7;i++){
    const y=-56+i*5.6;
    gmark(0,y,0,y+2.8,C('#ffd97a'),0.66,1.2);
  }
  /* ③b 站内横向主路：大门进来先到这条路，再分向储能 / 厂区 / 配电。
     走 y≈-18 这条带：储能区底板下沿在 -18、厂区底板上沿在 -18，
     从两块底板之间穿过去，不压任何设备。 */
  for(let i=0;i<12;i++) gpad(-100+i*(200/12),-23,-100+(i+1)*(200/12)-0.2,-14,cRoad,0.86);
  gmark(-100,-23.2,100,-23.2,cLine,0.58,1.2);
  gmark(-100,-13.8,100,-13.8,cLine,0.58,1.2);
  for(let i=0;i<18;i++){
    const x=-96+i*11;
    gmark(x,-18.5,x+5.2,-18.5,C('#ffd97a'),0.62,1.2);
  }
  /* ③c 绿化带：沿场界内侧两条窄带，给深色场地一点色彩层次 */
  gpad(-96,53.5,96,56.5,C('#1c4a37'),0.70);
  gpad(-96,-56.5,-42,-53.5,C('#1c4a37'),0.70);
  gpad(28,-56.5,50,-53.5,C('#1c4a37'),0.70);
  /* ④ 大门：两根门柱 + 门楣 + 站名牌 + 半开门扇 */
  [-8.6,8.6].forEach(gx=>{
    box(gx,-58,0,1.9,1.9,7.6,C('#3b4d68'),{owner:'site',edge:true});
    box(gx,-58,7.6,2.3,2.3,0.5,C('#8fa8cc'),{owner:'site',edge:true});
  });
  line(V(-8.6,-58,7.2),V(8.6,-58,7.2),C('#8fa8cc'),{w:2.4,a:0.6,owner:'site'});
  face([V(-6.6,-58.45,5.1),V(6.6,-58.45,5.1),V(6.6,-58.45,6.9),V(-6.6,-58.45,6.9)],
       C('#e8eef6'),{n:V(0,-1,0),a:0.72,owner:'site',edge:true});
  [-8.6,8.6].forEach((gx,i)=>{
    const inner=gx>0?2.6:-2.6;
    face([V(gx,-58.2,0.4),V(gx+inner*0.55,-58.2,0.4),
          V(gx+inner*0.55,-58.2,5.6),V(gx,-58.2,5.6)],
         C('#2c4159'),{n:V(0,-1,0),a:0.82,owner:'site',edge:true});
  });
  /* ⑤ 检修通道（储能区走道双白线）+ 母线到负荷/并网的架空电缆桥架。
     桥架沿地面架 1.7 m，比再画一条走道线更像工程 —— 现场这段就是桥架在走。 */
  (()=>{
    const x1=-13,y1=0,x2=-30,y2=-4;
    const dx=x2-x1, dy=y2-y1, L=Math.hypot(dx,dy)||1;
    const ux=-dy/L*3.2, uy=dx/L*3.2;
    gmark(x1+ux,y1+uy,x2+ux,y2+uy,cLine,0.62,1.1);
    gmark(x1-ux,y1-uy,x2-ux,y2-uy,cLine,0.62,1.1);
  })();
  trayRun(13,-6, 48,-30, 1.7, 3.0, C('#54708f'), 'ground');
  trayRun(13,6, 48,30, 1.7, 3.0, C('#54708f'), 'ground');
  [[29,-17],[41,-26],[29,17],[41,26]].forEach(([px,py])=>
    line(V(px,py,0),V(px,py,1.7),C('#54708f'),{w:1.6,a:0.42,owner:'ground'}));
  /* ⑥ 设备区边界黄黑警示带（储能区 / 配电区；厂区是建筑，不需要） */
  hazardBand(SITE.bat.x,SITE.bat.y,96,40,cWarn);
  hazardBand(SITE.grid.x,SITE.grid.y,50,40,cWarn);
  /* ⑦ 车位：厂区南侧 5 格 */
  for(let i=0;i<5;i++){
    const x=54+i*7.6;
    gmark(x,-57,x,-49,cLine,0.55,1.1);
  }
  gmark(54,-49,84.4,-49,cLine,0.55,1.1);
  /* ⑧ 围栏：南侧留大门缺口，其余三面连续 */
  fenceRun(-99,-57,-10,-57,'site');
  fenceRun(10,-57,99,-57,'site');
  fenceRun(-99,57,99,57,'site');
  fenceRun(-99,-57,-99,57,'site',13);
  fenceRun(99,-57,99,57,'site',13);
  /* ⑨ 路灯：沿进站道路两侧各两根 —— 摆在四角会正对镜头变成一排白棍子，
     而沿路排布既符合实物，又能给场地一条"纵深"。 */
  [[-13,-47],[13,-47],[-13,-26],[13,-26]].forEach(([x,y])=>
    lampPost(x,y,30,'site'));
  /* ⑩ 监控：大门内侧 + 配电区外侧 */
  camPole(9.6,-56,9,1,'site');
  camPole(44,56,11,-1,'site');
  /* ⑪ 消防：消防砂箱（储能区旁）+ 灭火器箱（配电区旁）+ 室外消火栓 */
  box(-50,30,0,4.6,3.2,2.4,C('#c9a227'),{owner:'site',a:0.92,edge:true});
  line(V(-52.3,30,2.4),V(-47.7,30,2.4),PAL.ink,{w:1.6,a:0.5,owner:'site'});
  [[46,-24],[48.2,-24]].forEach((bx2,k)=>{
    box(bx2,-24,0,2.0,1.6,2.6,C('#e84545'),{owner:'site',a:0.9,edge:true});
  });
  // 室外消火栓：立管 + 两侧出水口
  line(V(20,-40,0),V(20,-40,3.4),C('#e84545'),{w:3,a:0.6,owner:'site'});
  line(V(18.6,-40,2.6),V(21.4,-40,2.6),C('#e84545'),{w:2.2,a:0.55,owner:'site'});
  line(V(20,-40,3.4),V(20,-40,4.0),C('#c9d9ea'),{w:2.6,a:0.6,owner:'site'});
  /* ⑫ 站区综合楼（控制室）：真站一定有值班室 + 二次设备间。
     缺了它，三个设备区就是露天展台；有了它，画面左下那块空地也有了归宿。 */
  (()=>{
    const bx=-28, by=-44, W=22, D=14, H=9.5, own='site';
    const shell=C('#b9c6d6'), FZ=by-D/2;
    shadow(bx,by,17);
    box(bx,by,0,W,D,H,shell,{owner:own,edge:true});
    box(bx,by,H,W+1.4,D+1.4,0.7,C('#8fa8cc'),{owner:own,edge:true});   // 挑檐
    // 门厅：玻璃门 + 雨棚
    face([V(bx-3.2,FZ-0.07,0.3),V(bx+3.2,FZ-0.07,0.3),
          V(bx+3.2,FZ-0.07,4.4),V(bx-3.2,FZ-0.07,4.4)],
         C('#8fd0ff'),{n:V(0,-1,0),a:0.55,owner:own,edge:true});
    face([V(bx-4.8,FZ,5.4),V(bx+4.8,FZ,5.4),
          V(bx+4.8,FZ-2.4,4.7),V(bx-4.8,FZ-2.4,4.7)],
         C('#33465f'),{n:V(0,-0.28,0.96),a:0.9,owner:own,edge:true});
    // 窗带（三段）
    [[-9,-5],[-2,2.6],[5,9]].forEach(([u1,u2])=>{
      face([V(bx+u1,FZ-0.06,3.0),V(bx+u2,FZ-0.06,3.0),
            V(bx+u2,FZ-0.06,5.9),V(bx+u1,FZ-0.06,5.9)],
           C('#1e2f45'),{n:V(0,-1,0),a:0.85,owner:own,edge:true});
    });
    line(V(bx,FZ-0.09,2.9),V(bx,FZ-0.09,6.0),C('#8fa8cc'),{w:1.2,a:0.35,owner:own});
    // 屋顶设备与落水管
    box(bx+6,by,H+0.7,3.0,2.6,1.6,C('#a9b8ca'),{owner:own,a:0.9,edge:true});
    [[bx-W/2+0.5,FZ-0.2],[bx+W/2-0.5,FZ-0.2]].forEach(([px,py])=>
      line(V(px,py,0.3),V(px,py,H-0.2),C('#8fa8cc'),{w:1.4,a:0.38,owner:own}));
  })();
}

function buildSite(){
  // 地面网格
  for(let g=-150;g<=150;g+=25){
    line(V(g,-150,-0.02),V(g,150,-0.02),C('#203553'),{w:1,a:0.55});
    line(V(-150,g,-0.02),V(150,g,-0.02),C('#203553'),{w:1,a:0.55});
  }
  LOTS.forEach(k=>{const s=SITE[k]; shadow(s.x,s.y,34);});
  buildGround();

  /* ---- 储能：两舱一组（预制舱 + PCS 升压一体机成对），沿 x 排开 ----
     ★ 为什么画两舱：单舱只占左侧一角，三分之一的画面是空的，再多的细节也没处放。
       工商业项目实际多是 2~4 舱成排（refs/stationsol-01）。这是**布置表达**，
       不是数据声明 —— 量测仍然只有一个储能支路，读数不变。 */
  (()=>{
    const o=SITE.bat,c=PAL.bat,own='bat';
    plate(o.x,o.y,96,40,c,{owner:own,a:0.15});
    const unit=(CX,CY)=>{
      const L=40, D=18, Z0=0.9, HT=13.1;
      const SY=CY-D/2, NY=CY+D/2, EX=CX+L/2;
      // 混凝土垫块（container-01：舱体角件不落地，坐在垫块上）
      box(CX,CY,0,L+4,D+4,0.9,C('#3d4a5c'),{owner:own,edge:true});
      /* 舱壳用浅灰钢板色，不用饱和绿：实物是白/浅灰舱体 + 深色检修门，
         品牌绿只做一道腰线。整舱涂绿会让两舱变成两块绿板子，细节全被吃掉。 */
      const SHELL=C('#c3d0de');
      box(CX,CY,Z0,L,D,HT,SHELL,{owner:own});
      // 品牌绿腰线（两侧各一条）
      line(V(CX-L/2,SY-0.08,Z0+HT*0.50),V(EX,SY-0.08,Z0+HT*0.50),c,{w:2.6,a:0.72,owner:own});
      line(V(CX-L/2,NY+0.08,Z0+HT*0.50),V(EX,NY+0.08,Z0+HT*0.50),c,{w:2.6,a:0.72,owner:own});
      /* ★ 细节层：檐口压条 / 角件 / 门五金 / 铭牌警示牌 / 直梯 / 防撞柱 /
         接地扁铁 / 舱-PCS 桥架。站级尺度下每处只占几个像素，但缺了这些
         舱体就是一块白面包；有了才是"能开门进去检修"的设备。 */
      line(V(CX-L/2,SY-0.06,Z0+HT),V(EX,SY-0.06,Z0+HT),PAL.ink,{w:1.8,a:0.42,owner:own});
      line(V(CX-L/2,NY+0.06,Z0+HT),V(EX,NY+0.06,Z0+HT),PAL.ink,{w:1.8,a:0.42,owner:own});
      [[CX-L/2,SY],[EX,SY],[CX-L/2,NY],[EX,NY]].forEach(([px,py])=>{
        line(V(px,py,Z0),V(px,py,Z0+0.8),PAL.ink,{w:3.2,a:0.45,owner:own});
        line(V(px,py,Z0+HT-0.8),V(px,py,Z0+HT),PAL.ink,{w:3.2,a:0.45,owner:own});
      });
      // 门五金：每扇三副铰链 + 立式把手
      [[CY-8.6,CY-0.4],[CY+0.4,CY+8.6]].forEach(([u1,u2])=>{
        [Z0+2.4,Z0+6.4,Z0+10.4].forEach(z=>
          line(V(EX+0.09,u1,z),V(EX+0.09,u1+1.3,z),PAL.ink,{w:1.3,a:0.40,owner:own}));
        const uh=u2-1.8;
        line(V(EX+0.10,uh,Z0+4.2),V(EX+0.10,uh,Z0+6.6),PAL.ink,{w:2.2,a:0.72,owner:own});
      });
      // 铭牌 + 高压警示牌（贴在正面，是"人做的设备"最直接的小证据）
      face([V(CX-18,SY-0.10,Z0+9.0),V(CX-11,SY-0.10,Z0+9.0),
            V(CX-11,SY-0.10,Z0+10.9),V(CX-18,SY-0.10,Z0+10.9)],
           C('#e8eef6'),{n:V(0,-1,0),a:0.70,owner:own,edge:true});
      face([V(CX-9.4,SY-0.10,Z0+9.0),V(CX-6.6,SY-0.10,Z0+9.0),
            V(CX-6.6,SY-0.10,Z0+10.9),V(CX-9.4,SY-0.10,Z0+10.9)],
           C('#ffc76b'),{n:V(0,-1,0),a:0.65,owner:own,edge:true});
      // 端部直梯（上舱顶检修空调）
      ladder(CX-L/2-0.14, CY-2.4, Z0, HT-0.6, PAL.ink, own);
      // 防撞柱：舱前三根，黄杆 + 白反光顶
      [-14,-2,10].forEach(u=>{
        line(V(CX+u,SY-4.0,0),V(CX+u,SY-4.0,3.9),C('#ffc76b'),{w:3.4,a:0.50,owner:own});
        line(V(CX+u,SY-4.0,3.9),V(CX+u,SY-4.0,4.5),PAL.ink,{w:3.4,a:0.62,owner:own});
      });
      // 接地扁铁：沿舱前侧一条
      line(V(CX-18,SY-4.6,0.13),V(CX+18,SY-4.6,0.13),PAL.cell,{w:1.5,a:0.42,owner:own});
      // 侧壁竖向波纹
      for(let i=0;i<=26;i++){
        const x=CX-L/2+L*i/26;
        line(V(x,SY-0.06,Z0+0.2),V(x,SY-0.06,Z0+HT-0.2),PAL.ink,{w:0.6,a:0.30,owner:own});
        line(V(x,NY+0.06,Z0+0.2),V(x,NY+0.06,Z0+HT-0.2),PAL.ink,{w:0.6,a:0.30,owner:own});
      }
      // 成组进风百叶（前侧壁上部两段，实物是分格百叶不是整片格栅）
      [[-15,-4],[3,14]].forEach(([u1,u2])=>{
        for(let k=0;k<6;k++){
          const z=Z0+7.4+k*0.85;
          line(V(CX+u1,SY-0.08,z),V(CX+u2,SY-0.08,z),PAL.ink,{w:1.1,a:0.60,owner:own});
        }
      });
      // 顶部空调机组 + 风扇
      box(CX-11,CY,Z0+HT,12,9,2.2,C('#a9b8ca'),{owner:own,a:0.92,edge:true});
      sprite(V(CX-11,CY,Z0+HT+2.5),4.0,PAL.hvac,0.12);
      // 端部双开门（+x 端）+ 门缝
      [[-8.6,-0.4],[0.4,8.6]].forEach(([u1,u2])=>{
        face([V(EX+0.05,CY+u1,Z0+0.3),V(EX+0.05,CY+u2,Z0+0.3),
              V(EX+0.05,CY+u2,Z0+HT-0.3),V(EX+0.05,CY+u1,Z0+HT-0.3)],
             C('#26506b'),{n:V(1,0,0),owner:own,a:0.92,edge:true});
      });
      line(V(EX+0.07,CY,Z0+0.3),V(EX+0.07,CY,Z0+HT-0.3),PAL.ink,{w:1.6,a:0.8,owner:own});
      // 运行指示灯
      face([V(CX-L/2-0.07,CY-5,Z0+10.4),V(CX-L/2-0.07,CY-1,Z0+10.4),
            V(CX-L/2-0.07,CY-1,Z0+11.4),V(CX-L/2-0.07,CY-5,Z0+11.4)],
           PAL.ink,{n:V(-1,0,0),owner:own,a:0.9,edge:false});
      // PCS 升压一体机：与舱前后成对（pcsunit-01：柜体 + 顶部风道）
      const PX=CX+6, PY=CY+19;
      box(PX,PY,0,13,11,11.2,SHELL,{owner:own,a:0.95});
      box(PX,PY,11.2,11,9,1.5,C('#a9b8ca'),{owner:own,a:0.9,edge:true});
      line(V(PX-6.5,PY-5.58,8.2),V(PX+6.5,PY-5.58,8.2),c,{w:2.2,a:0.66,owner:own});
      for(let k=0;k<5;k++){
        const z=2.8+k*1.7;
        line(V(PX-6.5,PY-4.8,z),V(PX-6.5,PY+4.8,z),PAL.ink,{w:1,a:0.55,owner:own});
      }
      // PCS 细节：正面操作屏 / 顶部风道格栅 / 底部电缆进线
      face([V(PX-4.6,PY-5.56,7.2),V(PX-2.4,PY-5.56,7.2),
            V(PX-2.4,PY-5.56,9.1),V(PX-4.6,PY-5.56,9.1)],
           C('#8fd0ff'),{n:V(0,-1,0),a:0.60,owner:own,edge:true});
      for(let k=0;k<4;k++){
        const z=11.6+k*0.55;
        line(V(PX-3.4,PY-4.4,z),V(PX+3.4,PY-4.4,z),PAL.ink,{w:1,a:0.30,owner:own});
      }
      line(V(PX+5.2,PY-5.58,0.9),V(PX+5.2,PY-5.58,5.0),PAL.ink,{w:2.4,a:0.48,owner:own});
      // 舱 → PCS 桥架（斜向，box 只能轴对齐，用 trayRun）
      trayRun(CX+16,SY+2.0, PX-3,PY-5.4, 2.4, 2.4, C('#6f86a6'), own);
    };
    unit(o.x-22, o.y-6);
    unit(o.x+22, o.y-6);
    hot(V(o.x,o.y,10),own,34);
    label(V(o.x,o.y,34),'储能','',{c:c,owner:own,size:14,sub:fmtKw(LIVE.bat)+' · '+batState(LIVE.bat),dx:30,dy:-16,bold:true});
  })();

  /* ---- 厂区：主厂房（四墙 + 双坡屋面 + 屋面光伏）+ 附楼 + 亮窗 ----
     不用 box 画厂房：box 自带水平顶面，会与坡屋面共面打架（排序不稳时
     顶面盖住坡面，屋顶就变成一块平的橙板）。四墙手写，顶面交给坡屋面。 */
  (()=>{
    const o=SITE.load,c=PAL.load,own='load',pvOwn='pv';
    const W=32,D=20,H=11,DH=4.2;
    const x1=o.x-W/2, x2=o.x+W/2, y1=o.y-D/2, y2=o.y+D/2;
    plate(o.x,o.y,50,40,c,{owner:own,a:0.15});
    // 四面墙，法向朝外
    const wall=(pts,n)=>face(pts,c,{n:n,owner:own,a:1,edge:true});
    wall([V(x1,y1,0),V(x2,y1,0),V(x2,y1,H),V(x1,y1,H)], V(0,-1,0));
    wall([V(x1,y2,0),V(x2,y2,0),V(x2,y2,H),V(x1,y2,H)], V(0,1,0));
    wall([V(x1,y1,0),V(x1,y2,0),V(x1,y2,H),V(x1,y1,H)], V(-1,0,0));
    wall([V(x2,y1,0),V(x2,y2,0),V(x2,y2,H),V(x2,y1,H)], V(1,0,0));
    /* ★ 细节层：勒脚 / 墙板竖缝 / 檐口 / 落水管 / 卷帘门与雨棚 / 屋顶通风器 /
       屋面汇流箱与走线。金属压型板厂房的可信度全靠"分缝 + 檐口 + 落水管"这套语言，
       否则就是一排橙色的盒子。 */
    const plinth=(pts,n)=>face(pts,C('#2b3b52'),{n:n,owner:own,a:1,edge:true});
    plinth([V(x1-0.3,y1-0.3,0),V(x2+0.3,y1-0.3,0),V(x2+0.3,y1-0.3,0.95),V(x1-0.3,y1-0.3,0.95)],V(0,-1,0));
    plinth([V(x1-0.3,y2+0.3,0),V(x2+0.3,y2+0.3,0),V(x2+0.3,y2+0.3,0.95),V(x1-0.3,y2+0.3,0.95)],V(0,1,0));
    plinth([V(x1-0.3,y1-0.3,0),V(x1-0.3,y2+0.3,0),V(x1-0.3,y2+0.3,0.95),V(x1-0.3,y1-0.3,0.95)],V(-1,0,0));
    plinth([V(x2+0.3,y1-0.3,0),V(x2+0.3,y2+0.3,0),V(x2+0.3,y2+0.3,0.95),V(x2+0.3,y1-0.3,0.95)],V(1,0,0));
    for(let i=1;i<8;i++){
      const sx=x1+W*i/8;
      line(V(sx,y1-0.07,1.0),V(sx,y1-0.07,H-0.15),C('#6b7f96'),{w:1,a:0.20,owner:own});
    }
    line(V(x1,y1-0.07,H),V(x2,y1-0.07,H),PAL.ink,{w:2,a:0.42,owner:own});
    line(V(x1,y2+0.07,H),V(x2,y2+0.07,H),PAL.ink,{w:2,a:0.42,owner:own});
    [[x1+0.5,y1-0.25],[x2-0.5,y1-0.25],[x1+0.5,y2+0.25],[x2-0.5,y2+0.25]].forEach(([px,py])=>
      line(V(px,py,0.3),V(px,py,H-0.2),C('#8fa8cc'),{w:1.5,a:0.40,owner:own}));
    // 卷帘门（+x 山墙）+ 卷帘横纹 + 雨棚
    face([V(x2+0.07,o.y-4.2,0.15),V(x2+0.07,o.y+4.2,0.15),
          V(x2+0.07,o.y+4.2,6.4),V(x2+0.07,o.y-4.2,6.4)],
         C('#22354d'),{n:V(1,0,0),a:0.94,owner:own,edge:true});
    for(let k=0;k<7;k++)
      line(V(x2+0.09,o.y-4.2,0.7+k*0.82),V(x2+0.09,o.y+4.2,0.7+k*0.82),
           C('#93a9c4'),{w:1,a:0.34,owner:own});
    line(V(x2+0.09,o.y-4.4,6.8),V(x2+0.09,o.y+4.4,6.8),PAL.ink,{w:2,a:0.5,owner:own});
    face([V(x2,o.y-4.8,7.0),V(x2+2.8,o.y-4.8,6.1),V(x2+2.8,o.y+4.8,6.1),V(x2,o.y+4.8,7.0)],
         C('#33465f'),{n:V(0.30,0,0.95),a:0.9,owner:own,edge:true});
    // 屋顶通风器：屋脊两侧各一台（带防雨帽）
    [-9,9].forEach(u=>{
      box(o.x+u,o.y,H+DH-0.3,2.8,2.8,2.0,C('#8fa8cc'),{owner:own,a:0.9,edge:true});
      line(V(o.x+u,o.y-1.5,H+DH+1.7),V(o.x+u,o.y+1.5,H+DH+1.7),PAL.ink,{w:2.2,a:0.55,owner:own});
    });
    // 屋面汇流箱 + 檐口走线（光伏是有接线的，不是贴上去的蓝板）
    box(o.x-12,o.y-9.2,H+DH*0.08+0.7,1.8,1.8,2.2,C('#8fa8cc'),{owner:pvOwn,a:0.9,edge:true});
    line(V(o.x-14,o.y-9.7,H+DH*0.08+1.5),V(o.x+14,o.y-9.7,H+DH*0.08+1.5),
         C('#93a9c4'),{w:1.2,a:0.34,owner:pvOwn});
    // 双坡屋面：坡面法向 (0, ∓1, D/2 : DH) 归一
    const nrm=Math.hypot(1,DH/(D/2));
    const nS=V(0,-1/nrm,(DH/(D/2))/nrm), nN=V(0,1/nrm,(DH/(D/2))/nrm);
    [-1,1].forEach(side=>{
      face([V(x1,side*D/2,H),V(x2,side*D/2,H),V(x2,o.y,H+DH),V(x1,o.y,H+DH)],
           C('#16293b'),{n:side<0?nS:nN,owner:own,a:1,edge:true});
      // 两端山墙三角封板
      [-1,1].forEach(sx=>{
        const x = sx<0?x1:x2;
        face([V(x,y1,H),V(x,y2,H),V(x,o.y,H+DH)],C('#c9902f'),
             {n:V(sx,0,0),owner:own,a:1,edge:false});
      });
    });
    // 屋面光伏：两坡各 3 排 × 4 列铺满，沿坡面参数化，留窄缝当板缝
    /* ★ 坡面坐标必须叠加地块原点 o.y：写成 side*(D/2)*(1-t) 是相对原点的绝对 y，
       整片光伏会沿 y 平移 o.y（本站 -44），看起来像飘在厂房外面。 */
    const pt=(side,s,t)=>V(x1+W*s, o.y + side*(D/2)*(1-t), H+DH*t);
    [-1,1].forEach(side=>{
      const nn = side<0?nS:nN;
      for(let r=0;r<3;r++)for(let q=0;q<4;q++){
        const s0=0.02+q*0.245, s1=s0+0.225;
        const t0=0.03+r*0.325, t1=t0+0.295;
        const p=[pt(side,s0,t0),pt(side,s1,t0),pt(side,s1,t1),pt(side,s0,t1)]
                  .map(v=>V(v.x,v.y,v.z+0.30));
        face(p,PAL.pv,{n:nn,owner:pvOwn,a:1,edge:true});
      }
    });
    // 附楼（裙房，落在厂房外侧）+ 亮窗 + 屋面排气
    box(o.x+13,o.y+11,0,10,9,8,c,{owner:own,a:0.92});
    [[-13,-7],[-5,1],[3,9]].forEach(([u1,u2])=>{
      face([V(o.x+u1,y1-0.07,2.4),V(o.x+u2,y1-0.07,2.4),
            V(o.x+u2,y1-0.07,7.0),V(o.x+u1,y1-0.07,7.0)],
           PAL.ink,{n:V(0,-1,0),owner:own,a:0.82,edge:false});
    });
    sprite(V(o.x+13,o.y+11,12),3.2,c,0.16);sprite(V(o.x+12.5,o.y+10.5,15.4),4.2,c,0.10);
    hot(V(o.x,o.y,6),own,24);
    label(V(o.x-6,o.y,24),'厂区负荷','',{c:c,owner:own,size:13,sub:fmtKw(LIVE.load),dx:-118,dy:-4,bold:true});
    // 屋面光伏：同一地块，独立热点与读数（合并占地，不合并计量）
    hot(V(o.x,o.y,H+DH+1.2),pvOwn,22);
    label(V(o.x,o.y,H+DH+3),'屋面光伏','',{c:PAL.pv,owner:pvOwn,size:12,sub:fmtKw(LIVE.pv),dx:6,dy:-34});
  })();

  /* ---- 配电：10 kV 进线柜 + 箱式变电站（工商业园区侧的真实进线形态） ---- */
  (()=>{
    const o=SITE.grid,c=PAL.grid,own='grid';
    plate(o.x,o.y,50,40,c,{owner:own,a:0.15});
    // 箱变基础台（boxsub-03：户外箱变坐混凝土基础，不是直接落地）
    box(o.x+6,o.y+9,0,29,17,0.7,C('#3d4a5c'),{owner:own,edge:true});
    // 箱变本体：高压室 / 变压器室 / 低压室
    box(o.x+6,o.y+9,0.7,26,14,11.4,c,{owner:own});
    [-6.2,-1.2].forEach(u=>
      line(V(o.x+6+u,o.y+2.05,0.9),V(o.x+6+u,o.y+2.05,12.0),PAL.ink,{w:1.3,a:0.72,owner:own}));
    // 挑檐顶盖 + 顶部高压套管
    box(o.x+6,o.y+9,12.1,28,16,0.9,c,{owner:own,a:0.95,edge:true});
    [-6.5,0,6.5].forEach(u=>box(o.x+6+u,o.y+12,13.0,1.5,1.5,2.2,c,{owner:own,a:0.9}));
    // 侧面散热百叶
    for(let k=0;k<5;k++){
      const z=2.8+k*1.6;
      line(V(o.x-7.1,o.y+3,z),V(o.x-7.1,o.y+15,z),PAL.ink,{w:1,a:0.55,owner:own});
    }
    // 低压侧双开门（-y 面）
    [[-8.5,-1.6],[0.4,8.5]].forEach(([u1,u2])=>{
      face([V(o.x+6+u1,o.y+1.95,1.1),V(o.x+6+u2,o.y+1.95,1.1),
            V(o.x+6+u2,o.y+1.95,11.2),V(o.x+6+u1,o.y+1.95,11.2)],
           C('#26506b'),{n:V(0,-1,0),owner:own,a:0.9,edge:true});
    });
    // 进线柜：3 面环网柜并排，柜顶母线套管
    for(let i=0;i<3;i++){
      const bx=o.x-26+i*8.6, by=o.y-17;
      box(bx,by,0,7.4,6.6,9.0,c,{owner:own,a:0.93});
      line(V(bx,by-3.35,0.3),V(bx,by-3.35,8.7),PAL.ink,{w:1,a:0.5,owner:own});
      box(bx,by+3.9,9.0,1.2,1.2,1.5,c,{owner:own,a:0.88});
    }
    /* ★ 细节层：基础台阶 / 散热片组 / 支柱绝缘子与避雷器 / 门五金百叶 /
       铭牌警示牌 / 箱变围栏 / 进线柜观察窗与运行灯 / 柜顶三相引线 / 电缆沟盖板 */
    // 基础台阶（-y 侧，运维上箱变要踩这一级）
    box(o.x+6,o.y+0.9,0,29,1.8,0.35,C('#33445c'),{owner:own,edge:true});
    // 散热片组：-x 侧竖向波纹（干变箱变靠这组片散热，缺了就像个玻璃盒子）
    for(let k=0;k<6;k++){
      const ry=o.y+3.4+k*2.0;
      line(V(o.x-7.2,ry,1.2),V(o.x-7.2,ry,11.6),C('#93a9c4'),{w:1.7,a:0.34,owner:own});
    }
    line(V(o.x-7.2,o.y+2.6,1.0),V(o.x-7.2,o.y+15.4,1.0),PAL.ink,{w:1.4,a:0.40,owner:own});
    line(V(o.x-7.2,o.y+2.6,11.8),V(o.x-7.2,o.y+15.4,11.8),PAL.ink,{w:1.4,a:0.40,owner:own});
    // 高压侧：支柱绝缘子（三道伞裙）+ 避雷器
    [-6.5,0,6.5].forEach(u=>{
      for(let k=0;k<3;k++)
        line(V(o.x+6+u-0.55,o.y+12,13.3+k*0.65),V(o.x+6+u+0.55,o.y+12,13.3+k*0.65),
             C('#c9d9ea'),{w:1.2,a:0.48,owner:own});
      line(V(o.x+6+u,o.y+13.4,13.1),V(o.x+6+u,o.y+13.4,15.2),C('#ff9d5c'),{w:2.2,a:0.52,owner:own});
    });
    // 门五金：把手 + 上部通风百叶
    [[-8.5,-1.6],[0.4,8.5]].forEach(([u1,u2])=>{
      for(let k=0;k<3;k++)
        line(V(o.x+6+u1+0.9,o.y+1.90,10.4-k*0.9),V(o.x+6+u2-0.9,o.y+1.90,10.4-k*0.9),
             C('#93a9c4'),{w:1,a:0.32,owner:own});
      const uh=o.x+6+(u1+u2)/2;
      line(V(uh,o.y+1.88,4.2),V(uh,o.y+1.88,6.2),PAL.ink,{w:2.2,a:0.72,owner:own});
    });
    // 铭牌 + 高压警示牌
    face([V(o.x-1.4,o.y+1.88,8.0),V(o.x+2.4,o.y+1.88,8.0),
          V(o.x+2.4,o.y+1.88,9.4),V(o.x-1.4,o.y+1.88,9.4)],
         C('#e8eef6'),{n:V(0,-1,0),a:0.70,owner:own,edge:true});
    face([V(o.x+11.0,o.y+1.88,8.0),V(o.x+13.4,o.y+1.88,8.0),
          V(o.x+13.4,o.y+1.88,9.4),V(o.x+11.0,o.y+1.88,9.4)],
         C('#ffc76b'),{n:V(0,-1,0),a:0.65,owner:own,edge:true});
    // 箱变围栏：三面围起，-x 侧留检修通道口
    fenceRun(o.x-9.5,o.y-1.4,o.x+21.5,o.y-1.4,own);
    fenceRun(o.x+21.5,o.y-1.4,o.x+21.5,o.y+19.4,own);
    fenceRun(o.x-9.5,o.y+19.4,o.x+21.5,o.y+19.4,own);
    // 进线柜：观察窗 + 运行灯 + 柜前操作地垫
    for(let i=0;i<3;i++){
      const bx=o.x-26+i*8.6, by=o.y-17;
      face([V(bx-1.7,by-3.40,5.2),V(bx+1.7,by-3.40,5.2),
            V(bx+1.7,by-3.40,6.7),V(bx-1.7,by-3.40,6.7)],
           C('#8fd0ff'),{n:V(0,-1,0),a:0.52,owner:own,edge:true});
      sprite(V(bx+2.5,by-3.45,7.8),1.3,PAL.cell,0.85);
      gpad(bx-2.8,by-4.8,bx+2.8,by-3.5,C('#12233a'),0.16);
    }
    // 柜顶 → 箱变高压侧的三相引线
    [-2.2,0,2.2].forEach(v=>
      line(V(o.x-17.8,o.y-17+v,9.6),V(o.x+6+v*0.5,o.y+11.8,13.0),
           C('#c9a227'),{w:1.5,a:0.45,owner:own}));
    // 电缆沟：两道边线 + 盖板横档，从进线柜引向箱变
    line(V(o.x-30,o.y-11,0.06),V(o.x+24,o.y-11,0.06),C('#2c4a68'),{w:1.2,a:0.5,owner:own});
    line(V(o.x-30,o.y-7.5,0.06),V(o.x+24,o.y-7.5,0.06),C('#2c4a68'),{w:1.2,a:0.5,owner:own});
    for(let i=0;i<7;i++){
      const gx=o.x-27+i*7.6;
      line(V(gx,o.y-11,0.10),V(gx,o.y-7.5,0.10),C('#4a6f96'),{w:1,a:0.28,owner:own});
    }
    hot(V(o.x+6,o.y+9,6.5),own,26);
    label(V(o.x,o.y,28),'并网关口','',{c:c,owner:own,size:13,sub:fmtKw(LIVE.grid)+' · '+gridState(LIVE.grid),dx:26,dy:-14,bold:true});
  })();

  /* 交流母线：站内 0.4 kV 母线槽，贴着地面走一条水平干线。
     ★ 不画成高柱：13×13×34 的实心柱在站级尺度上就是一座塔，
       与刚删掉的格构铁塔同类错误（输电网语言）。实物是母线槽/汇流排，
       沿线有支架，各路在其上接线。 */
  (()=>{const o=SITE.bus,c=PAL.bus,own='bus';
    const ZB=2.6, HB=1.8, LX=34;          // 槽底标高 / 槽高 / 干线长度
    plate(o.x,o.y,26,22,c,{owner:own,a:0.24});
    // 支架：立柱 + 槽体托臂
    [-15,-5,5,15].forEach(u=>{
      box(o.x+u,o.y,ZB/2,0.9,0.9,ZB,C('#3d4a5c'),{owner:own,edge:true});
    });
    // 母线槽本体（细长，横向一条）
    box(o.x,o.y,ZB,LX,2.2,HB,c,{owner:own,a:0.95});
    // 三根母排：沿槽顶露出的铜排语义（细线，不做厚块）
    [-0.62,0,0.62].forEach(v=>{
      line(V(o.x-LX/2+0.6,o.y+v,ZB+HB+0.06),V(o.x+LX/2-0.6,o.y+v,ZB+HB+0.06),
           PAL.ink,{w:1.1,a:0.55,owner:own});
    });
    // 两处插接式出线接口（储能侧 / 负荷与并网侧）
    [-11,11].forEach(u=>{
      box(o.x+u,o.y,ZB+HB,2.4,3.0,2.0,C('#26506b'),{owner:own,a:0.95,edge:true});
    });
    hot(V(o.x,o.y,ZB+HB+0.6),own,20);
    label(V(o.x,o.y,ZB+HB+11),'交流母线','',{c:c,owner:own,size:13,dx:0,dy:-4,bold:true});
  })();

  /* 各路潮流：设备 → 母线。起点都取在实体外侧，不让线从设备肚子里钻出来。 */
  // 屋面光伏：从屋脊东端上方引出，整条路径高于屋顶，不穿厂房
  flow(V(SITE.load.x+15,SITE.load.y,17.4),V(-11,0,4.6),PAL.pv,dirOf(LIVE.pv,1),'发电',{dx:-34,dy:-30});
  flow(V(SITE.bat.x+42,SITE.bat.y-8,10),V(-11,0,4.6),PAL.bat,dirOf(LIVE.bat,1),
       batState(LIVE.bat)==='充电'?'充电':'放电',{dx:-6,dy:16});
  flow(V(SITE.load.x-24,SITE.load.y-8,7),V(11,0,4.6),PAL.load,dirOf(LIVE.load,-1),'用电');
  flow(V(SITE.grid.x-8,SITE.grid.y+9,7),V(11,0,4.6),PAL.grid,dirOf(LIVE.grid,-1),
       gridState(LIVE.grid)==='反送'?'反送':'受电',{dx:40,dy:8});
}

/* ---------- 场景 B：集装箱式储能舱剖视 ----------
   依据现场提供的三张真实设备图重绘，取代原先「13 个抽象方块 + 玻璃柜」的错误造型：
   图 1 舱体剖视  → 白色集装箱、竖直电池簇、控制柜、灭火瓶、门上告警器件、进风百叶
   图 2 系统分解  → 可掀顶板、PCS 变流器、电池柜、汇流柜、控制柜、环控柜、消防主管
   图 3 消防透视  → PACK 级喷头/电磁阀、烟感温感、可燃气体探测、泄压窗、一体机、放气勿入
   舱内分区：x 负向为电池舱（5 列 × 2 排电池簇），x 正向为电气与控制区。
   ------------------------------------------------------------------------------ */
const CW=120, CD=36, CH=30, HX=CW/2, HY=CD/2;     // 舱长 x / 舱宽 y / 舱高 z

/* 爆炸按「系统」整体拆开（对应图 2 的系统分解图），不再把零件乱抛 */
const EX = {
  roof:V(0,0,1.05), shell:V(0,0,0.28), fire:V(0,0,0.95), det:V(0.15,-0.35,1.45),
  elec:V(1.05,0.10,0.05), bottle:V(0.85,-0.75,0.05),
  hvac:V(-1.35,-0.45,0.28), door:V(1.45,0,0.12)
};

/* 可点选部件：名称、分区、当前值、关联测点、实物出处 */
const CAB_PARTS = [
  {id:'racks', name:'磷酸铁锂电池簇阵列', zone:'电池舱 · 5 列 × 2 排',
   val:'10 簇 / 每簇 8 层 PACK', st:'—', c:PAL.cell,
   pts:['簇电压','簇电流','最高单体温度','SOC','簇间压差'],
   note:'图 1 / 图 3 中占舱内主体的竖直机架，抽屉式 PACK 逐层叠装；图 2 标注为「磷酸铁锂电池柜」。'},
  {id:'pcs', name:'PCS 双向变流器', zone:'电气区 · 电池簇右端',
   val:NO_DATA, st:'—', c:PAL.elec,
   pts:['AC 有功','DC 电流','模块温度','运行状态'],
   note:'图 2 左侧带风扇格栅的变流柜；本模型置于舱内电气区靠后壁一侧。'},
  {id:'control', name:'控制柜', zone:'电气区 · 右端',
   val:NO_DATA, st:'—', c:PAL.white,
   pts:['EMS 通信状态','柜内温度','门磁'],
   note:'图 1 中央偏右的白色柜体，正面带显示屏与检修门。'},
  {id:'buscab', name:'汇流柜', zone:'电气区 · 右端',
   val:NO_DATA, st:'—', c:PAL.shell,
   pts:['母线电压','绝缘阻值'],
   note:'图 2 前排并列的小柜之一，标注「汇流柜」。'},
  {id:'panel', name:'火灾报警 / 气体灭火控制器一体机', zone:'电气区 · 后壁',
   val:NO_DATA, st:'—', c:PAL.white,
   pts:['火警','故障','喷洒反馈','手自动状态'],
   note:'图 3 右侧壁挂的控制器一体机；接收烟感、温感、可燃气体浓度信号。'},
  {id:'bottle', name:'灭火剂瓶组（七氟丙烷 / 全氟己酮）', zone:'电气区 · 端门内侧',
   val:NO_DATA, st:'—', c:PAL.red,
   pts:['瓶组压力','阀位反馈','喷洒动作'],
   note:'图 1 控制柜旁的红色立瓶，图 2 左下的「七氟丙烷气体灭火系统」，图 3 的「全氟己酮火灾抑制装置」。'},
  {id:'fire', name:'消防主管 / PACK 级喷头', zone:'舱顶 · 沿舱长布置',
   val:NO_DATA, st:'—', c:PAL.fire,
   pts:['主管压力','电磁阀状态','喷头动作'],
   note:'图 2 / 图 3 中沿电池柜顶部的红色管路，向下分出 PACK 级消防抑制喷头与电磁阀。'},
  {id:'det', name:'舱级探测器组', zone:'舱顶 · 电池舱上方',
   val:NO_DATA, st:'—', c:PAL.white,
   pts:['感烟','感温','可燃气体浓度','水浸'],
   note:'图 1 顶部的感烟、感温、气体探测器与气体喷头；图 3 另有舱级感烟与全淹没喷头。'},
  {id:'hvac', name:'空调散热 / 防爆风机 / 电动百叶', zone:'左端墙 · 舱顶',
   val:NO_DATA, st:'—', c:PAL.hvac,
   pts:['舱内温度','送风温度','风机状态','百叶开度'],
   note:'图 1 的电动进风百叶与防爆壁式轴流风机，图 2 的「空调散热系统 / 环境控制系统」，图 3 的储能专用防爆风机与泄压窗。'},
  {id:'door', name:'端门告警器件', zone:'右端门',
   val:NO_DATA, st:'—', c:PAL.red,
   pts:['气体释放灯','声光报警','手动报警按钮','紧急启停'],
   note:'图 1 右门自上而下的气体释放灯、火灾声光报警器、紧急启停 / 手自动转换盒、手动报警按钮；图 3 另有「放气勿入」标识。'},
  {id:'shell', name:'集装箱舱体', zone:'结构件',
   val:'20 ft 舱体 · 剖视', st:'—', c:PAL.shell,
   pts:['舱门','舱温','消防联锁'],
   note:'图 1 / 图 3 的白色波纹钢板舱体；本模型按剖视图把前壁与前半顶板切开以便观察内部，后半顶板可随爆炸滑块上掀。'}
];
const CAB_INFO = {};
CAB_PARTS.forEach(p=>{CAB_INFO[p.id]={name:p.name,en:p.zone,val:p.val,st:p.st,c:p.c,
  pts:p.pts,note:p.note};});

/* 小尺度机械细节：全部复用现有 face/line，不引新渲染器。
   螺钉、密封条、铰链和风扇叶栅是近看时把「盒子」与「设备」区分开的关键。 */
function screwXZ(x,y,z,owner,ex,c){
  line(V(x-0.18,y,z),V(x+0.18,y,z),C(c||'#b9c8d8'),{w:0.85,a:0.78,owner,ex});
}
function ringXZ(cx,y,cz,r,n,c,owner,ex){
  for(let i=0;i<n;i++){
    const a=i/n*Math.PI*2,b=(i+1)/n*Math.PI*2;
    line(V(cx+Math.cos(a)*r,y,cz+Math.sin(a)*r),
         V(cx+Math.cos(b)*r,y,cz+Math.sin(b)*r),c,{w:1.0,a:0.72,owner,ex});
  }
}
function ringXY(cx,cy,z,r,n,c,owner,ex){
  for(let i=0;i<n;i++){
    const a=i/n*Math.PI*2,b=(i+1)/n*Math.PI*2;
    line(V(cx+Math.cos(a)*r,cy+Math.sin(a)*r,z),
         V(cx+Math.cos(b)*r,cy+Math.sin(b)*r,z),c,{w:1.0,a:0.72,owner,ex});
  }
}
function ringYZ(x,cy,cz,r,n,c,owner,ex){
  for(let i=0;i<n;i++){
    const a=i/n*Math.PI*2,b=(i+1)/n*Math.PI*2;
    line(V(x,cy+Math.cos(a)*r,cz+Math.sin(a)*r),V(x,cy+Math.cos(b)*r,cz+Math.sin(b)*r),
         c,{w:1.0,a:0.78,owner,ex});
  }
}
function fanXZ(cx,y,cz,r,owner,ex){
  ringXZ(cx,y,cz,r,16,C('#9eb2c8'),owner,ex);
  ringXZ(cx,y-0.02,cz,r*0.76,16,C('#5c738d'),owner,ex);
  for(let k=0;k<6;k++){
    const a=k/6*Math.PI*2;
    const p=(rr,aa)=>V(cx+Math.cos(aa)*rr,y-0.04,cz+Math.sin(aa)*rr);
    face([p(r*0.20,a),p(r*0.82,a+0.10),p(r*0.68,a+0.48),p(r*0.24,a+0.40)],
         C('#7188a1'),{n:V(0,-1,0),dbl:true,owner,ex,a:0.88});
  }
  face([V(cx-0.48,y-0.07,cz-0.48),V(cx+0.48,y-0.07,cz-0.48),
        V(cx+0.48,y-0.07,cz+0.48),V(cx-0.48,y-0.07,cz+0.48)],
       C('#b7c5d5'),{n:V(0,-1,0),dbl:true,owner,ex,a:0.92});
}
function fanYZ(x,cy,cz,r,owner,ex){
  for(let i=0;i<16;i++){
    const a=i/16*Math.PI*2,b=(i+1)/16*Math.PI*2;
    line(V(x,cy+Math.cos(a)*r,cz+Math.sin(a)*r),V(x,cy+Math.cos(b)*r,cz+Math.sin(b)*r),
         C('#9eb2c8'),{w:1.0,a:0.72,owner,ex});
  }
  for(let k=0;k<6;k++){
    const a=k/6*Math.PI*2;
    const p=(rr,aa)=>V(x+0.03,cy+Math.cos(aa)*rr,cz+Math.sin(aa)*rr);
    face([p(r*0.20,a),p(r*0.82,a+0.10),p(r*0.68,a+0.48),p(r*0.24,a+0.40)],
         C('#7188a1'),{n:V(1,0,0),dbl:true,owner,ex,a:0.88});
  }
  box(x,cy,cz,0.16,0.9,0.9,C('#b7c5d5'),{owner,ex,a:0.92});
}
function fanXY(cx,cy,z,r,owner,ex){
  ringXY(cx,cy,z,r,16,C('#a9b9ca'),owner,ex);
  ringXY(cx,cy,z+0.02,r*0.76,16,C('#657b91'),owner,ex);
  for(let k=0;k<6;k++){
    const a=k/6*Math.PI*2;
    const p=(rr,aa)=>V(cx+Math.cos(aa)*rr,cy+Math.sin(aa)*rr,z+0.03);
    face([p(r*0.20,a),p(r*0.82,a+0.10),p(r*0.68,a+0.48),p(r*0.24,a+0.40)],
         C('#7b90a6'),{n:V(0,0,1),dbl:true,owner,ex,a:0.88});
  }
  box(cx,cy,z,0.9,0.9,0.16,C('#c2cedb'),{owner,ex,a:0.92});
}
function doorHardware(x0,x1,y,z0,z1,owner,ex){
  const c=C('#738aa3');
  line(V(x0,y,z0),V(x1,y,z0),c,{w:0.9,a:0.68,owner,ex});
  line(V(x1,y,z0),V(x1,y,z1),c,{w:0.9,a:0.68,owner,ex});
  line(V(x1,y,z1),V(x0,y,z1),c,{w:0.9,a:0.68,owner,ex});
  line(V(x0,y,z1),V(x0,y,z0),c,{w:0.9,a:0.68,owner,ex});
  [z0+1.8,(z0+z1)/2,z1-1.8].forEach(z=>
    line(V(x1-0.35,y-0.02,z-0.45),V(x1-0.35,y-0.02,z+0.45),C('#b6c4d3'),{w:1.4,a:0.82,owner,ex}));
  [[x0+0.45,z0+0.45],[x1-0.45,z0+0.45],[x0+0.45,z1-0.45],[x1-0.45,z1-0.45]].forEach(([x,z])=>
    screwXZ(x,y-0.03,z,owner,ex));
}

/* 单层 PACK 抽屉面板 + 机架：实物图里最显眼的青绿色横向分层 */
/* 电池簇：实物（图 3）是「深色柜体 + 抽出式 PACK 抽屉」，不是绿色薄板堆叠。
   一层 PACK = 面板 + 双抽屉分缝 + 右端观察窗 + 拉手；
   柜体 = 立柱 / 踢脚 / 簇编号铭牌 / 四只脚轮；
   柜顶 = PACK 级电磁阀 + 柜内半球喷头（图 3 的两个标注，沿竖直链路接进主管）。
   ★ 面数纪律：脚轮、拉手、分缝一律用线（0 面），只有面板与观察窗占面 ——
     10 簇每簇 +13 面，总面数还在 5 s 刷新可接受的量级内。 */
function batteryRack(cx,cy,ex){
  const w=10.5,d=9.0,z0=2.0,h=22;
  const fy=cy-d/2-0.06;
  const pk0=z0+1.0, ph=2.55;
  /* 柜体用中灰钢色而不是 PAL.rack 的深蓝灰：这个视角下深色柜体会和深色
     背景糊成一片，绿色 PACK 反而像浮在空中的格子。

     ★★ 正面绝不能画成一整张面。画家算法按「面心深度」排序：一整张覆盖 z 2~24 的
     正面，面心在 z=13；相机在上方，z 越小越远 ⇒ 下层 PACK 面板（z<13）会被整张
     正面盖掉。实测后果是 8 层只看得见上面 4 层，下半截一块平灰（和站级铺装
     必须切块是同一个坑，只是那次是盖住远景底板）。
     改法：正面按 PACK 槽位切 10 条，每条面心各自独立，再给凹槽换深色。 */
  const BX0=cx-w/2, BX1=cx+w/2, BY0=cy-d/2, BY1=cy+d/2, BZ0=z0, BZ1=z0+h;
  const BC='#52677a';
  face([V(BX0,BY1,BZ0),V(BX1,BY1,BZ0),V(BX1,BY1,BZ1),V(BX0,BY1,BZ1)],C(BC),{n:V(0,1,0),owner:'racks',ex,a:0.97,edge:true});
  face([V(BX1,BY0,BZ0),V(BX1,BY1,BZ0),V(BX1,BY1,BZ1),V(BX1,BY0,BZ1)],C(BC),{n:V(1,0,0),owner:'racks',ex,a:0.97,edge:true});
  face([V(BX0,BY0,BZ0),V(BX0,BY1,BZ0),V(BX0,BY1,BZ1),V(BX0,BY0,BZ1)],C(BC),{n:V(-1,0,0),owner:'racks',ex,a:0.97,edge:true});
  face([V(BX0,BY0,BZ1),V(BX1,BY0,BZ1),V(BX1,BY1,BZ1),V(BX0,BY1,BZ1)],C(BC),{n:V(0,0,1),owner:'racks',ex,a:0.97,edge:true});
  face([V(BX0,BY0,BZ0),V(BX1,BY0,BZ0),V(BX1,BY1,BZ0),V(BX0,BY1,BZ0)],C(BC),{n:V(0,0,-1),owner:'racks',ex,a:0.97,edge:true});
  for(let bi=0;bi<=9;bi++){
    const zA = bi===0 ? BZ0 : pk0+(bi-1)*ph;
    const zB = bi===9 ? BZ1 : pk0+bi*ph;
    if(zB-zA < 0.02) continue;
    face([V(BX0,BY0,zA),V(BX1,BY0,zA),V(BX1,BY0,zB),V(BX0,BY0,zB)],
         C('#3a4f68'),{n:V(0,-1,0),owner:'racks',ex,a:0.97,edge:false});
  }
  for(let k=0;k<8;k++){
    const zz=pk0+k*ph, zt=zz+2.05;
    /* 每层是两个独立 PACK，不再是一整条绿色色卡。深色沉槽托底、
       面板用低饱和青绿，金属上沿与底部阴影给出抽屉的厚度。 */
    face([V(cx-w/2+0.25,fy+0.03,zz-0.05),V(cx+w/2-0.25,fy+0.03,zz-0.05),
          V(cx+w/2-0.25,fy+0.03,zt+0.10),V(cx-w/2+0.25,fy+0.03,zt+0.10)],
         C('#102b31'),{n:V(0,-1,0),owner:'racks',ex,a:0.96});
    for(let side=0;side<2;side++){
      const x0=cx-w/2+0.48+side*(w/2-0.18);
      const x1=side===0?cx-0.22:cx+w/2-0.48;
      const pc=side?C(k%2?'#287f70':'#2b8977'):C(k%2?'#2d8f7b':'#319780');
      face([V(x0,fy-0.05,zz+0.12),V(x1,fy-0.05,zz+0.12),
            V(x1,fy-0.05,zt-0.08),V(x0,fy-0.05,zt-0.08)],
           pc,{n:V(0,-1,0),owner:'racks',ex,edge:true,a:0.97});
      /* 冲压上沿、底部折边、左侧四孔通风槽：这些细线让面板读起来是钣金，
         而不是纯色矩形；宽度按投影后会收敛到 1 px 左右。 */
      line(V(x0+0.12,fy-0.08,zt-0.18),V(x1-0.12,fy-0.08,zt-0.18),
           C('#8bd8bd'),{w:0.85,a:0.58,owner:'racks',ex});
      line(V(x0+0.10,fy-0.08,zz+0.26),V(x1-0.10,fy-0.08,zz+0.26),
           C('#102b31'),{w:1.15,a:0.82,owner:'racks',ex});
      for(let v=0;v<4;v++)
        line(V(x0+0.42+v*0.38,fy-0.09,zz+0.55),V(x0+0.42+v*0.38,fy-0.09,zt-0.48),
             C('#123f3c'),{w:0.95,a:0.85,owner:'racks',ex});
      /* 嵌入式拉手：暗槽 + 银色握杆，不做悬浮在面板外的大把手。 */
      const hx=x1-1.42;
      face([V(hx-0.65,fy-0.10,zz+0.69),V(hx+0.65,fy-0.10,zz+0.69),
            V(hx+0.65,fy-0.10,zz+1.19),V(hx-0.65,fy-0.10,zz+1.19)],
           C('#153b3b'),{n:V(0,-1,0),owner:'racks',ex,a:0.90});
      line(V(hx-0.47,fy-0.13,zz+0.93),V(hx+0.47,fy-0.13,zz+0.93),
           C('#b9d3d2'),{w:1.25,a:0.80,owner:'racks',ex});
      /* 面板固定螺钉、运行灯和 PACK 编号铭牌。 */
      screwXZ(x0+0.25,fy-0.11,zt-0.30,'racks',ex,'#b8d8cf');
      screwXZ(x1-0.25,fy-0.11,zt-0.30,'racks',ex,'#b8d8cf');
      face([V(x0+2.15,fy-0.11,zt-0.63),V(x0+3.15,fy-0.11,zt-0.63),
            V(x0+3.15,fy-0.11,zt-0.30),V(x0+2.15,fy-0.11,zt-0.30)],
           C('#d2ddd9'),{n:V(0,-1,0),owner:'racks',ex,a:0.64});
      line(V(x1-0.48,fy-0.13,zz+1.48),V(x1-0.18,fy-0.13,zz+1.48),
           C(k===0?'#f4c95d':'#82f0b6'),{w:1.5,a:0.92,owner:'racks',ex});
    }
    /* 右侧 PACK 的功率插接件与橙色高压极性标识。 */
    [0,1].forEach(q=>{
      const px=cx+w/2-1.15-q*0.62;
      face([V(px,fy-0.14,zz+0.44),V(px+0.38,fy-0.14,zz+0.44),
            V(px+0.38,fy-0.14,zz+0.77),V(px,fy-0.14,zz+0.77)],
           C(q?'#e68a3c':'#202c36'),{n:V(0,-1,0),owner:'racks',ex,a:0.95});
    });
  }
  /* 簇顶 BMU 控制条：独立于第八层 PACK，含小显示屏、拨码与三态灯。 */
  face([V(cx-w/2+0.48,fy-0.08,z0+h-1.02),V(cx+w/2-0.48,fy-0.08,z0+h-1.02),
        V(cx+w/2-0.48,fy-0.08,z0+h-0.22),V(cx-w/2+0.48,fy-0.08,z0+h-0.22)],
       C('#1a2d3b'),{n:V(0,-1,0),owner:'racks',ex,a:0.96,edge:true});
  face([V(cx-w/2+1.0,fy-0.12,z0+h-0.88),V(cx-w/2+3.1,fy-0.12,z0+h-0.88),
        V(cx-w/2+3.1,fy-0.12,z0+h-0.37),V(cx-w/2+1.0,fy-0.12,z0+h-0.37)],
       C('#6bb6c9'),{n:V(0,-1,0),owner:'racks',ex,a:0.82});
  [0,1,2].forEach(q=>line(V(cx+2.3+q*0.65,fy-0.14,z0+h-0.63),V(cx+2.62+q*0.65,fy-0.14,z0+h-0.63),
       C(['#63e6a6','#f4c95d','#df6c63'][q]),{w:1.5,a:0.90,owner:'racks',ex}));
  // 柜体正面立柱 + 踢脚（实物柜体有整体框架，PACK 是塞在框里的）
  [cx-w/2+0.3, cx+w/2-0.3].forEach(px=>
    line(V(px,fy-0.04,pk0-0.2),V(px,fy-0.04,z0+h-0.5),
         C('#152538'),{w:2.2,a:0.75,owner:'racks',ex}));
  face([V(cx-w/2+0.2,fy-0.04,z0+0.2),V(cx+w/2-0.2,fy-0.04,z0+0.2),
        V(cx+w/2-0.2,fy-0.04,z0+0.78),V(cx-w/2+0.2,fy-0.04,z0+0.78)],
       C('#16283c'),{n:V(0,-1,0),owner:'racks',ex,a:0.9,edge:false});
  /* 钢底座：柜体骑在 0.55 高的底架上。缺这一层，10 个柜子读起来就是浮在地面上的。 */
  face([V(cx-w/2-0.4,fy-0.02,z0-0.55),V(cx+w/2+0.4,fy-0.02,z0-0.55),
        V(cx+w/2+0.4,fy-0.02,z0+0.06),V(cx-w/2-0.4,fy-0.02,z0+0.06)],
       C('#243449'),{n:V(0,-1,0),owner:'racks',ex,a:0.92});
  [-1,1].forEach(sx=>
    line(V(cx+sx*(w/2-1.1),fy-0.06,z0-0.55),V(cx+sx*(w/2-1.1),fy-0.06,z0-0.15),
         C('#8fa4bc'),{w:1.6,a:0.45,owner:'racks',ex}));
  /* 簇编号：★ 不要贴在正面 —— 正面被 8 层 PACK 面板铺满，任何贴在 z 21~23 的
     浅色面都会与最上层面板重叠，读成"绿板中间贴了块灰纸"。改画左端面的标条。 */
  line(V(cx-w/2-0.05,cy-2.6,z0+h-2.3),V(cx-w/2-0.05,cy+2.6,z0+h-2.3),
       C('#dbe6f4'),{w:2.2,a:0.5,owner:'racks',ex});
  /* 右侧检修门分缝、加强筋与锁点：默认斜视能看到这一面，不能仍是一块整灰板。 */
  for(let k=0;k<4;k++){
    const zz=z0+1.0+k*5.1;
    line(V(BX1+0.04,BY0+0.5,zz),V(BX1+0.04,BY1-0.5,zz),C('#263b50'),{w:1.0,a:0.66,owner:'racks',ex});
    line(V(BX1+0.06,BY1-1.0,zz+0.5),V(BX1+0.06,BY1-1.0,zz+1.35),C('#b1c1d1'),{w:1.4,a:0.72,owner:'racks',ex});
  }
  [BY0+1.0,BY1-1.0].forEach(yy=>
    line(V(BX1+0.05,yy,z0+0.8),V(BX1+0.05,yy,z0+h-0.8),C('#8298ae'),{w:0.9,a:0.45,owner:'racks',ex}));
  /* 顶盖与四角吊点；前后两根铜排进线沿柜顶进入线槽。 */
  box(cx,cy,z0+h,w+0.6,d+0.6,0.7,C('#3d5470'),{owner:'racks',ex,edge:true,a:0.95});
  [[-1,-1],[1,-1],[1,1],[-1,1]].forEach(([sx,sy])=>
    box(cx+sx*(w/2-0.8),cy+sy*(d/2-0.8),z0+h+0.68,0.75,0.75,0.18,C('#a5b5c5'),{owner:'racks',ex,a:0.85}));
  [-1,1].forEach(sx=>{
    const px=cx+sx*2.6;
    box(px,cy-1.8,z0+h+0.70,1.0,1.1,0.48,C(sx>0?'#c65e42':'#202c38'),{owner:'racks',ex,a:0.95,edge:true});
    line(V(px,cy-1.8,z0+h+1.18),V(px,cy+2.7,z0+h+1.18),C(sx>0?'#b97445':'#293644'),{w:1.8,a:0.82,owner:'racks',ex});
  });
  /* 底架锚栓与拼焊脚座。 */
  [-1,1].forEach(sx=>[-1,1].forEach(sy=>
    screwXZ(cx+sx*(w/2-0.8),cy+sy*(d/2-0.8),z0-0.42,'racks',ex,'#d1d9e2')));
  /* 柜顶消防链路：主管 → 银帽 → 红阀 → 柜内半球喷头（竖直一条，别错位） */
  box(cx,cy,z0+h+0.7,1.7,1.7,1.7,PAL.red,{owner:'fire',ex,edge:true,a:0.95});
  box(cx,cy,z0+h+2.4,0.9,0.9,0.5,C('#b8c6d8'),{owner:'fire',ex,a:0.9});
  (function(){
    const r=0.95, n=8, pts=[];
    for(let i=0;i<n;i++){const t=i/n*Math.PI*2;pts.push(V(cx+Math.cos(t)*r, cy+Math.sin(t)*r, z0+h-1.6));}
    face(pts,C('#ff9a6b'),{n:V(0,0,1),dbl:true,owner:'fire',ex,a:0.9});
  })();
  // 四只脚轮（线，不占面）
  [[-1,-1],[1,-1],[1,1],[-1,1]].forEach(([sx,sy])=>
    line(V(cx+sx*(w/2-1.2),cy+sy*(d/2-1.2),z0-0.5),
         V(cx+sx*(w/2-1.2),cy+sy*(d/2-1.2),z0+0.15),
         C('#2a3b52'),{w:2.6,a:0.85,owner:'racks',ex}));
  hot(V(cx,cy,z0+h*0.55),'racks',14);
}

/* 灭火剂瓶：十边形柱近似圆柱，法线朝外。
   实物（图 2）瓶顶是一串阀件 + 压力表，只画光瓶会像几根红柱子。 */
function bottle(cx,cy,ex){
  const r=1.85,z0=2,h=10.6,n=12,shoulder=z0+h-1.55;
  /* 瓶体、收口瓶肩分面；顶底都有圆弧过渡，不再是平头红柱子。 */
  for(let i=0;i<n;i++){
    const a=i/n*Math.PI*2,b=(i+1)/n*Math.PI*2;
    const p=(rr,aa,zz)=>V(cx+Math.cos(aa)*rr,cy+Math.sin(aa)*rr,zz);
    face([p(r,a,z0+0.35),p(r,b,z0+0.35),p(r,b,shoulder),p(r,a,shoulder)],
         i%3===0?C('#a9252d'):i%3===1?C('#cf3b3e'):C('#bc3035'),{owner:'bottle',ex,a:0.97});
    face([p(r,a,shoulder),p(r,b,shoulder),p(r*0.46,b,z0+h),p(r*0.46,a,z0+h)],
         i%2?C('#b32d33'):C('#d14a49'),{owner:'bottle',ex,a:0.96});
  }
  ringXY(cx,cy,z0+0.38,r,12,C('#6f2027'),'bottle',ex);
  ringXY(cx,cy,z0+0.85,r*1.01,12,C('#df6a67'),'bottle',ex);
  /* 两道不锈钢抱箍 + 铭牌，瓶组才能真正读成被固定的压力容器。 */
  [z0+2.5,z0+7.1].forEach(z=>{
    ringXY(cx,cy,z,r*1.035,12,C('#b8c4cf'),'bottle',ex);
    line(V(cx-r,cy-r-0.06,z),V(cx+r,cy-r-0.06,z),C('#e1e7ed'),{w:1.5,a:0.80,owner:'bottle',ex});
  });
  face([V(cx-0.95,cy-r-0.07,z0+3.6),V(cx+0.95,cy-r-0.07,z0+3.6),
        V(cx+0.95,cy-r-0.07,z0+5.4),V(cx-0.95,cy-r-0.07,z0+5.4)],
       C('#e6e2d8'),{n:V(0,-1,0),owner:'bottle',ex,a:0.86,edge:true});
  for(let k=0;k<3;k++)
    line(V(cx-0.65,cy-r-0.09,z0+4.0+k*0.4),V(cx+0.65,cy-r-0.09,z0+4.0+k*0.4),
         C('#7f3434'),{w:0.75,a:0.65,owner:'bottle',ex});
  line(V(cx-r*0.42,cy-r-0.04,z0+1.0),V(cx-r*0.42,cy-r-0.04,shoulder-0.4),
       C('#ffb0a6'),{w:1.4,a:0.50,owner:'bottle',ex});
  /* 瓶头阀、电磁启动器、手轮与压力表指针。 */
  box(cx,cy,z0+h,1.0,1.0,1.25,C('#a7b2bf'),{owner:'bottle',ex,edge:true,a:0.96});
  box(cx+0.75,cy,z0+h+0.25,0.62,0.85,0.85,C('#343f4c'),{owner:'bottle',ex,edge:true,a:0.95});
  ringXY(cx,cy,z0+h+1.30,0.92,10,C('#c8d2dc'),'bottle',ex);
  line(V(cx-0.85,cy,z0+h+1.30),V(cx+0.85,cy,z0+h+1.30),C('#c8d5e6'),{w:1.2,a:0.78,owner:'bottle',ex});
  const gy=cy-r-0.12,gz=z0+h-0.85,gr=0.72,gp=[];
  for(let i=0;i<12;i++){const a=i/12*Math.PI*2;gp.push(V(cx+Math.cos(a)*gr,gy,gz+Math.sin(a)*gr));}
  face(gp,C('#e7edf3'),{n:V(0,-1,0),dbl:true,owner:'bottle',ex,a:0.96});
  ringXZ(cx,gy,gz,gr,12,C('#6e7b88'),'bottle',ex);
  line(V(cx,gy-0.02,gz),V(cx+0.34,gy-0.02,gz+0.35),C('#a52b30'),{w:1.0,a:0.95,owner:'bottle',ex});
}

/* 瓶组 + 汇流集管 + 瓶架：图 2 里是一排瓶用红色型钢架固定，
   瓶口汇到同一根集管再引向释放主管。 */
function bottleBank(cx,cy,ex){
  const xs=[cx-6.9,cx-2.3,cx+2.3,cx+6.9];
  xs.forEach(x=>bottle(x,cy,ex));
  // 汇流集管：横向铜管 + 每瓶金属软管，不用发光效果夸大管径
  line(V(xs[0],cy,13.95),V(xs[3],cy,13.95),C('#c9755e'),{w:2.2,a:0.92,owner:'bottle',ex});
  xs.forEach(x=>{
    line(V(x,cy,13.25),V(x,cy-0.7,13.65),C('#7e8b99'),{w:1.25,a:0.92,owner:'bottle',ex});
    line(V(x,cy-0.7,13.65),V(x,cy-0.7,13.95),C('#aab5c0'),{w:1.25,a:0.92,owner:'bottle',ex});
    line(V(x,cy-0.7,13.95),V(x,cy,13.95),C('#c9755e'),{w:1.5,a:0.90,owner:'bottle',ex});
  });
  // 释放主管：从集管末端引向电气区
  line(V(xs[3],cy,13.95),V(xs[3]+4.6,cy,13.95),PAL.fire,{w:2.6,a:0.85,owner:'bottle',ex});
  // 瓶架：四根立杆 + 上下横梁（红色型钢）
  [cx-8.2,cx+8.2].forEach(px=>{
    [cy-2.9,cy+2.9].forEach(py=>
      line(V(px,py,1.9),V(px,py,14.4),C('#7a2a2a'),{w:2.2,a:0.7,owner:'bottle',ex}));
  });
  [1.95,4.5,9.1,14.3].forEach(z=>{
    [cy-2.9,cy+2.9].forEach(py=>
      line(V(cx-8.2,py,z),V(cx+8.2,py,z),C(z===4.5||z===9.1?'#a8b5c2':'#7a2a2a'),{w:z===4.5||z===9.1?1.4:1.8,a:0.72,owner:'bottle',ex}));
  });
  [cx-8.2,cx+8.2].forEach(px=>[4.5,9.1].forEach(z=>
    screwXZ(px,cy-2.94,z,'bottle',ex,'#e2e8ee')));
  // 底盘托盘
  face([V(cx-9.0,cy-3.0,1.92),V(cx+9.0,cy-3.0,1.92),
        V(cx+9.0,cy+3.0,1.92),V(cx-9.0,cy+3.0,1.92)],
       C('#4a1f1f'),{n:V(0,0,1),dbl:true,owner:'bottle',ex,a:0.85});
}

function buildCabinet(){
  for(let g=-100;g<=100;g+=20){
    line(V(g,-80,-0.02),V(g,80,-0.02),C('#203553'),{w:1,a:0.5});
    line(V(-100,g,-0.02),V(100,g,-0.02),C('#203553'),{w:1,a:0.5});
  }
  shadow(0,0,72);
  plate(0,0,CW+10,CD+10,PAL.shell,{a:0.12,owner:'shell'});

  /* --- 舱体：底座 / 后壁 / 顶板 / 前壁剖开 / 四角立柱 --- */
  box(0,0,0,CW,CD,1.8,C('#9fb3cc'),{owner:'shell',edge:true,a:0.9});
  for(let x=-HX+2;x<HX;x+=4)
    line(V(x,-HY-0.06,0.35),V(x,-HY-0.06,1.55),C('#6d829e'),{w:1.2,a:0.8,owner:'shell'});
  /* 底座叉车槽：集装箱是叉车插进去搬的，槽口两个矩形凹口是最好认的特征。
     只画正面两条凹槽轮廓（1.8 m 高的底座上，槽在中间偏下）。 */
  [[-36,-16],[16,36]].forEach(([x1,x2])=>{
    face([V(x1,-HY-0.07,0.42),V(x2,-HY-0.07,0.42),
          V(x2,-HY-0.07,1.42),V(x1,-HY-0.07,1.42)],
         C('#2a3b52'),{n:V(0,-1,0),owner:'shell',a:0.55});
  });
  [[-HX,-HY],[HX,-HY],[HX,HY],[-HX,HY]].forEach(([x,y])=>{
    box(x,y,1.8,2.0,2.0,CH-1.8,C('#aebfd4'),{owner:'shell',edge:true,a:0.88});
    /* 集装箱角件：顶底两层独立铸钢块 + 长圆吊装孔。 */
    [0.25,CH-0.7].forEach(z=>{
      box(x,y,z,2.35,2.35,0.85,C('#879db5'),{owner:'shell',edge:true,a:0.94});
      face([V(x-0.62,y-1.20,z+0.20),V(x+0.62,y-1.20,z+0.20),
            V(x+0.62,y-1.20,z+0.55),V(x-0.62,y-1.20,z+0.55)],
           C('#26384c'),{n:V(0,-1,0),owner:'shell',a:0.82});
    });
  });
  /* 底梁与顶梁的拼板缝、铆钉列。 */
  for(let x=-HX+4;x<HX-2;x+=4){
    screwXZ(x,-HY-1.20,0.95,'shell',null,'#c6d2df');
    screwXZ(x,-HY-0.12,CH-0.45,'shell',null,'#d3dde7');
  }

  // 后壁（内墙，浅灰）+ 内侧波纹：实物壁板是压型钢板，竖向波纹在斜视角下
  // 是判断"这是集装箱舱"和"这是白色方盒"的分水岭。
  face([V(-HX,HY,1.8),V(HX,HY,1.8),V(HX,HY,CH),V(-HX,HY,CH)],
       C('#b9c9dd'),{n:V(0,-1,0),dbl:true,owner:'shell',ex:EX.shell,a:0.52,edge:true});
  for(let x=-HX+3;x<HX-2;x+=3){
    line(V(x,HY-0.06,1.9),V(x,HY-0.06,CH-0.3),C('#8ba2bf'),{w:0.8,a:0.34,owner:'shell',ex:EX.shell});
    line(V(x+0.34,HY-0.08,1.9),V(x+0.34,HY-0.08,CH-0.3),C('#d5e0eb'),{w:0.7,a:0.32,owner:'shell',ex:EX.shell});
    [3.0,10.0,17.0,24.0,28.5].forEach(z=>
      screwXZ(x,HY-0.10,z,'shell',EX.shell,'#647e99'));
  }
  [7.4,14.8,22.2].forEach(z=>
    line(V(-HX+1,HY-0.09,z),V(HX-1,HY-0.09,z),C('#9eb2c8'),{w:0.8,a:0.32,owner:'shell',ex:EX.shell}));
  /* 后壁不是一堵空墙：沿舱长一道梯式电缆桥架 + 两盏防爆照明灯。
     这一层最便宜（几乎全是线），但"装了机"和"空房间"的差别就靠它。 */
  line(V(-HX+3,HY-1.1,21.4),V(HX-3,HY-1.1,21.4),C('#6f86a6'),{w:2.4,a:0.5,owner:'shell',ex:EX.shell});
  line(V(-HX+3,HY-1.1,22.5),V(HX-3,HY-1.1,22.5),C('#6f86a6'),{w:1.1,a:0.35,owner:'shell',ex:EX.shell});
  for(let x=-HX+4;x<HX-3;x+=4)
    line(V(x,HY-1.1,21.4),V(x,HY-1.1,22.5),C('#8ba2bf'),{w:0.9,a:0.3,owner:'shell',ex:EX.shell});
  [-40,0].forEach(x=>{
    line(V(x,0,CH),V(x,0,CH-1.3),C('#8fa4bc'),{w:1.4,a:0.55,owner:'shell'});
    box(x,0,CH-1.9,7,1.6,0.6,C('#e8eef6'),{owner:'shell',edge:true,a:0.9});
    /* ★ sprite 的 r 是**世界单位**（绘制时乘 px/单位），不是像素。给 9 就是直径 18 单位的
       大光斑，正视图上直接变成两团灰雾压在舱顶上。灯的光晕真实尺度约 1.5 单位。 */
    sprite(V(x,0,CH-2.3),1.8,C('#cfe4ff'),0.12);
  });
  // 前壁只画框线与立柱 —— 剖视，保证内部可见
  const fc=[V(-HX,-HY,1.8),V(HX,-HY,1.8),V(HX,-HY,CH),V(-HX,-HY,CH)];
  for(let i=0;i<4;i++) line(fc[i],fc[(i+1)%4],PAL.shell,{w:2,a:0.85,owner:'shell',frame:true});
  [-HX+22,0,HX-22].forEach(x=>
    line(V(x,-HY,1.8),V(x,-HY,CH),C('#8ba2bf'),{w:1.3,a:0.55,owner:'shell'}));
  // 波纹顶板：按图 1 的剖视方式，前半（y<0）切开，只留后半；可整块上掀
  for(let x=-HX;x<HX-1;x+=3){
    face([V(x,0,CH),V(x+2.7,0,CH),V(x+2.7,HY,CH),V(x,HY,CH)],
         C('#d6e2f0'),{n:V(0,0,1),owner:'roof',ex:EX.roof,a:0.66,edge:true});
  }
  line(V(-HX,0,CH),V(HX,0,CH),C('#9fb6d2'),{w:1.6,a:0.85,owner:'roof',ex:EX.roof});
  // 顶板纵向压筋：集装箱顶是整张波纹板 + 几道纵向压条，横平竖直才像钢顶
  [HY*0.34,HY*0.70].forEach(y=>{
    line(V(-HX+0.5,y,CH+0.03),V(HX-0.5,y,CH+0.03),C('#a9bdd6'),{w:1.3,a:0.6,owner:'roof',ex:EX.roof});
    for(let x=-HX+3;x<HX-2;x+=6)
      line(V(x-0.22,y,CH+0.08),V(x+0.22,y,CH+0.08),C('#647d96'),{w:0.9,a:0.65,owner:'roof',ex:EX.roof});
  });
  /* 顶板檩条：★ 只画剩下那半边屋顶（y>0）。前半已剖开，把檩条画过去就是几根悬空横梁。
     有这几道，顶板才读成"钢顶"而不是一张玻璃。 */
  for(let i=1;i<=4;i++){
    const yy=HY*i/5;
    line(V(-HX+0.6,yy,CH-0.9),V(HX-0.6,yy,CH-0.9),C('#8fa4bc'),{w:1.5,a:0.5,owner:'roof',ex:EX.roof});
  }
  // 剖开处留一道檐口压条，读成"顶板有厚度"（否则顶是零厚度的一张纸）
  line(V(-HX,0,CH-0.9),V(HX,0,CH-0.9),C('#a9bdd6'),{w:1.8,a:0.65,owner:'roof',ex:EX.roof});
  // 右端门（半透明）+ 门框
  face([V(HX,-HY,1.8),V(HX,HY,1.8),V(HX,HY,CH),V(HX,-HY,CH)],
       C('#c9d9ea'),{n:V(1,0,0),dbl:true,owner:'door',ex:EX.door,a:0.09,edge:true});
  line(V(HX+0.02,-HY+1,1.8),V(HX+0.02,-HY+1,CH),C('#9db2cd'),{w:1.2,a:0.8,owner:'door',ex:EX.door});
  line(V(HX+0.02,HY-1,1.8),V(HX+0.02,HY-1,CH),C('#9db2cd'),{w:1.2,a:0.8,owner:'door',ex:EX.door});
  /* 端门是双开检修门：中缝 / 三副铰链 / 两只立式把手 / 顶部横框。
     门在这个尺寸只占几十像素，全靠这几道线读成"能开"的门。 */
  line(V(HX+0.06,0,1.9),V(HX+0.06,0,CH-0.2),C('#8fa4bc'),{w:1.6,a:0.85,owner:'door',ex:EX.door});
  line(V(HX+0.05,-HY+1,CH-0.25),V(HX+0.05,HY-1,CH-0.25),C('#8fa4bc'),{w:1.2,a:0.6,owner:'door',ex:EX.door});
  [-HY+1.4, HY-1.4].forEach(py=>
    [2.6,11.0,19.4].forEach(pz=>
      line(V(HX+0.07,py,pz),V(HX+0.07,py+1.5,pz),C('#7d95b2'),{w:1.2,a:0.55,owner:'door',ex:EX.door})));
  [-3.4, 3.4].forEach(py=>
    line(V(HX+0.09,py,7.6),V(HX+0.09,py,10.4),C('#cfe0f2'),{w:2.2,a:0.8,owner:'door',ex:EX.door}));
  // 门口两级踏步（检修门比地坪高 1.8 m，实物必须带踏步）
  box(HX+3.4,0,0,4.6,9,0.85,C('#4a5f79'),{owner:'shell',edge:true,a:0.9});
  box(HX+1.6,0,0.85,1.8,9,0.85,C('#57708c'),{owner:'shell',edge:true,a:0.9});
  line(V(HX+5.7,-3.6,0.87),V(HX+5.7,3.6,0.87),C('#d7e3f2'),{w:1.2,a:0.55,owner:'shell'});
  // 舱内过道
  face([V(-HX+2,-4,1.82),V(HX-2,-4,1.82),V(HX-2,4,1.82),V(-HX+2,4,1.82)],
       C('#8ea6c2'),{n:V(0,0,1),dbl:true,owner:'shell',a:0.18});
  /* 地面分区：电池舱偏冷灰、电气舱偏暖灰，中间留过道。实物是铺钢盖板，
     一块纯色地板会让整舱看着"空的"，分区 + 盖板缝就把地面撑起来了。 */
  face([V(-HX+2,-HY+2,1.86),V(-10,-HY+2,1.86),V(-10,HY-2,1.86),V(-HX+2,HY-2,1.86)],
       C('#7d93ad'),{n:V(0,0,1),dbl:true,owner:'shell',a:0.20});
  face([V(10,-HY+2,1.86),V(HX-2,-HY+2,1.86),V(HX-2,HY-2,1.86),V(10,HY-2,1.86)],
       C('#8a93a0'),{n:V(0,0,1),dbl:true,owner:'shell',a:0.20});
  // 电缆沟盖板：两条沿舱长方向，每 6 单位一道盖板缝
  [-4.6,4.6].forEach(yy=>{
    line(V(-HX+3,yy,1.90),V(HX-3,yy,1.90),C('#41576f'),{w:3.6,a:0.42,owner:'shell'});
    for(let gx=-HX+6;gx<HX-4;gx+=6)
      line(V(gx,yy-0.9,1.92),V(gx,yy+0.9,1.92),C('#5f7793'),{w:1.1,a:0.35,owner:'shell'});
  });
  // 过道两侧黄色安全线：舱内唯一能在地面读出"通道边界"的东西
  [-3.1,3.1].forEach(yy=>
    line(V(-HX+3,yy,1.94),V(HX-3,yy,1.94),C('#ffd97a'),{w:1.6,a:0.5,owner:'shell'}));

  /* --- 电池簇阵列：5 列 × 2 排 --- */
  const rackX=[-49,-34,-19,-4,11];
  rackX.forEach((x,i)=>{
    [-9.5,9.5].forEach((y,j)=>{
      batteryRack(x,y,V(-0.28-i*0.15, j?0.30:-0.30, 0.04));
    });
  });

  /* --- 顶部红色消防主管 + PACK 级喷头 ---
     ★ 管径按实物的物理比例定，别按"想让红色更醒目"定：舱长 120 单位对应约 20 m，
     主管是 DN50（0.06 m）⇒ 约 0.35 单位。原来画 4.2 宽再叠 glow，读成一根发光红梁，
     整个顶部被压死，反而抢掉设备。管道靠颜色和路径被认出来，不靠粗细。 */
  const fz=25.0;   // 贴电池簇顶盖（顶盖 z=24.7）
  [-9.5,9.5].forEach(y=>{
    line(V(-54,y,fz),V(30,y,fz),PAL.fire,{w:2.0,a:0.92,owner:'fire',ex:EX.fire});
    // 管卡：每 10 单位一副（线，不占面）—— 一根长管 vs 一段固定在支架上的管
    for(let gx=-50;gx<=26;gx+=10)
      line(V(gx,y,fz-1.0),V(gx,y,fz+1.0),C('#ffb3a8'),{w:1.2,a:0.5,owner:'fire',ex:EX.fire});
    // 末端管帽
    line(V(30,y,fz-0.85),V(30,y,fz+0.85),C('#ffb3a8'),{w:1.5,a:0.65,owner:'fire',ex:EX.fire});
  });
  line(V(30,-9.5,fz),V(30,9.5,fz),PAL.fire,{w:2.4,a:0.85,owner:'fire',ex:EX.fire});
  rackX.forEach(x=>{
    [-9.5,9.5].forEach(y=>{
      line(V(x,y,fz),V(x,y,24.5),C('#ff7a6b'),{w:1.0,a:0.85,owner:'fire',ex:EX.fire});
      face([V(x-0.7,y-0.7,24.35),V(x+0.7,y-0.7,24.35),
            V(x+0.7,y+0.7,24.35),V(x-0.7,y+0.7,24.35)],
           C('#ff9a6b'),{n:V(0,0,1),dbl:true,owner:'fire',ex:EX.fire,a:0.95});
    });
  });
  hot(V(-12,-9.5,fz),'fire',16);

  /* --- 舱顶探测器组：感烟 / 感温都是吸顶圆盘，画成方块会像插座 --- */
  [[-40,4],[-14,10],[10,4],[26,10]].forEach(([x,y])=>{
    const r=1.45,n=12,z=28.1,pts=[];
    for(let i=0;i<n;i++){
      const a=i/n*Math.PI*2,b=(i+1)/n*Math.PI*2;
      pts.push(V(x+Math.cos(a)*r,y+Math.sin(a)*r,z));
      face([V(x+Math.cos(a)*r,y+Math.sin(a)*r,z),V(x+Math.cos(b)*r,y+Math.sin(b)*r,z),
            V(x+Math.cos(b)*r,y+Math.sin(b)*r,z+0.72),V(x+Math.cos(a)*r,y+Math.sin(a)*r,z+0.72)],
           i%2?C('#c8d2dc'):C('#e0e6eb'),{owner:'det',ex:EX.det,a:0.96});
    }
    face(pts,C('#657a8e'),{n:V(0,0,1),dbl:true,owner:'det',ex:EX.det,a:0.95});
    ringXY(x,y,z-0.03,r*0.76,12,C('#2c4154'),'det',EX.det);
    for(let q=0;q<8;q++){
      const a=q/8*Math.PI*2;
      line(V(x+Math.cos(a)*0.82,y+Math.sin(a)*0.82,z-0.05),
           V(x+Math.cos(a)*1.18,y+Math.sin(a)*1.18,z-0.05),C('#273b4d'),{w:1.0,a:0.80,owner:'det',ex:EX.det});
    }
    sprite(V(x,y,z-0.32),0.85,C('#ff6b6b'),0.28);
  });
  /* 可燃气体探测器：贴后壁下部 —— 比空气重的气体沉积在低处，装低本身就是信息 */
  box(8,HY-0.9,5.4,3.0,1.6,2.4,PAL.white,{owner:'det',ex:EX.det,edge:true,a:0.95});
  face([V(6.8,HY-1.72,6.2),V(9.2,HY-1.72,6.2),V(9.2,HY-1.72,7.4),V(6.8,HY-1.72,7.4)],
       C('#20364f'),{n:V(0,-1,0),owner:'det',ex:EX.det,a:0.9});
  sprite(V(8,HY-1.85,6.8),2.2,C('#ffb547'),0.15);
  /* 舱级全淹没喷头：过道上方两个。与柜顶的 PACK 级喷头是两个层级，
     图 3 把「舱级全淹没」和「PACK 级抑制」分开标注，模型里也分开画。 */
  [-30, 6].forEach(x=>{
    const r=1.5, pts=[];
    for(let i=0;i<8;i++){const t=i/8*Math.PI*2;pts.push(V(x+Math.cos(t)*r, Math.sin(t)*r, CH-0.6));}
    face(pts,C('#ffb08a'),{n:V(0,0,1),dbl:true,owner:'fire',ex:EX.fire,a:0.85});
    line(V(x,0,CH),V(x,0,CH-0.6),PAL.fire,{w:1.6,a:0.8,owner:'fire',ex:EX.fire});
  });
  hot(V(-14,10,28.8),'det',14);

  /* --- 电气与控制区（右端靠后壁） --- */
  /* 三面柜都补「门缝 / 把手 / 指示灯 / 柜脚」——实物照片里最先认出是柜子的
     就是这几道线；只画纯色盒子，缩到这个尺度会糊成三个色块。 */
  // PCS 变流器
  box(22,9,2,9,10,19,C('#39485e'),{owner:'pcs',ex:EX.elec,edge:true,a:0.96});
  // 顶部风扇模块 + 圆形格栅（PCS 的功率模块靠它散热）
  box(22,9,21,8,9,1.6,C('#2f3d51'),{owner:'pcs',ex:EX.elec,edge:true,a:0.95});
  (function(){
    const r=2.4, zz=22.7, pts=[];
    for(let i=0;i<12;i++){const t=i/12*Math.PI*2;pts.push(V(22+Math.cos(t)*r, 9+Math.sin(t)*r, zz));}
    face(pts,C('#5f7793'),{n:V(0,0,1),dbl:true,owner:'pcs',ex:EX.elec,a:0.9,edge:true});
  })();
  for(let k=0;k<5;k++)
    line(V(18.1,4.2,5+k*2.9),V(18.1,13.8,5+k*2.9),C('#7e94b0'),{w:1,a:0.7,owner:'pcs',ex:EX.elec});
  // PCS 前脸：触摸屏 + 三色指示灯 + 门缝 + 把手 + 底部进出线
  face([V(19.4,3.93,12.6),V(23.4,3.93,12.6),V(23.4,3.93,17.2),V(19.4,3.93,17.2)],
       C('#9fd2f5'),{n:V(0,-1,0),owner:'pcs',ex:EX.elec,edge:true,a:0.55});
  [[C('#4ade80'),25.0],[C('#fbbf24'),25.9],[C('#ef4444'),26.8]].forEach(([cc,xx])=>
    face([V(xx,3.92,18.4),V(xx+0.7,3.92,18.4),V(xx+0.7,3.92,19.1),V(xx,3.92,19.1)],
         cc,{n:V(0,-1,0),owner:'pcs',ex:EX.elec,a:0.9}));
  line(V(22,3.94,3.0),V(22,3.94,20.6),C('#1a2634'),{w:1.2,a:0.7,owner:'pcs',ex:EX.elec});
  line(V(23.2,3.98,9.0),V(23.2,3.98,11.6),C('#cfe0f2'),{w:1.6,a:0.7,owner:'pcs',ex:EX.elec});
  [-1,1].forEach(sx=>line(V(22+sx*3.6,3.96,2.1),V(22+sx*3.6,3.96,4.4),C('#0d1724'),{w:2.6,a:0.7,owner:'pcs',ex:EX.elec}));
  doorHardware(17.7,26.3,3.86,2.5,20.8,'pcs',EX.elec);
  /* 下部功率模块抽匣：独立面板、散热指缝与固定螺钉。 */
  for(let m=0;m<4;m++){
    const z=4.8+m*1.75;
    face([V(18.5,3.84,z),V(22.0,3.84,z),V(22.0,3.84,z+1.38),V(18.5,3.84,z+1.38)],
         C(m%2?'#2b394b':'#303f52'),{n:V(0,-1,0),owner:'pcs',ex:EX.elec,a:0.96,edge:true});
    for(let q=0;q<5;q++)
      line(V(18.9+q*0.53,3.81,z+0.35),V(18.9+q*0.53,3.81,z+1.05),C('#101c29'),{w:0.9,a:0.82,owner:'pcs',ex:EX.elec});
    screwXZ(21.65,3.80,z+0.68,'pcs',EX.elec);
  }
  /* 底部进出线格兰头与保护接地标识。 */
  [-2.5,-1.25,0,1.25,2.5].forEach(dx=>
    box(22+dx,5.0,1.95,0.62,0.8,0.48,C('#202c38'),{owner:'pcs',ex:EX.elec,a:0.95}));
  fanYZ(26.56,9,15.2,2.55,'pcs',EX.elec);
  hot(V(22,9,13),'pcs',15);
  // 控制柜（白色，带显示屏）
  box(34,9,2,15,10,20,PAL.white,{owner:'control',ex:EX.elec,edge:true,a:0.96});
  face([V(29,3.9,15.5),V(36,3.9,15.5),V(36,3.9,19.5),V(29,3.9,19.5)],
       C('#1d3d63'),{n:V(0,-1,0),owner:'control',ex:EX.elec,edge:true,a:0.95});
  line(V(38.5,3.9,4),V(38.5,3.9,21),C('#9fb0c6'),{w:1,a:0.8,owner:'control',ex:EX.elec});
  // 控制柜门缝（上下两扇）+ 双把手 + 运行/告警灯
  line(V(27.4,3.88,13.2),V(40.6,3.88,13.2),C('#8fa4bc'),{w:1.2,a:0.75,owner:'control',ex:EX.elec});
  line(V(37.2,3.86,3.0),V(37.2,3.86,20.8),C('#8fa4bc'),{w:1.2,a:0.75,owner:'control',ex:EX.elec});
  [[38.0,10.4],[38.0,16.4]].forEach(([xx,zz])=>
    line(V(xx,3.84,zz),V(xx,3.84,zz+1.8),C('#5c7696'),{w:2.0,a:0.8,owner:'control',ex:EX.elec}));
  [[C('#4ade80'),27.6],[C('#fbbf24'),28.6]].forEach(([cc,xx])=>
    face([V(xx,3.86,20.2),V(xx+0.62,3.86,20.2),V(xx+0.62,3.86,20.85),V(xx,3.86,20.85)],
         cc,{n:V(0,-1,0),owner:'control',ex:EX.elec,a:0.9}));
  [[-1,-1],[1,-1],[1,1],[-1,1]].forEach(([sx,sy])=>
    line(V(34+sx*6.6,9+sy*4.2,2.0),V(34+sx*6.6,9+sy*4.2,3.1),C('#6d829e'),{w:2.4,a:0.7,owner:'control',ex:EX.elec}));
  doorHardware(26.8,41.2,3.82,2.6,21.4,'control',EX.elec);
  /* HMI 内部的运行曲线与状态栏，只画界面结构，不写演示数值。 */
  for(let q=0;q<3;q++)
    line(V(29.5,3.83,16.2+q*0.8),V(35.5,3.83,16.2+q*0.8),C('#5b88a7'),{w:0.75,a:0.70,owner:'control',ex:EX.elec});
  line(V(29.6,3.80,16.0),V(31.0,3.80,17.1),C('#75d7b0'),{w:1.0,a:0.85,owner:'control',ex:EX.elec});
  line(V(31.0,3.80,17.1),V(32.4,3.80,16.6),C('#75d7b0'),{w:1.0,a:0.85,owner:'control',ex:EX.elec});
  line(V(32.4,3.80,16.6),V(35.2,3.80,18.2),C('#75d7b0'),{w:1.0,a:0.85,owner:'control',ex:EX.elec});
  /* 急停、选择开关与下部检修仓通风孔。 */
  [[30.0,'#d84b4b'],[32.0,'#3c4c5d'],[34.0,'#3c4c5d']].forEach(([x,c])=>{
    face([V(x-0.48,3.78,13.8),V(x+0.48,3.78,13.8),V(x+0.48,3.78,14.75),V(x-0.48,3.78,14.75)],
         C(c),{n:V(0,-1,0),owner:'control',ex:EX.elec,a:0.95,edge:true});
  });
  for(let q=0;q<7;q++)
    line(V(29.0+q*1.25,3.80,4.4),V(29.0+q*1.25,3.80,7.4),C('#667c92'),{w:1.0,a:0.70,owner:'control',ex:EX.elec});
  for(let z=5;z<20;z+=5)
    line(V(41.54,4.8,z),V(41.54,13.2,z),C('#8fa3b8'),{w:0.9,a:0.55,owner:'control',ex:EX.elec});
  hot(V(34,9,14),'control',16);
  // 汇流柜
  box(50,9,2,11,10,16,PAL.shell,{owner:'buscab',ex:EX.elec,edge:true,a:0.95});
  /* ★ 柜体正面在 y=4.0（cy=9, d=10）。任何 y>4.0 的装饰面都落在柜体"里面"，
     会被正面整片盖住 —— 观察窗原来画在 4.04、母排 4.02、门缝 4.02，三样全部不可见。
     朝前（相机方向）是 y 变小，所以一律取 3.9~3.96。 */
  for(let k=0;k<3;k++)
    line(V(45.2,3.96,6+k*4),V(54.8,3.96,6+k*4),C('#8ba0ba'),{w:1,a:0.7,owner:'buscab',ex:EX.elec});
  // 观察窗 + 窗内母排：铜排贴在柜门外会读成一条黄贴纸，必须画在窗里
  face([V(45.6,3.94,8.2),V(49.2,3.94,8.2),V(49.2,3.94,12.4),V(45.6,3.94,12.4)],
       C('#16283c'),{n:V(0,-1,0),owner:'buscab',ex:EX.elec,edge:true,a:0.72});
  [8.9,10.0,11.1].forEach(zz=>
    line(V(46.0,3.92,zz),V(48.8,3.92,zz),C('#c08b4e'),{w:1.8,a:0.8,owner:'buscab',ex:EX.elec}));
  line(V(52.0,3.92,3.2),V(52.0,3.92,15.0),C('#7e94b0'),{w:1.2,a:0.75,owner:'buscab',ex:EX.elec});
  line(V(52.8,3.90,8.6),V(52.8,3.90,10.6),C('#cfe0f2'),{w:1.8,a:0.75,owner:'buscab',ex:EX.elec});
  doorHardware(44.8,55.2,3.84,2.6,17.5,'buscab',EX.elec);
  /* 观察窗内的三相铜排、绝缘子与透明压板边框。 */
  [8.9,10.0,11.1].forEach(zz=>{
    [46.25,48.55].forEach(xx=>
      face([V(xx-0.18,3.88,zz-0.22),V(xx+0.18,3.88,zz-0.22),
            V(xx+0.18,3.88,zz+0.22),V(xx-0.18,3.88,zz+0.22)],
           C('#d8d2bf'),{n:V(0,-1,0),owner:'buscab',ex:EX.elec,a:0.90}));
  });
  for(let q=0;q<6;q++)
    line(V(45.6+q*1.5,3.83,4.0),V(45.6+q*1.5,3.83,6.5),C('#71869d'),{w:0.9,a:0.68,owner:'buscab',ex:EX.elec});
  hot(V(50,9,11),'buscab',15);
  // 火灾报警 / 气体灭火控制器一体机（后壁壁挂）
  box(55,HY-1.2,14,7,1.8,9,PAL.white,{owner:'panel',ex:EX.elec,edge:true,a:0.95});
  face([V(52.2,HY-2.2,18.2),V(57.8,HY-2.2,18.2),V(57.8,HY-2.2,21.4),V(52.2,HY-2.2,21.4)],
       C('#20364f'),{n:V(0,-1,0),owner:'panel',ex:EX.elec,a:0.95});
  for(let q=0;q<3;q++)
    line(V(52.7,HY-2.24,18.7+q*0.72),V(57.2,HY-2.24,18.7+q*0.72),C('#6f9bb4'),{w:0.75,a:0.70,owner:'panel',ex:EX.elec});
  [['#62daa1',52.8],['#f1c40f',54.0],['#d95454',55.2]].forEach(([c,x])=>
    line(V(x,HY-2.25,16.8),V(x+0.55,HY-2.25,16.8),C(c),{w:1.6,a:0.92,owner:'panel',ex:EX.elec}));
  doorHardware(51.7,58.3,HY-2.18,14.4,22.6,'panel',EX.elec);
  hot(V(55,HY-2.5,18),'panel',14);

  /* --- 灭火剂瓶组（右端靠前，醒目）：4 瓶 + 汇流集管 + 型钢瓶架 --- */
  bottleBank(42,-11,EX.bottle);
  /* 集管末端上引到主管同一高度再回接 —— 三段都走 z=25 水平面，
     别用"斜线飞过去"：斜管横跨舱体会读成一根乱穿的红梁。 */
  line(V(42,-11,13.95),V(42,-11,25.0),PAL.fire,{w:2.4,a:0.8,owner:'bottle',ex:EX.bottle});
  line(V(42,-11,25.0),V(30,-11,25.0),PAL.fire,{w:2.4,a:0.8,owner:'bottle',ex:EX.bottle});
  line(V(30,-11,25.0),V(30,-9.5,25.0),PAL.fire,{w:2.2,a:0.8,owner:'bottle',ex:EX.bottle});
  hot(V(42,-11,9),'bottle',17);

  /* --- 空调散热 / 防爆风机 / 电动百叶 / 泄压窗 --- */
  // 左端墙半透明板
  face([V(-HX,-HY,1.8),V(-HX,-HY,CH),V(-HX,HY,CH),V(-HX,HY,1.8)],
       C('#c9d9ea'),{n:V(-1,0,0),dbl:true,owner:'hvac',ex:EX.hvac,a:0.20,edge:true});
  // 两扇电动进风百叶
  [-8,6].forEach(y=>{
    const z0=8,z1=18,x=-HX-0.08;
    face([V(x,y-5,z0),V(x,y-5,z1),V(x,y+5,z1),V(x,y+5,z0)],
         C('#8fa8c2'),{n:V(-1,0,0),dbl:true,owner:'hvac',ex:EX.hvac,a:0.85,edge:true});
    for(let k=1;k<7;k++)
      line(V(x-0.02,y-5,z0+k*(z1-z0)/7),V(x-0.02,y+5,z0+k*(z1-z0)/7),
           C('#d7e3f2'),{w:1.1,a:0.8,owner:'hvac',ex:EX.hvac});
  });
  // 防爆壁式轴流风机：方形安装板、圆形防护网、六片弯叶与中心轮毂
  const fx=30,fz0=12,fr=4.4;
  face([V(fx-fr-0.7,HY-0.10,fz0-fr-0.7),V(fx+fr+0.7,HY-0.10,fz0-fr-0.7),
        V(fx+fr+0.7,HY-0.10,fz0+fr+0.7),V(fx-fr-0.7,HY-0.10,fz0+fr+0.7)],
       C('#9aabc0'),{n:V(0,-1,0),dbl:true,owner:'hvac',ex:EX.hvac,a:0.90,edge:true});
  fanXZ(fx,HY-0.18,fz0,fr,'hvac',EX.hvac);
  [[-1,-1],[1,-1],[1,1],[-1,1]].forEach(([sx,sz])=>
    screwXZ(fx+sx*(fr+0.35),HY-0.22,fz0+sz*(fr+0.35),'hvac',EX.hvac));
  // 泄压窗
  face([V(8,HY-0.14,20),V(16,HY-0.14,20),V(16,HY-0.14,25),V(8,HY-0.14,25)],
       C('#7d97b8'),{n:V(0,-1,0),dbl:true,owner:'hvac',ex:EX.hvac,a:0.75,edge:true});
  /* 舱顶空调机组：★ 落在剩下那半边屋顶上（y=6，覆盖 y 0~12）。原来放在 y=0，
     有一半悬在剖开的前半顶上，斜视时读成"飘着的大白盒"。白盒也要有底座和风扇才算设备。 */
  box(20,6,CH+0.30,17,13,0.70,C('#7d95b2'),{owner:'hvac',ex:EX.hvac,edge:true,a:0.90});
  box(20,6,CH+1.00,16,12,3.00,C('#c3cfdd'),{owner:'hvac',ex:EX.hvac,edge:true,a:0.94});
  [-3.5,3.5].forEach(dx=>{
    const r=2.5,zz=CH+4.05;
    fanXY(20+dx,6,zz,r,'hvac',EX.hvac);
    /* 风扇护网十字筋与四颗安装螺钉。 */
    line(V(20+dx-r,6,zz+0.07),V(20+dx+r,6,zz+0.07),C('#c7d2dd'),{w:0.8,a:0.60,owner:'hvac',ex:EX.hvac});
    line(V(20+dx,6-r,zz+0.07),V(20+dx,6+r,zz+0.07),C('#c7d2dd'),{w:0.8,a:0.60,owner:'hvac',ex:EX.hvac});
  });
  /* 机组检修盖板、吊装耳与制冷管路。 */
  [14,20,26].forEach(x=>line(V(x,0.2,CH+1.1),V(x,11.8,CH+1.1),C('#91a5b9'),{w:0.9,a:0.55,owner:'hvac',ex:EX.hvac}));
  [13,27].forEach(x=>[1,11].forEach(y=>
    box(x,y,CH+4.02,0.7,1.2,0.35,C('#899eb3'),{owner:'hvac',ex:EX.hvac,a:0.88})));
  line(V(28.2,9,CH+1.4),V(30.0,9,CH+1.4),C('#a7b7c5'),{w:1.5,a:0.82,owner:'hvac',ex:EX.hvac});
  line(V(30.0,9,CH+1.4),V(30.0,HY-0.4,CH-0.2),C('#a7b7c5'),{w:1.5,a:0.82,owner:'hvac',ex:EX.hvac});
  // 侧面散热格栅
  for(let k=0;k<4;k++)
    line(V(12.1,0,CH+1.5+k*0.66),V(12.1,12,CH+1.5+k*0.66),C('#8fa4bc'),{w:0.9,a:0.4,owner:'hvac',ex:EX.hvac});
  hot(V(-HX,-8,15),'hvac',16);
  hot(V(20,6,CH+3),'hvac',14);

  /* --- 右端门上的告警器件（自上而下，对应图 1 标注） --- */
  [[25,'气体释放灯',C('#ff4d4d')],[21,'声光报警器',C('#ffb547')],
   [12,'手动报警按钮',C('#e84545')],[8,'紧急启停',C('#e84545')]].forEach(([z,nm,c])=>{
    face([V(HX+0.12,-2.4,z-1.25),V(HX+0.12,2.4,z-1.1),V(HX+0.12,2.4,z+1.25),V(HX+0.12,-2.4,z+1.25)],
         C('#d9dee5'),{n:V(1,0,0),owner:'door',ex:EX.door,a:0.94,edge:true});
    if(z>=21){
      ringYZ(HX+0.17,0,z,1.05,12,c,'door',EX.door);
      ringYZ(HX+0.18,0,z,0.55,10,C('#fff0dc'),'door',EX.door);
    }else{
      face([V(HX+0.16,-0.85,z-0.85),V(HX+0.16,0.85,z-0.85),V(HX+0.16,0.85,z+0.85),V(HX+0.16,-0.85,z+0.85)],
           c,{n:V(1,0,0),owner:'door',ex:EX.door,a:0.96,edge:true});
      line(V(HX+0.19,-0.22,z),V(HX+0.19,0.22,z),C('#f4d7cf'),{w:0.9,a:0.85,owner:'door',ex:EX.door});
    }
  });
  // 放气勿入标识牌
  face([V(HX+0.14,-6,17.4),V(HX+0.14,6,17.4),V(HX+0.14,6,20.2),V(HX+0.14,-6,20.2)],
       C('#f2f5fa'),{n:V(1,0,0),owner:'door',ex:EX.door,a:0.82,edge:true});
  hot(V(HX,0,18),'door',18);

  hot(V(0,0,16),'shell',20);

  /* --- 只留 3 条常显标签并分居上 / 左 / 右；正视时不会叠成一团 ---
     其余部件名在点选 / 悬停时出现，完整名称与测点由右栏信息卡给出。 */
  // 不放主标题：页签与右上场景说明已标明，标题会压在柜顶红色消防主管上
  label(V(-19,-9.5,26.5),'电池簇阵列 · 10 簇','',
        {c:PAL.cell,size:11.5,keep:true,bold:true,dx:-118,dy:-30});
  label(V(38,9,25),'电气与控制区','',
        {c:PAL.elec,size:11,keep:true,bold:true,dx:118,dy:-26});
  label(V(-12,-9.5,25.6),'消防主管 / PACK 级喷头','',
        {c:PAL.fire,owner:'fire',ex:EX.fire,size:10.5,bold:false});
  label(V(42,-11,17),'灭火剂瓶组','',
        {c:PAL.red,owner:'bottle',ex:EX.bottle,size:10.5,bold:false});
  label(V(-HX,-8,21),'进风百叶 / 防爆风机','',
        {c:PAL.hvac,owner:'hvac',ex:EX.hvac,size:10.5,bold:false});
}

function buildAll(){
  resetGeo();
  if(scene==='site') buildSite();
  else buildCabinet();
  if(expRange) expRange.disabled = scene!=='cabinet';
}

/* ---------- 渲染 ---------- */
let fps = 0, frames = 0, fpsT = 0, visibleFaces = 0;
function render(t){
  const B = basis(), LD = lightDir(B);
  ctx.clearRect(0,0,W,H);
  // 背景晕光（定距测量期间跳过：渐变中心 alpha≈140 会被 measureFill 当成物体，
  // 且其 >90 区域垂直触及边缘带，导致恒判「裁切」→ 相机被顶到最远）
  if(!fitting){
  const g = ctx.createRadialGradient(W*0.5,H*0.36,10,W*0.5,H*0.5,Math.max(W,H)*0.8);
  g.addColorStop(0,'rgba(23,46,82,0.55)');g.addColorStop(1,'rgba(6,11,22,0)');
  ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
  }

  const items = [];

  F.forEach(f=>{
    /* ★ 定距测量期间隐藏「纯地面图层」（owner='ground'）：铺装与标线本来就该画得
       清楚（α 0.4~0.75），但它们是背景，不能被算进「物体包围盒」——否则整块场地
       撑满画布，ratio>1 会把相机一路推远，设备缩成一团。
       实测口径也不再依赖「α 必须 ≤0.30 才不被计入」这种脆弱的数值巧合。 */
    if(fitting && f.owner==='ground') return;
    const shift = f.ex ? mul(f.ex, explode*34) : null;
    const pts = shift ? f.pts.map(p=>add(p,shift)) : f.pts;
    const c0 = mid(pts);
    const facing = dot(f.n, sub(B.cp,c0));
    if(!f.dbl && facing <= 0) return;              // 背面剔除
    const pr = pts.map(p=>project(p,B));
    if(pr.some(p=>!p)) return;
    const depth = pr.reduce((s,p)=>s+p.z,0)/pr.length;
    let k = 0.30 + 0.78*Math.max(0,dot(f.n,LD));
    if(f.dbl && facing<0) k *= 0.72;
    /* 空气透视：按深度最多压暗 18%。平面投影靠这一档才有前后层次，
       否则远近设备一样亮，画面像贴纸。 */
    k *= 1 - clamp((depth-360)/2600, 0, 0.18);
    if(selected && f.owner===selected) k *= 1.45;
    if(hovered && f.owner===hovered) k *= 1.22;
    items.push({type:'f',pr,c:f.c,a:f.a,k,edge:f.edge,depth,glow:f.glow,owner:f.owner});
  });
  L.forEach(l=>{
    if((!flagGrid || fitting) && l.owner===null) return;  // 地面网格开关；定距测量期也隐（alpha=1 会铺满画布，恒判「裁切」）
    if(fitting && l.owner==='ground') return;             // 地面标线同理：测量期隐，正常显示时按设计的对比度画
    const shift = l.ex ? mul(l.ex, explode*34) : null;
    const pts = shift ? l.pts.map(p=>add(p,shift)) : l.pts;
    const pr = pts.map(p=>project(p,B));
    if(pr.some(p=>!p)) return;
    const depth=l.frame?0:(pr[0].z+pr[1].z)/2;
    let k=1;
    if(selected && l.owner===selected) k=1.5;
    items.push({type:'l',pr,c:l.c,a:l.a*1,w:l.w,depth,glow:l.glow,k});
  });
  SP.forEach(s=>{
    const p=project(s.p,B); if(!p) return;
    items.push({type:'s',pr:[p],c:s.c,a:s.a,r:s.r*p.s,depth:p.z});
  });
  items.sort((a,b)=>b.depth-a.depth);
  visibleFaces = items.filter(i=>i.type==='f').length;

  items.forEach(it=>{
    if(it.type==='f'){
      ctx.beginPath();
      it.pr.forEach((p,i)=> i?ctx.lineTo(p.x,p.y):ctx.moveTo(p.x,p.y));
      ctx.closePath();
      ctx.fillStyle=css(it.c,it.k,it.a);ctx.fill();
      if(it.edge){ctx.strokeStyle=css(it.c,Math.min(1.55,it.k*1.25),Math.min(0.95,it.a*0.7+0.2));
        ctx.lineWidth=0.9;ctx.stroke();}
    } else if(it.type==='l'){
      const w=Math.max(0.6,it.w*(it.pr[0].s+it.pr[1].s)/2/2.2);
      ctx.beginPath();ctx.moveTo(it.pr[0].x,it.pr[0].y);ctx.lineTo(it.pr[1].x,it.pr[1].y);
      ctx.strokeStyle=css(it.c,it.k,it.a);ctx.lineWidth=w;
      if(it.glow){ctx.shadowColor=css(it.c,1,0.9);ctx.shadowBlur=9;}
      ctx.stroke();ctx.shadowBlur=0;
    } else {
      const p=it.pr[0];
      ctx.beginPath();ctx.arc(p.x,p.y,Math.max(1,it.r),0,Math.PI*2);
      ctx.fillStyle=css(it.c,1,it.a);ctx.fill();
    }
  });

  /* 潮流线 + 流动光点（最后画，保证可读；定距测量期间连同其标注一并隐掉） */
  if(scene==='site' && !fitting){
    FLOW.forEach(fl=>{
      const p1=project(fl.a,B),p2=project(fl.b,B);
      if(!p1||!p2) return;
      ctx.beginPath();ctx.moveTo(p1.x,p1.y);ctx.lineTo(p2.x,p2.y);
      ctx.strokeStyle=css(fl.c,0.85,0.28);ctx.lineWidth=5;ctx.stroke();
      ctx.strokeStyle=css(fl.c,1,0.75);ctx.lineWidth=1.6;
      ctx.shadowColor=css(fl.c,1,0.85);ctx.shadowBlur=8;ctx.stroke();ctx.shadowBlur=0;
      for(let n=0;n<3;n++){
        let u=((t*0.00028+n/3)%1);
        if(fl.dir<0) u=1-u;
        const w=V(fl.a.x+(fl.b.x-fl.a.x)*u, fl.a.y+(fl.b.y-fl.a.y)*u, fl.a.z+(fl.b.z-fl.a.z)*u);
        const q=project(w,B); if(!q) continue;
        ctx.beginPath();ctx.arc(q.x,q.y,3.1,0,Math.PI*2);
        ctx.fillStyle=css(fl.c,1.5,0.95);ctx.shadowColor=css(fl.c,1,1);ctx.shadowBlur=12;
        ctx.fill();ctx.shadowBlur=0;
      }
      const mp=project(mid([fl.a,fl.b]),B);
      if(mp){
        const ox=fl.off?fl.off.dx:0, oy=fl.off?fl.off.dy:0;
        ctx.font='600 11px -apple-system,"PingFang SC",sans-serif';
        ctx.textAlign='center';
        const tw=ctx.measureText(fl.label).width;
        ctx.fillStyle='rgba(6,12,24,.78)';
        ctx.fillRect(mp.x-tw/2-5+ox,mp.y+7+oy,tw+10,16);
        ctx.fillStyle=css(fl.c,1.3,0.95);
        ctx.fillText(fl.label,mp.x+ox,mp.y+19+oy);
      }
    });
  }

  /* 标签（billboard，最后画） */
  if(flagLabel && !fitting){
    LAB.forEach(lb=>{
      // 舱体部件多：只常显区名（keep），部件名在选中/悬停时出现
      if(scene==='cabinet' && !lb.keep && lb.owner && lb.owner!=='cabinet'
         && lb.owner!==selected && lb.owner!==hovered) return;
      const p=project(lb.ex?add(lb.p,mul(lb.ex,explode*34)):lb.p,B);
      if(!p) return;
      const x=p.x+lb.dx, y=p.y+lb.dy, alpha=clamp(1.5-p.z/900,0.35,1);
      ctx.textAlign='center';
      ctx.font=(lb.bold?'650 ':'500 ')+lb.size+'px -apple-system,"PingFang SC",sans-serif';
      ctx.fillStyle=css(lb.c,1.15,alpha);
      ctx.shadowColor='rgba(3,8,18,.9)';ctx.shadowBlur=6;
      ctx.fillText(lb.text,x,y);ctx.shadowBlur=0;
      if(lb.sub){
        ctx.font='500 10.5px ui-monospace,Consolas,monospace';
        ctx.fillStyle='rgba(169,188,214,'+(alpha*0.9)+')';
        ctx.fillText(lb.sub,x,y+15);
      }
    });
  }

  /* 选中高亮圈 */
  HOT.forEach(h=>{
    if(h.owner!==selected && h.owner!==hovered) return;
    const p=project(h.p,B); if(!p) return;
    ctx.beginPath();ctx.arc(p.x,p.y,h.r*p.s/9+9,0,Math.PI*2);
    ctx.strokeStyle=h.owner===selected?'rgba(62,230,255,.9)':'rgba(62,230,255,.45)';
    ctx.lineWidth=1.4;ctx.setLineDash([4,4]);ctx.stroke();ctx.setLineDash([]);
  });

  frames++;
  if(t-fpsT>500){fps=Math.round(frames*1000/(t-fpsT));frames=0;fpsT=t;}
  const hud=document.createElement('div');
  ['数据集 <b>'+LIVE.scenario+'</b>',
   '时刻 <b>'+LIVE.time+'</b>',
   'SOC <b>'+fmtSoc(LIVE.soc)+'</b>',
   '运行状态 <b>'+stateCn(LIVE.state)+'</b>'].forEach(s=>{
    const d=document.createElement('div');
    const parts=s.split(/<b>|<\/b>/);
    d.appendChild(document.createTextNode(parts[0]));
    if(parts[1]){const b=document.createElement('b');b.textContent=parts[1];d.appendChild(b);
      d.appendChild(document.createTextNode(parts[2]||''));}
    hud.appendChild(d);
  });
  hudEl.replaceChildren(hud);
}

/* ---------- 视角交互 ---------- */
let drag=null;
function pick(cx,cy){
  const B=basis();let best=null,bd=1e9;
  HOT.forEach(h=>{
    const p=project(h.p,B);if(!p)return;
    const d=Math.hypot(p.x-cx,p.y-cy);
    if(d<Math.max(26,h.r*p.s/4) && d<bd){bd=d;best=h.owner;}
  });
  return best;
}
cv.addEventListener('pointerdown',e=>{
  cv.setPointerCapture(e.pointerId);
  drag={btn:e.button,x:e.clientX,y:e.clientY,moved:0};
  cam.vyaw=0;cam.vpitch=0;cv.classList.add('dragging');
});
cv.addEventListener('pointermove',e=>{
  if(!drag){
    const r=cv.getBoundingClientRect();
    hovered=pick(e.clientX-r.left,e.clientY-r.top);
    cv.style.cursor=hovered?'pointer':'grab';
    return;
  }
  const dx=e.clientX-drag.x,dy=e.clientY-drag.y;
  drag.x=e.clientX;drag.y=e.clientY;drag.moved+=Math.abs(dx)+Math.abs(dy);
  if(drag.btn===2 || e.shiftKey){
    const B=basis(),k=cam.dist*0.0015;
    cam.target=add(cam.target,add(mul(B.r,-dx*k),mul(B.u,dy*k)));
  } else {
    const sy=0.006,sp=0.005;
    cam.yaw-=dx*sy;cam.pitch=clamp(cam.pitch+dy*sp,-0.06,1.45);
    if(flagDamp){cam.vyaw=-dx*sy*0.55;cam.vpitch=dy*sp*0.55;}
  }
});
function endDrag(e){
  if(!drag)return;
  if(drag.moved<5 && drag.btn===0){
    const r=cv.getBoundingClientRect();
    const id=pick(e.clientX-r.left,e.clientY-r.top);
    selected=id;showInfo(id);
  }
  drag=null;cv.classList.remove('dragging');
}
cv.addEventListener('pointerup',endDrag);
cv.addEventListener('pointercancel',()=>{drag=null;cv.classList.remove('dragging')});
cv.addEventListener('wheel',e=>{
  e.preventDefault();
  cam.dist=clamp(cam.dist*Math.exp(e.deltaY*0.0011),85,760);
},{passive:false});
cv.addEventListener('contextmenu',e=>e.preventDefault());
cv.addEventListener('dblclick',resetCam);

function resetCam(){
  // 舱体是长条剖视：默认更偏正前方，电池簇阵列才不会被端门挡住
  cam.yaw = scene==='cabinet' ? -1.02 : DEFAULT.yaw;
  cam.pitch = scene==='cabinet' ? 0.34 : DEFAULT.pitch;
  cam.target=V(DEFAULT.tx,DEFAULT.ty,DEFAULT.tz);cam.vyaw=0;cam.vpitch=0;
  fitCamera();
}
function setView(v){
  if(v==='iso'){cam.yaw=-0.78;cam.pitch=0.46;}
  if(v==='front'){cam.yaw=-Math.PI/2;cam.pitch=0.08;}
  if(v==='top'){cam.yaw=-0.78;cam.pitch=1.42;}
  if(v==='side'){cam.yaw=0;cam.pitch=0.18;}
  cam.vyaw=0;cam.vpitch=0;
  /* ★ 定距是按默认角度算的，换 pitch 后同一 dist 会切边（实测俯视时厂区被切掉）。
     预设视角是用户显式要换构图，重算一次距离是对的；滚轮/拖拽不经过这里，
     所以不影响「后续 resize 不重置用户缩放」。 */
  fitCamera();
}
/* ---------- 拾取：交给宿主决定怎么展示（原右栏已剥离） ---------- */
function showInfo(id){
  const d = id ? (scene==='site' ? SITE_INFO[id] : CAB_INFO[id]) : null;
  if(onPick) onPick(id, d || null);
}
/* 供宿主选中某个 3D 部件（点右侧清单时同步高亮，否则两处选中态会打架）。
   id 传 null 取消选中；不在 3D 里的部件（舱外的电表 / 光伏 / 变压器）没有可高亮的位置。 */
function setSelected(id){
  selected = id || null;
}
function setScene(s){
  if(s!=='site' && s!=='cabinet') return;   // 折线图保持二维正交，不做 3D
  scene=s; selected=null; hovered=null;
  /* 先按新场景建几何，再定距：fitCamera 遍历真实顶点，用旧场景顶点会算错距离。 */
  buildAll(); resetCam(); showInfo(null);
}
/* ---------- 实例内工具条：只依赖闭包状态，不查全局 DOM ----------
   mode 三态：'on'/'off' = 开关（保持按下态，点击翻转）；undefined = 瞬时动作
   （复位/视角）。★ 旧实现无脑 toggle，点过「俯视」再点「等轴」，两个按钮会同时
   亮着，让人以为视角处于两种状态。瞬时按钮只吃 :active，不持有 on 类。 */
function mkBtn(text, fn, mode){
  const b=document.createElement('button');
  b.type='button'; b.className='o3d-btn'; b.textContent=text;
  if(mode==='on') b.classList.add('on');
  b.addEventListener('click',()=>{ fn(); if(mode) b.classList.toggle('on'); });
  barEl.appendChild(b); return b;
}
mkBtn('复位',()=>resetCam());
mkBtn('等轴',()=>setView('iso'));
mkBtn('正视',()=>setView('front'));
mkBtn('俯视',()=>setView('top'));
mkBtn('网格',()=>{flagGrid=!flagGrid;},'on');
mkBtn('标签',()=>{flagLabel=!flagLabel;buildAll();},'on');
mkBtn('自转',()=>{flagRotate=!flagRotate;if(!flagRotate){cam.vyaw=0;cam.vpitch=0;}},'off');
mkBtn('惯性',()=>{flagDamp=!flagDamp;if(!flagDamp){cam.vyaw=0;cam.vpitch=0;}},'off');
if(scene0==='cabinet'){
  const wrap=document.createElement('label');wrap.className='o3d-exp';
  wrap.appendChild(document.createTextNode('分解'));
  expRange=document.createElement('input');
  expRange.type='range';expRange.min='0';expRange.max='100';expRange.value='0';
  expRange.addEventListener('input',()=>{explode=parseInt(expRange.value,10)/100;});
  wrap.appendChild(expRange);barEl.appendChild(wrap);
}
const tip=document.createElement('span');tip.className='o3d-tip';
tip.textContent='左键旋转 · 滚轮缩放 · 右键平移 · 双击复位 · 点设备看信息';
barEl.appendChild(tip);

/* ---------- 主循环 ---------- */
let last=0;
function frame(t){
  raf=requestAnimationFrame(frame);
  if(!alive || !el.isConnected) return;      // 重建间隙 / 页面切走：不绘制、不空转几何
  const dt=Math.min(60,t-last||16);last=t;
  if(flagRotate && !drag) cam.yaw+=dt*0.00022;
  if(flagDamp && !drag){
    cam.yaw+=cam.vyaw;cam.pitch=clamp(cam.pitch+cam.vpitch,-0.06,1.45);
    cam.vyaw*=0.91;cam.vpitch*=0.91;
    if(Math.abs(cam.vyaw)<1e-4)cam.vyaw=0;
    if(Math.abs(cam.vpitch)<1e-4)cam.vpitch=0;
  }
  /* 位图/CSS 尺寸对账：宿主换家或未布局时 resize() 可能按兜底值建过位图，
     之后没人再纠正 → 位图被 CSS 拉伸发糊（用户「不清晰」截图实锤）。
     每 32 帧对一次账，失配超 2px 就重设位图；fitted 不动，用户缩放不丢。 */
  if((frames & 31) === 0 && el.isConnected){
    const r = cv.getBoundingClientRect();
    if(r.width > 0 && (Math.abs(r.width - W) > 2 || Math.abs(r.height - H) > 2)) resize();
  }
  render(t);
}

/* ---------- 数据接入 ----------
   宿主负责调 /api/overview 并传进来；引擎不自己拉数，避免三个宿主各起一个定时器。
   量测缺失一律「未接入」，不用演示值或 0 冒充正常读数。 */
function setDataState(txt, bad){
  stateEl.textContent=txt;
  stateEl.classList.toggle('bad', !!bad);
}
function update(ov, note){
  const p=(ov&&ov.power)||{}, b=(ov&&ov.battery)||{};
  const pick=v=>(v===undefined||v===null||v==='')?null:v;
  const npv=pick(p.pv_kw), nbat=pick(p.battery_kw);
  const nload=pick(p.load_kw), ngrid=pick(p.grid_kw), nsoc=pick(b.soc);
  const ntime=(ov&&ov.time)||'—', nstate=(ov&&ov.state)||'—';
  const nscenario=(ov&&(ov.scenario_name||ov.scenario))||'—';
  /* 数据没变就跳过 buildAll：5 s 刷新时若采集冻结/同一拍，重建几何是纯抖动，
     只更新 status 文案即可。标签文字与潮流方向都从 LIVE 派生，变了才需重算。 */
  const changed = npv!==LIVE.pv || nbat!==LIVE.bat || nload!==LIVE.load
              || ngrid!==LIVE.grid || nsoc!==LIVE.soc || ntime!==LIVE.time
              || nstate!==LIVE.state || nscenario!==LIVE.scenario;
  LIVE.pv=npv; LIVE.bat=nbat; LIVE.load=nload; LIVE.grid=ngrid; LIVE.soc=nsoc;
  LIVE.time=ntime; LIVE.state=nstate; LIVE.scenario=nscenario;
  LIVE.connected=!!ov;
  SITE_INFO.pv.val=fmtKw(LIVE.pv);    SITE_INFO.pv.st=LIVE.pv===null?'—':'发电中';
  SITE_INFO.bat.val=fmtKw(LIVE.bat);  SITE_INFO.bat.st=batState(LIVE.bat);
  SITE_INFO.load.val=fmtKw(LIVE.load);SITE_INFO.load.st=LIVE.load===null?'—':'用电中';
  SITE_INFO.grid.val=fmtKw(LIVE.grid);SITE_INFO.grid.st=gridState(LIVE.grid);
  SITE_INFO.bus.val=NO_DATA;          SITE_INFO.bus.st='—';
  if(CAB_INFO.pcs){CAB_INFO.pcs.val=fmtKw(LIVE.bat);CAB_INFO.pcs.st=batState(LIVE.bat);}
  if(CAB_INFO.racks){CAB_INFO.racks.val=LIVE.soc===null?NO_DATA:('SOC '+fmtSoc(LIVE.soc));}
  if(changed) buildAll();
  if(note!==undefined) setDataState(note, !ov);
  else setDataState(ov ? '数据已接入 · '+LIVE.time+' · '+LIVE.scenario
                       : '数据未接入 · 请在「设备管理」启动采集或导入数据集', !ov);
}

/* 首次尺寸：此刻所有状态变量都已初始化，fitCamera() 不会再撞 TDZ。
   顺序要紧：先拿画布尺寸 → 建几何 → 再定距（几何空集不定距）。
   元素可能还没插进主文档（页面函数 return 之后才插入），故再排一帧兜底。 */
resize();
buildAll();
resize();
setTimeout(() => { if (alive && el.isConnected) resize(); }, 0);
/* 初始化不调 showInfo(null)：那会触发宿主的 onPick 回调，把详情面板清空。 */
if(opts.data !== undefined) update(opts.data, opts.note);
else update(null);
raf=requestAnimationFrame(frame);

return {
  el: el,
  canvas: cv,
  update: update,
  setScene: setScene,
  setSelected: setSelected,
  resize: resize,
  setOpts: function(o){
    o=o||{};
    onPick = typeof o.onPick==='function' ? o.onPick : onPick;
  },
  peek: function(){
    return {scene:scene, faces:F.length, hots:HOT.length, visible:visibleFaces,
            yaw:cam.yaw, pitch:cam.pitch, dist:cam.dist, explode:explode,
            connected:LIVE.connected, soc:LIVE.soc, fit:fitDiag,
            /* 选中态也放进来：宿主点清单后，端到端目验要能证明舱体同步高亮了
               哪个部件（否则只能靠截图猜）。 */
            sel:selected};
  },
  destroy: function(){
    alive=false; cancelAnimationFrame(raf);
    window.removeEventListener('resize', resize);
    if(ro) ro.disconnect();
    if(el.parentNode) el.parentNode.removeChild(el);
  }
};
}

/* 按 key 复用实例：把画布节点搬进新宿主，相机 / 拖拽 / 选中态全部保留。
   这是「总览 / 装配视图在 LIVE_PAGES 里每 5 s 重建」还能正常拖动的关键。 */
function acquire(key, host, opts){
  opts=opts||{};
  let it=CACHE.get(key);
  if(it && it.el){
    host.appendChild(it.el);
    it.setOpts(opts);
    if(opts.data!==undefined || opts.note!==undefined) it.update(opts.data, opts.note);
    it.resize();
    return it;
  }
  it=create(key, host, opts);
  CACHE.set(key, it);
  return it;
}
function release(key){
  const it=CACHE.get(key);
  if(it){ it.destroy(); CACHE.delete(key); }
}
return { acquire:acquire, release:release, ver:ENGINE_VER,
  has:function(k){return CACHE.has(k);},
  /* 只读状态：相机在闭包里，端到端目验要靠它证明「5 s 重建没丢姿态」。 */
  peek:function(k){ const it=CACHE.get(k); return it ? it.peek() : null; }
};
})();
