// Run with node test_chart.js. No feed, broker, browser or live log writes.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname,'chart.html'),'utf8');
const script = html.split('<script>')[1].split('</script>')[0].replace(/refresh\(\)\s*$/,'');
const elements = {}, labels = [];
const ctx = new Proxy({fillText:t=>labels.push(t),createLinearGradient:()=>({addColorStop(){}})},
  {get:(obj,key)=>obj[key] || (()=>{})});
const document = {getElementById(id){
  return elements[id] ??= {getContext:()=>ctx,clientWidth:1040,clientHeight:420,style:{},innerHTML:''};
}};
const sandbox = vm.createContext({document,devicePixelRatio:1,ResizeObserver:class{observe(){}}});
const run = code=>vm.runInContext(code,sandbox);
run(script);
const t = Date.parse('2026-12-17T13:30:00+08:00');
sandbox.testTicks = [0,1000,2000,3000].map((ms,i)=>[t+ms,20261217,797-i*.1,796,797,1,1,200+i,12345,798]);
const sample = {timestamp:'2026-12-17T13:30:01.050+08:00',buy:false,size:1,price:796.90,role:'entry'};
function show(events, minutes=15){
  labels.length=0;
  sandbox.testEvents=events;
  run('ready=true; warm="202612161500"; ticks=testTicks; period='+minutes+'; s={events:testEvents,now:testTicks.at(-1)[0]}; reset(); table(); draw()');
}
show(['signal','order_requested','order_update','entrust','cancel_requested'].map(kind=>({...sample,kind})));
assert.match(elements.fillCount.textContent,/0 笔/);
assert.ok(!labels.includes('卖开'));
const entry={...sample,kind:'fill'};
const exit={...entry,role:'target',buy:true,price:796.70,timestamp:'2026-12-17T13:30:03.000+08:00'};
for(const period of [0,1,5,15,60,240]){
  show([entry,exit],period);
  assert.match(elements.fillCount.textContent,/2 笔/);
  assert.match(elements.fillRows.innerHTML,/796\.90/);
  assert.match(elements.fillRows.innerHTML,/796\.70/);
  assert.match(elements.fillRows.innerHTML,/13:30:01/);
  assert.ok(labels.includes('卖开') && labels.includes('买平'), 'both sides at '+period);
}
sandbox.testTicks.unshift([Date.parse('2026-12-17T11:29:59+08:00'),20261217,797,796,797,1,1,100,12345,798]);
show([{...entry,timestamp:'2026-12-17T12:00:00+08:00'}]);
assert.match(elements.fillCount.textContent,/1 笔/);
assert.ok(!labels.includes('卖开'),'no marker across a market gap');
for(const period of [0,1,5,15,60,240]){
 show([{...entry,buy:true},{...exit,buy:false,role:'early_exit'}],period);
 assert.ok(labels.includes('买开') && labels.includes('卖平'));
 assert.match(elements.fillRows.innerHTML,/首根 MAE/);
}
run("period=5;reset();draw()");
for(const n of [20,60,144,169])assert.ok(elements.legend.innerHTML.includes("EMA"+n));
run("s.preview=true;table()");
assert.equal(elements.trader.textContent,"未启动");
run("s.preview=false;s.side=1;s.health={side:1,armed:true,at:s.now/1000,tick:s.now/1000,status:'online'};s.events.unshift({kind:'started',orders_enabled:true});s.mae=.25;s.exit_armed=true;table()");
assert.equal(elements.protection.textContent,"监控中");
assert.match(elements.extra.innerHTML,/0.25R/);
assert.match(elements.pos.textContent,/多 1 手/);
run("s.health.tick-=30;table()");
assert.equal(elements.protection.textContent,"策略报价超时");
console.log('Chart checks passed');
