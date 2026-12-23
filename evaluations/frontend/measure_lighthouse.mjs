// 프론트 두 버전의 Lighthouse 모바일 점수를 같은 환경에서 번갈아 재고 중앙값을 낸다.
//
// 준비: 비교할 두 커밋을 각각 `git archive <커밋> | tar -x -C <폴더>`로 내보내고
//       npm ci && npm run build 한 뒤, lighthouse@12.8.2가 설치된 폴더를 함께 넘긴다.
// 실행: node measure_lighthouse.mjs <이전 폴더> <현재 폴더> <lighthouse 폴더> [반복 횟수=5]
//
// Lighthouse는 CPU 상태에 민감하므로 동시에 돌리지 않는다.
import { execFile, spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { promisify } from 'node:util';

const run = promisify(execFile);
const [before, after, lhDir, runsArg] = process.argv.slice(2);
const RUNS = Number(runsArg ?? 5);
const PAGES = ['/', '/roadmap', '/login'];
const VERSIONS = { before: { dir: before, port: 4181 }, after: { dir: after, port: 4182 } };
const tmp = mkdtempSync(path.join(os.tmpdir(), 'lh-'));

const median = values => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)];

async function waitFor(url) {
  for (let i = 0; i < 50; i++) {
    try { if ((await fetch(url)).ok) return; } catch { /* 아직 뜨는 중 */ }
    await new Promise(r => setTimeout(r, 200));
  }
  throw new Error(`서버가 뜨지 않음: ${url}`);
}

async function measure(url) {
  const out = path.join(tmp, 'report.json');
  await run(path.join(lhDir, 'node_modules/.bin/lighthouse'), [
    url, '--quiet', '--output=json', `--output-path=${out}`,
    '--only-categories=performance,accessibility', '--chrome-flags=--headless=new',
  ]);
  const r = JSON.parse(readFileSync(out, 'utf8'));
  const ms = id => Math.round(r.audits[id].numericValue);
  return {
    performance: Math.round(r.categories.performance.score * 100),
    accessibility: Math.round(r.categories.accessibility.score * 100),
    fcp_ms: ms('first-contentful-paint'), lcp_ms: ms('largest-contentful-paint'),
    tbt_ms: ms('total-blocking-time'),
    cls: Number(r.audits['cumulative-layout-shift'].numericValue.toFixed(4)),
    lighthouse: r.lighthouseVersion,
  };
}

const servers = Object.values(VERSIONS).map(({ dir, port }) =>
  spawn(process.execPath, ['node_modules/vite/bin/vite.js', 'preview', '--port', String(port), '--strictPort', '--host', '127.0.0.1'],
    { cwd: dir, stdio: 'ignore' }));
try {
  const runs = [];
  for (const { port } of Object.values(VERSIONS)) await waitFor(`http://127.0.0.1:${port}/`);
  for (let i = 1; i <= RUNS; i++) {
    for (const page of PAGES) {
      for (const [version, { port }] of Object.entries(VERSIONS)) {
        const result = { run: i, page, version, ...await measure(`http://127.0.0.1:${port}${page}`) };
        runs.push(result);
        console.log(JSON.stringify(result));
      }
    }
  }
  const summary = {};
  for (const version of Object.keys(VERSIONS)) {
    for (const page of PAGES) {
      const rows = runs.filter(r => r.version === version && r.page === page);
      const stat = key => median(rows.map(r => r[key]));
      (summary[page] ??= {})[version] = {
        performance: stat('performance'),
        performance_range: [Math.min(...rows.map(r => r.performance)), Math.max(...rows.map(r => r.performance))],
        accessibility: stat('accessibility'), fcp_ms: stat('fcp_ms'), lcp_ms: stat('lcp_ms'),
        tbt_ms: stat('tbt_ms'), cls: stat('cls'),
      };
    }
  }
  const out = path.join(path.dirname(new URL(import.meta.url).pathname), 'lighthouse.json');
  writeFileSync(out, JSON.stringify({
    measured_at: new Date().toISOString(), runs_per_page: RUNS,
    environment: `${os.cpus()[0].model}, Node ${process.version}`, summary, runs }, null, 1));
  console.log('SUMMARY', JSON.stringify(summary));
} finally {
  servers.forEach(s => s.kill());
}
