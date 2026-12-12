// Runs inside an actual Chromium canvas; no external services or controller.
const results = [];
function check(value, message) { if (!value) throw Error(message); }
function canvasCoverage(bands, windowRange, width, ratio) {
  const canvas = document.createElement('canvas');
  canvas.width = width * ratio; canvas.height = 30 * ratio;
  const ctx = canvas.getContext('2d'); ctx.scale(ratio, ratio);
  ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, width, 30);
  state.chartRunBands = bands;
  drawChartRunBands(ctx, {running:'rgba(22,163,74,.11)',stopped:'red'}, windowRange.start, windowRange.end, 0, 0, width, 30);
  const pixels = ctx.getImageData(0, 10 * ratio, canvas.width, 1).data;
  return Array.from({length:canvas.width}, (_,i)=>Array.from(pixels.slice(i*4,i*4+4)));
}
const iso = ms => new Date(ms).toISOString();
const seg = (a,b,status=35) => ({from:iso(a),to:iso(b),status});
for (const width of [320,480,690,780,1100,1560]) for (const ratio of [1,1.25,2]) {
  const windowRange={start:0,end:3600000};
  const segments=Array.from({length:1000},(_,i)=>seg(i*3600,(i+1)*3600,30+i%6));
  const bands=buildChartRunBands(segments,windowRange);
  check(bands.length===1,'merge all running-state boundaries');
  const pixels=canvasCoverage(bands,windowRange,width,ratio);
  check(pixels.every(p=>p.join()===pixels[0].join()),'no seams/opacity overlaps at '+width+'/'+ratio);
  check(pixels[0][1]>pixels[0][0],'green confirmed run');
  const gapBands=buildChartRunBands([seg(0,900000),seg(900000,1800000,16),seg(2700000,3600000)],windowRange);
  const gaps=canvasCoverage(gapBands,windowRange,width,ratio);
  for(let i=Math.ceil(gaps.length*.26);i<gaps.length*.74;i++)check(gaps[i].slice(0,3).every(c=>c===255),'stop/unknown stays blank');
  const zoom={start:12345,end:987654};
  const zoomPixels=canvasCoverage(buildChartRunBands(segments,zoom),zoom,width,ratio);
  check(zoomPixels.every(p=>p.join()===pixels[0].join()),'zoom clipping has full coverage');
  const month={start:0,end:30*86400000};
  const longSegments=[seg(0,10*86400000),seg(10*86400000,15*86400000,34),seg(16*86400000,30*86400000)];
  const longPixels=canvasCoverage(buildChartRunBands(longSegments,month),month,width,ratio);
  for(let i=1;i<longPixels.length*.49;i++)check(longPixels[i][1]>longPixels[i][0],'30-day confirmed interval');
  for(let i=Math.ceil(longPixels.length*.505);i<longPixels.length*.528;i++)check(longPixels[i].slice(0,3).every(c=>c===255),'30-day real outage');
  results.push({width,ratio,continuousPixels:pixels.length});
}
check(buildChartRunBands([seg(0,20),seg(21,40)],{start:0,end:40}).length===2,'no millisecond gap tolerance');
check(buildChartRunBands([seg(0,20),seg(10,15),seg(20,40)],{start:0,end:40})[0].end===40,'overlap cannot shrink or darken');
document.getElementById('result').textContent='PASS '+JSON.stringify(results);
