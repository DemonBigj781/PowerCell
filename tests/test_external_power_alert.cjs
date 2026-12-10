const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync('dist/index.js', 'utf8').split('// BEGIN PowerCell external-power alert')[1].split('// END')[0];
let now = 0, pending, samples = 0, notices = [];
const ctx = vm.createContext({setTimeout: f => {pending=f;return 1},clearTimeout:()=>{pending=null}});
vm.runInContext(src, ctx);
const good = {online:true,status:'Charging',capacity:70};
const full = {online:true,status:'Not charging',capacity:80};
const bad = {online:false,status:'Discharging',capacity:69};
const weak = {...bad,online:true};
const t=ctx.createExternalPowerTracker();
assert.equal(t(bad,0),false); assert.equal(t(bad,9000),false); // unplugged on start
t(good,10000);t(good,15000);
assert.equal(t(bad,16000),false); assert.equal(t(good,18000),false); // brief disconnect
assert.equal(t(bad,19000),false); assert.equal(t(bad,26999),false);
assert.equal(t(bad,27000),true); assert.equal(t(bad,50000),false); // one alert
t(full,51000);t(full,56000); t(weak,57000); assert.equal(t(weak,65000),true);
t(good,66000);t(good,71000);t(bad,72000);t(null,79000);t(bad,80000);
assert.equal(t(bad,85000),false);assert.equal(t(bad,88000),true);
(async()=>{
  let s=good;
  const done=ctx.runExternalPowerAlert(async()=>{samples++;return s},v=>notices.push(v),()=>now);
  await new Promise(setImmediate);
  for(now=1000;now<=17000;now+=1000){if(now===8000)s=bad; await pending(); await new Promise(setImmediate);}
  assert.deepEqual(notices,[69]); done(); assert.equal(pending,null);
  assert.equal(samples,18);
  console.log('PASS tracker, notification delivery, and teardown');
})().catch(e=>{console.error(e);process.exitCode=1});
