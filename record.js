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
  vm.runInContext('P={s1:__q.s1,T2:__q.T2,d2:__q.d2,T3:__q.T3,d3:__q.d3,pub:__q.pub,ex:typeof __q.ex=="number"?__q.ex:P.ex,sg:__q.sg>=.3&&__q.sg<=1?__q.sg:P.sg,oc:__q.oc&&__q.oc.tri?__q.oc:P.oc,exk:__q.exk,dw:__q.dw,dv:__q.dv,cx:__q.cx,cal:__q.cal}', ctx);
  if (prm.V) ctx.VENUES.forEach((v, i) => { const x = prm.V[i + 1]; if (x >= .2 && x <= .85) v[1] = Math.round(x * 100); });
}
const in1 = jcd => { const v = ctx.VENUES[jcd - 1]; return v ? v[1] : 55; };

const now = new Date(Date.now() + 9 * 3600e3), today = now.toISOString().slice(0, 10).replace(/-/g, ''), hm = now.toISOString().slice(11, 16);
if (!fs.existsSync(DIR)) fs.mkdirSync(DIR);

// 1) 今日の、まだ締切前のレースの買い目を記録（すでに記録したレースは書き換えない）
const races = readJSON(path.join(DATA, 'races.json'), { days: [] });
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
      ctx.raceGrade(R.C, ctx.manshuProb(R.C.tri)).star]);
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
  }
  if (ch) { writeJSON(f, rec); judged += ch; }
}
writeJSON(path.join(DIR, 'index.json'), { dates: fs.readdirSync(DIR).filter(x => /^\d{8}\.json$/.test(x)).map(x => x.slice(0, 8)).sort() });
console.log('買い目の記録:', added, 'レース追加 / 結果を付けた:', judged, 'レース');
