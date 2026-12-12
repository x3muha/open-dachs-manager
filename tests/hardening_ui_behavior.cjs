"use strict";
// Execute the real application in a DOM/canvas boundary harness, not source greps.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const elements = new Map();
const timers = [];
const pending = [];
const requests = [];
function context() {
  const calls = [];
  return new Proxy({ calls, measureText: text => ({width: text.length * 5}) }, {
    get(target, key) { return key in target ? target[key] : (...args) => calls.push([key, ...args]); },
  });
}
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    id, dataset: {}, textContent: "", handlers: {}, ctx: context(),
    getBoundingClientRect: () => ({left: 10, top: 20, width: 800, height: 300}),
    getAttribute: () => "300", getContext() { return this.ctx; },
    addEventListener(name, callback) { this.handlers[name] = callback; },
    querySelectorAll: () => [], setPointerCapture() {}, releasePointerCapture() {},
  });
  return elements.get(id);
}
const sandbox = {
  console, URLSearchParams, Date, Intl, setTimeout: callback => timers.push(callback),
  clearTimeout() {}, setInterval() {}, clearInterval() {},
  document: {documentElement: {}, getElementById: element,
    querySelector: () => ({content: "/dachs"}), querySelectorAll: () => [], addEventListener() {}},
  window: {devicePixelRatio: 2, matchMedia: () => ({matches: false}), addEventListener() {}},
  getComputedStyle: () => ({getPropertyValue: () => ""}),
  fetch(url) { requests.push(url); return new Promise((resolve, reject) => pending.push({url, resolve, reject})); },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, "../src/open_dachs_manager/web/app.js"), "utf8"), sandbox);
const run = code => vm.runInContext(code, sandbox);
const flush = async () => { for (let i = 0; i < 15; i++) await Promise.resolve(); };
function respond(value = 50) {
  while (pending.length) {
    const request = pending.shift();
    const url = new URL(request.url, "https://test.invalid");
    const start = url.searchParams.get("from") || "2026-11-26T00:00:00.000Z";
    const end = url.searchParams.get("to") || "2026-11-27T00:00:00.000Z";
    const body = url.pathname.endsWith("history-batch")
      ? {from: start, to: end, series: {frequenz: [{recorded_at: start, value}]}}
      : {from: start, to: end, segments: [], backfill_complete: true};
    request.resolve({ok: true, status: 200, text: async () => JSON.stringify(body)});
  }
}
function event(x, y = 50) { return {clientX: x + 10, clientY: y + 20, pointerType: "mouse", button: 0, pointerId: 1, preventDefault() {}}; }
(async () => {
  // Legitimate decoded temperatures survive; missing/nonfinite values do not.
  for (const value of [-1, 0, 90, 127, 255]) assert.equal(run('isInvalidSensor("kuehlwasser", {value:' + value + '})'), false);
  for (const value of ['null', 'undefined', '""', '"—"', 'NaN', 'Infinity']) {
    assert.equal(run('isInvalidSensor("kuehlwasser", {value:' + value + '})'), true);
    assert.equal(run('chartPointNumber(' + value + ')'), null);
  }
  assert.equal(run('isInvalidSensor("abgas_hka", {value:201})'), true);
  assert.equal(run('isInvalidSensor("drehzahl", {value:3001})'), true);
  assert.equal(run('isInvalidSensor("motorstatus", {value:"Kein aktiver Servicecode"})'), false);

  // Real drawChart path: no line across time gaps or explicit nulls.
  run('state.schema = {series:[{id:"frequenz", block:22, key:"freq", title:"Frequenz", unit:"Hz", color:"#test"}]};');
  run('state.historyWindow={start:0,end:3600000}; state.chartSeries.frequency=[{...state.schema.series[0], points:[[0,50],[10000,49.95],[1800000,50.05],[1810000,null],[1820000,50]].map(([time,value])=>({recorded_at:new Date(time).toISOString(),value}))}]; redrawChartGroup("frequency");');
  const canvas = element("frequencyChart");
  const strokes = canvas.ctx.calls;
  const segments = strokes.slice(strokes.findLastIndex(call => call[0] === "beginPath"));
  assert.deepEqual(segments.filter(call => ["moveTo", "lineTo"].includes(call[0])).map(call => call[0]), ["moveTo", "lineTo", "moveTo", "moveTo"]);
  const scale = run('frequencyScale([50,49.95,50.05])');
  assert.ok(Math.abs(run('chartAxisY(frequencyScale([50,49.95,50.05]),50,20,248)') - 144) < 1e-7);
  const curve = segments.filter(call => ["moveTo", "lineTo"].includes(call[0]));
  assert.ok(Math.abs(curve[1][2] - (20 + (scale.max - 49.95) / (scale.max - scale.min) * 248)) < 1e-7);
  assert.ok(curve[1][2] > curve[0][2], "49.95 Hz is below 50 Hz");
  assert.equal(canvas.width, 1600, "DPR changes backing store, not logical geometry");
  assert.equal(run('chartPointerPosition($("frequencyChart"), {clientX:410,clientY:170}).x'), 400);

  // Cursor in outage: no invented point. Near sample: marker at sample X/Y,
  // and each tooltip value carries its own recorded timestamp.
  canvas.ctx.calls.length = 0;
  run('state.chartPointers.set($("frequencyChart"),{hoverX:78+644/4,hoverY:80}); redrawChartGroup("frequency");');
  assert.equal(canvas.ctx.calls.filter(c => c[0] === "arc").length, 0);
  assert.ok(canvas.ctx.calls.some(c => c[0] === "fillText" && c[1].includes("keine Daten")));
  canvas.ctx.calls.length = 0;
  run('state.chartPointers.set($("frequencyChart"),{hoverX:78+15000/3600000*644,hoverY:80}); redrawChartGroup("frequency");');
  const marker = canvas.ctx.calls.find(c => c[0] === "arc");
  assert.ok(Math.abs(marker[1] - (78 + 10000 / 3600000 * 644)) < 1e-7);
  assert.ok(Math.abs(marker[2] - curve[1][2]) < 1e-7);
  const expectedTime = new Date(10000).toLocaleString("de-DE", {day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit"});
  assert.ok(canvas.ctx.calls.some(c => c[0] === "fillText" && c[1].includes("Messung " + expectedTime)));
  assert.equal(run('nearestChartPoint([{time:0,number:5}], 10000000)'), null);
  assert.equal(run('chartMaximumGap(0,3600000)'), 60000);
  assert.equal(run('chartMaximumGap(0,86400000)'), 432000);

  // The operator summary uses the same gap policy; RPM bands do not paint outages.
  run('state.operator.window={start:1,end:3600001}; state.operator.series=[{id:"drehzahl",points:[[1,1500],[10000,1500],[1800000,1500],[1810000,null],[1820000,1500]].map(([time,value])=>({recorded_at:new Date(time).toISOString(),value}))}]; drawOperatorChart();');
  const operatorCalls = element("operatorChart").ctx.calls;
  const operatorPath = operatorCalls.slice(operatorCalls.findLastIndex(c => c[0] === "beginPath"));
  assert.deepEqual(operatorPath.filter(c => ["moveTo","lineTo"].includes(c[0])).map(c => c[0]), ["moveTo","lineTo","moveTo","moveTo"]);
  assert.equal(run('buildChartRunBands([{recorded_at:new Date(0).toISOString(),value:1500},{recorded_at:new Date(3600000).toISOString(),value:1500}],{start:0,end:3600000}).some(b=>b.start<1800000&&b.end>1800000)'), false);

  // End-to-end input -> query -> async response on all charts, preserving base path.
  run('state.selectedView="monitorView"; state.chartPointers.delete($("frequencyChart")); bindChartZoom($("frequencyChart"),"frequency");');
  canvas.handlers.pointerdown(event(78 + 644 * .75));
  canvas.handlers.pointerup(event(78 + 644 * .25));
  assert.equal(requests.length, 2);
  assert.ok(requests.every(url => url.startsWith("/dachs/api/")));
  let query = new URL(requests[0], "https://test.invalid").searchParams;
  assert.equal(query.get("from"), new Date(900000).toISOString());
  assert.equal(query.get("to"), new Date(2700000).toISOString());
  assert.equal(query.get("limit"), "2000");
  assert.equal(run('state.historyRequest.hours'), 24);
  // Second selection while first is in flight is coalesced; stale data rejected.
  run('state.chartZoomRange={start:1200000,end:1800000}; refreshCharts();');
  respond(49.1); await flush();
  assert.equal(run('state.historyWindow.start'), 0, "stale zoom response cannot replace window");
  assert.equal(timers.length, 1);
  timers.shift()(); respond(50.01); await flush();
  assert.equal(run('state.historyWindow.start'), 1200000);
  for (const id of ["temperatureChart", "motorChart", "motorStatusChart", "frequencyChart", "exhaustChart"]) assert.equal(run('state.chartGeometries.get($("' + id + '")).start'), 1200000);
  run('resetChartZoom()');
  query = new URL(requests.at(-2), "https://test.invalid").searchParams;
  assert.equal(query.get("hours"), "24");
  assert.equal(query.has("from"), false);
  respond(); await flush();
  assert.equal(run('state.chartZoomRange'), null);
  assert.equal(run('state.historyWindow.end-state.historyWindow.start'), 86400000);
  const count = requests.length;
  canvas.handlers.pointerdown(event(78)); canvas.handlers.pointerup(event(20));
  assert.equal(requests.length, count, "collapsed edge drag must not fetch zero-length range");
  canvas.handlers.pointerdown(event(100)); canvas.handlers.pointerup(event(103));
  assert.equal(requests.length, count, "click-sized movement must not fetch");
  run('state.chartZoomRange={start:1200000,end:1800000}; refreshCharts();');
  pending.splice(0).forEach(request => request.reject(new Error("offline")));
  await flush();
  assert.match(element("historyRangeStatus").textContent, /Fehler: offline/);
  assert.equal(run('state.chartRefresh.inFlight'), false);
  console.log("PASS: sensor validity, real canvas geometry/gaps/hover, zoom refetch/reset/races/errors/base path");
})().catch(error => { console.error(error); process.exitCode = 1; });
