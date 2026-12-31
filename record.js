// 舟券予想ボード: その日の朝にアプリが出していた買い目（万舟タブの2つの作戦）を記録し、
// 公式の結果が入ったら当たり外れを付ける。GitHub Actions「舟券データ更新」から update_data.py のあとに実行。
// 計算はアプリ（index.html の CALC 部分）と同じコードを使うので、画面に出ていた買い目と一致する。
// 目標は初期値（的中重視 MDEF.hit・万舟重視 MDEF.man）。当日情報（展示など）は入らない。
'use strict';
const fs = require('fs'), path = require('path'), vm = require('vm');
const ROOT = __dirname, DATA = path.join(ROOT, 'data'), DIR = path.join(DATA, 'picks');
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const calc = html.slice(html.indexOf('/*CALC-START*/'), html.indexOf('/*CALC-END*/'));
const ven = (html.match(/^var VENUES=.*$/m) || [''])[0];
const ctx = { Math, console }; vm.createContext(ctx);
vm.runInContext(calc + '\n' + ven, ctx);

function readJSON(f, dflt) { try { return JSON.parse(fs.readFileSync(f, 'utf8')); } catch (e) { return dflt; } }
function writeJSON(f, x) { fs.writeFileSync(f, JSON.stringify(x)); }

// 自動調整された係数（アプリの applyParams と同じ扱い）
const prm = readJSON(path.join(DATA, 'params.json'), null);
if (prm && prm.P && prm.P.s1) {
  ctx.__q = prm.P;
  vm.runInContext('P={s1:__q.s1,T2:__q.T2,d2:__q.d2,T3:__q.T3,d3:__q.d3,pub:__q.pub,ex:typeof __q.ex=="number"?__q.ex:P.ex,sg:__q.sg>=.3&&__q.sg<=1?__q.sg:P.sg,oc:__q.oc&&__q.oc.tri?__q.oc:P.oc,exk:__q.exk,dw:__q.dw,dv:__q.dv,cx:__q.cx,cs:__q.cs,cal:__q.cal}', ctx);
  if (prm.V) ctx.VENUES.forEach((v, i) => { const x = prm.V[i + 1]; if (x >= .2 && x <= .85) v[1] = Math.round(x * 100); });
}
const in1 = jcd => { const v = ctx.VENUES[jcd - 1]; return v ? v[1] : 55; };

const now = new Date(Date.now() + 9 * 3600e3), today = now.toISOString().slice(0, 10).replace(/-/g, ''), hm = now.toISOString().slice(11, 16);
if (!fs.existsSync(DIR)) fs.mkdirSync(DIR);

// 1) 今日の、まだ締切前のレースの買い目を記録（すでに記録したレースは書き換えない）
const races = readJSON(path.join(DATA, 'races.json'), { days: [] });
const roiT = readJSON(path.join(DATA, 'roi', 'today.json'), {});   // 回収ねらい（roi.py）
let added = 0;
for (const day of races.days || []) {
  if (day.date !== today) continue;
  const f = path.join(DIR, today + '.json');
  const rec = readJSON(f, { d: today, fitted: prm && prm.fitted, target: { hit: ctx.MDEF.hit, man: ctx.MDEF.man }, r: [] });
  const have = new Set(rec.r.map(x => x[0] + '-' + x[1]));
  for (const v of day.venues) for (const r of v.races) {
    if (have.has(v.jcd + '-' + r.no) || !r.close || r.close <= hm || !r.boats || r.boats.length !== 6) continue;
    const R = ctx.predict(r.boats.map(b => ({ w: b.w, l: b.l, m: b.m, st: b.st, ex: null, x: b.x })), in1(v.jcd), null);
    const plan = (P0) => [P0.buy ? 1 : 0, +P0.pa.toFixed(4), P0.set.map(c => c.k.map(x => x + 1).join(''))];
    rec.r.push([v.jcd, r.no, r.close, +ctx.manshuProb(R.C.tri).toFixed(4),
      plan(ctx.planHit(R.C.tri, ctx.MDEF.hit, ctx.MMAX.hit, null)), plan(ctx.planMan(R.C.tri, ctx.MDEF.man, ctx.MMAX.man, null)), null,
      // [7] 渾身（3連単の上位10点）と本線（3連複の上位6点）: [目, 確率]、[8] 自信度★
      { t: R.C.tri.slice(0, 10).map(c => [c.k.map(x => x + 1).join(''), +c.p.toFixed(4)]), f: R.C.trio.slice(0, 6).map(c => [c.k.map(x => x + 1).join(''), +c.p.toFixed(4)]) },
      ctx.raceGrade(R.C, ctx.manshuProb(R.C.tri)).star,
      // [9] 回収ねらい: [[券種, 目, 確率, 推定払戻(倍), 期待値, 買い1/参考0]...]（計算できなかったときは null）、[10] 払戻 [3連複, 2連単, 2連複]
      roiT.fixed === today && ((roiT.days || {})[today] || {})[v.jcd + '-' + r.no] || null, null,
      // [11] 万舟カード（推定100倍以上を確率の高い順に5点）: [万舟向き(万舟率20%以上)1/0, 確率の合計, 目]
      (L => [ctx.manshuProb(R.C.tri) >= .2 ? 1 : 0, +L.reduce((s, c) => s + c.p, 0).toFixed(4), L.map(c => c.k.map(x => x + 1).join(''))])(ctx.manPick(R.C.tri, null)),
      // [12] この5点（fivePick 5点・万舟を必ず入れる）: [どれか当たる確率, [[券種, 目, 役]...]]。払戻は [6]（3連単）と [10]（3連複・2連単・2連複）で判定
      (X => [+X.pa.toFixed(4), X.set.map(x => [x.t, x.k.map(z => z + 1).join(''), x.role])])(ctx.fivePick(R.C, 5, ctx.manshuProb(R.C.tri), null, 1))]);
    added++;
  }
  if (added) writeJSON(f, rec);
}

// 2) 結果が入った日（直近4日分）に、公式の着順と3連単の払戻を付ける
let judged = 0;
const files = fs.readdirSync(DIR).filter(x => /^\d{8}\.json$/.test(x)).sort();
for (const fn of files.slice(-4)) {
  const f = path.join(DIR, fn), rec = readJSON(f, null), hist = readJSON(path.join(DATA, 'history', fn), null);
  if (!rec || !hist) continue;
  const res = {}; for (const r of hist.r) if (r[4] && r[4].t3) res[r[0] + '-' + r[1]] = r[4];
  let ch = 0;
  for (const x of rec.r) {
    const z = res[x[0] + '-' + x[1]];
    if (z && !x[6]) { x[6] = [z.t3.replace(/-/g, ''), z.p3 || 0]; ch++; }
    if (z && x.length > 10 && !x[10]) { x[10] = [z.pf3 || 0, z.p2 || 0, z.pf2 || 0]; ch++; }
  }
  if (ch) { writeJSON(f, rec); judged += ch; }
}
// 3) 場ごとの成績（■5）: 直近 VDAYS 日の公式結果を、今の式で予想して集計 → data/venues.json
//    3連複4点・3連単6点（本線）と渾身3点（3連単の上位3点）。払戻は100円あたり。展示などの当日情報は入らない。
//    ※今の式は直近60日で調整しているので、この期間の成績は実力より少し良く出る（アプリに明記）。
const VDAYS = 180;
try {
  const hidx = readJSON(path.join(DATA, 'history', 'index.json'), { dates: [] });
  const dsAll = (hidx.dates || []).filter(d => d < today), ds = dsAll.slice(-VDAYS), half = new Set(ds);
  const old = readJSON(path.join(DATA, 'venues.json'), null), fitted = prm && prm.fitted;
  // 全期間は重い（約1分）ので、結果の最終日か計算式が変わったときだけ作り直す
  const needFull = !(old && old.full && old.full.to === dsAll[dsAll.length - 1] && old.full.fitted === fitted);
  const blank = () => ({ n: 0, n3: 0, f4h: 0, f4r: 0, f4p: 0, t6h: 0, t6r: 0, k3h: 0, k3r: 0 });
  const mk = () => ({ V: {}, all: blank() }), H = mk(), A = mk();
  // 万舟パターン（予想は使わない。公式の結果だけ）: [レース, 万舟, 1着艇x6, 1号艇の着順の型x5, 依頼の型x3, 並び{}]
  const mb = () => ({ n: 0, m: 0, f: [0, 0, 0, 0, 0, 0], t: [0, 0, 0, 0, 0], u: [0, 0, 0], o: {} });
  const mp = () => ({ V: {}, all: mb() }), MH = mp(), MA = mp();
  for (const d of dsAll) {
    const inH = half.has(d);
    const h = readJSON(path.join(DATA, 'history', d + '.json'), null); if (!h) continue;
    for (const r of h.r) {
      const z = r[4]; if (!z || !z.t3 || !(z.p3 > 0)) continue;
      const key = z.t3.replace(/-/g, '');
      if (key.length === 3) for (const S of inH ? [MA, MH] : [MA]) for (const o of [S.V[r[0]] = S.V[r[0]] || mb(), S.all]) {
        o.n++; if (z.p3 < 10000) continue;
        o.m++; o.f[+key[0] - 1]++; o.t[ctx.manType(key)]++; const u = ctx.manTypeU(key); if (u < 3) o.u[u]++; o.o[key] = (o.o[key] || 0) + 1;
      }
      if (!r[3] || r[3].length !== 6 || !(inH || needFull)) continue;
      const R = ctx.predict(r[3].map(b => ({ w: b[0], l: b[1], m: b[2], st: b[3], ex: null })), in1(r[0]), null);
      const fk = key.split('').sort().join(''), ks = c => c.k.map(x => x + 1).join('');
      const t6 = R.C.tri.slice(0, 6).some(c => ks(c) === key), k3 = R.C.tri.slice(0, 3).some(c => ks(c) === key);
      const f4L = R.C.trio.slice(0, 4), f4 = f4L.some(c => ks(c).split('').sort().join('') === fk);
      for (const S of (inH ? [H] : []).concat(needFull ? [A] : [])) for (const o of [S.V[r[0]] = S.V[r[0]] || blank(), S.all]) {
        o.n++; if (t6) { o.t6h++; o.t6r += z.p3; } if (k3) { o.k3h++; o.k3r += z.p3; }
        if (z.pf3 > 0) { o.n3++; o.f4p += f4L.reduce((s, c) => s + c.p, 0); if (f4) { o.f4h++; o.f4r += z.pf3; } }
      }
    }
  }
  const pack = o => [o.n, o.n3, o.f4h, Math.round(o.f4r), +o.f4p.toFixed(1), o.t6h, Math.round(o.t6r), o.k3h, Math.round(o.k3r)];
  const fin = (S, days) => { const x = { from: days[0], to: days[days.length - 1], days: days.length, fitted, all: pack(S.all), v: {} }; for (const j of Object.keys(S.V)) x.v[j] = pack(S.V[j]); return x; };
  const out = fin(H, ds);
  out.cols = ['レース', '3連複の払戻ありレース', '3連複4点的中', '同払戻計', '同予想計', '3連単6点的中', '同払戻計', '渾身3点的中', '同払戻計'];
  out.full = needFull ? fin(A, dsAll) : old.full;
  writeJSON(path.join(DATA, 'venues.json'), out);
  console.log('場ごとの成績:', ds.length, '日', H.all.n, 'レース / 全期間', out.full.days, '日', needFull ? '（作り直し）' : '（前回のまま）');
  const mpk = o => [o.n, o.m, o.f, o.t, o.u, Object.keys(o.o).sort((a, b) => o.o[b] - o.o[a] || (a < b ? -1 : 1)).slice(0, 3).map(k => [k, o.o[k]])];
  const mfin = (S, days) => { const x = { from: days[0], to: days[days.length - 1], days: days.length, a: mpk(S.all), v: {} }; for (const j of Object.keys(S.V)) x.v[j] = mpk(S.V[j]); return x; };
  writeJSON(path.join(DATA, 'manpat.json'), { cols: ['レース', '万舟', '1着の艇x6', '1号艇の着順の型x5', '依頼の型x3', '多い並び[目,回数]'], all: mfin(MA, dsAll), h: mfin(MH, ds) });
  console.log('万舟パターン:', MA.all.n, 'レース 万舟', MA.all.m);
} catch (e) { console.log('場ごとの成績: 失敗', e.message); }

writeJSON(path.join(DIR, 'index.json'), { dates: fs.readdirSync(DIR).filter(x => /^\d{8}\.json$/.test(x)).map(x => x.slice(0, 8)).sort() });
console.log('買い目の記録:', added, 'レース追加 / 結果を付けた:', judged, 'レース');
