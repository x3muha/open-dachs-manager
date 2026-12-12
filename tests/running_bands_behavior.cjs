'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const sandbox = {console, URLSearchParams, document: {getElementById:()=>({}),querySelector:()=>({content:''}),querySelectorAll:()=>[],addEventListener(){}},window:{addEventListener(){},matchMedia:()=>({matches:false})},setTimeout(){},setInterval(){}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.env.ODM_CHART_SOURCE || __dirname+'/../src/open_dachs_manager/web/app.js','utf8'),sandbox);
const run = code => vm.runInContext(code,sandbox);
// First/min/max/last in every bucket cluster unevenly. Their cadence is NOT
// recording coverage. Exercise the response consumer, not only helper output.
run(`state.schema={series:[{id:'drehzahl',block:24,key:'rpm'}]};
state.historyRequest={mode:'dates',start:'2026-11-26T06:11:00Z',end:'2026-11-26T16:27:00Z'};
historySelection=()=>({query:'from=x&to=y',label:'fixture',window:{start:0,end:3600000}});
const rpm=Array.from({length:50},(_,i)=>[0,1,2,71].map(s=>({recorded_at:new Date((i*72+s)*1000).toISOString(),value:2440+s%3}))).flat();
api=async path=>path.includes('history-batch')?{from:new Date(0).toISOString(),to:new Date(3600000).toISOString(),series:{drehzahl:rpm}}:{segments:[{from:new Date(0).toISOString(),to:new Date(3600000).toISOString(),status:35}]};
renderChartLegend=()=>{};bindChartZoom=()=>{};redrawAllCharts=()=>{};
`);
(async()=>{
 await run('refreshCharts()');
 assert.equal(run('state.chartRunBands.length'),1,'one confirmed run must not split into decimation stripes');
 assert.equal(run('state.chartRunBands[0].end-state.chartRunBands[0].start'),3600000);
 // Replacing a response must not retain bands from an older progressive window.
 run(`api=async path=>path.includes('history-batch')?{from:new Date(0).toISOString(),to:new Date(3600000).toISOString(),series:{drehzahl:rpm,abgas_motor:[{recorded_at:new Date(123456).toISOString(),value:400}]}}:{segments:[],backfill_complete:false}`);
 await run('refreshCharts()');
 assert.equal(run('state.chartRunBands.length'),0,'no stale/RPM fallback during status backfill');
 run(`api=async path=>path.includes('history-batch')?{from:new Date(0).toISOString(),to:new Date(3600000).toISOString(),series:{drehzahl:[]}}:{segments:[{from:new Date(0).toISOString(),to:new Date(3600000).toISOString(),status:35}],backfill_complete:true}`);
 await run('refreshCharts()');
 assert.equal(run('state.chartRunBands.length'),1,'status independent of sparse asynchronous measurement fields');
 const result=run(`buildChartRunBands([
 {from:new Date(0).toISOString(),to:new Date(10000).toISOString(),status:16},
 {from:new Date(10000).toISOString(),to:new Date(20000).toISOString(),status:30},
 {from:new Date(20000).toISOString(),to:new Date(30000).toISOString(),status:35},
 {from:new Date(40000).toISOString(),to:new Date(50000).toISOString(),status:35},
 {from:new Date(50000).toISOString(),to:new Date(60000).toISOString(),status:16},
 {from:new Date(60000).toISOString(),to:new Date(70000).toISOString(),status:null}
 ],{start:5000,end:65000})`);
 assert.deepEqual(JSON.parse(JSON.stringify(result)),[{start:10000,end:30000,running:true},{start:40000,end:50000,running:true}]);
 assert.equal(run('buildChartRunBands([{recorded_at:new Date(0).toISOString(),value:2440}],{start:0,end:3600000}).length'),0,'no RPM fallback');
 run('state.operator.series=[];drawOperatorChart=()=>{}');
 await run('refreshOperatorChart()');
 assert.equal(run('state.operator.runBands.length'),1);
 assert.equal(run('state.operator.runBands[0].end-state.operator.runBands[0].start'),3600000);
 console.log('PASS: status-authoritative chart/operator response, clustered extrema, gaps, transitions, zoom, no RPM fallback');
})().catch(e=>{console.error(e);process.exitCode=1});
