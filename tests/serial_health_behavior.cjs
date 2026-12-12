const fs = require('fs'), vm = require('vm'), assert = require('assert');
const source = fs.readFileSync(process.argv[2] || 'src/open_dachs_manager/web/app.js', 'utf8');
const start = source.indexOf('function updateConnection()');
const end = source.indexOf('function refreshMonitorStatus()', start);
let now = 0, fail = false;
const elements = {};
const state = {live: {monitor: {last_cycle: '2026-12-07', serial_enabled:true, ok_blocks:3,
  polled_blocks:3, serial_health:{ok:true,status:'healthy',data_age_seconds:0,max_age_seconds:10}}}, liveReceivedAt:0};
const context = {state, performance:{now:()=>now}, $:id=>(elements[id] ||= {}),
  api:async()=>{if(fail) throw Error('offline'); return state.live;}, renderOverview(){}, refreshMonitorStatus(){}};
vm.createContext(context);
vm.runInContext(source.slice(start,end),context);
(async()=>{
  context.updateConnection(); assert.equal(elements.connectionSummary.className,'status-pill ok');
  now=31000; context.updateConnection(); assert.equal(elements.connectionSummary.textContent,'Serielle Daten veraltet');
  assert.equal(elements.lastUpdate.textContent,'Messdatenalter 31 s');
  await context.refreshLive(); assert.equal(elements.connectionSummary.className,'status-pill ok');
  fail=true; await context.refreshLive(); assert.equal(elements.connectionSummary.className,'status-pill error');
  fail=false; await context.refreshLive(); assert.equal(elements.connectionSummary.className,'status-pill ok');
  console.log('serial health browser age/fetch failure/recovery PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
