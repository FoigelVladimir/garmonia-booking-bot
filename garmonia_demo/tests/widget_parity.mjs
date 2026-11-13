import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext,createContext,runInContext} from 'node:vm';

const {html,source,fixtures,invalid,terms,calculator,labels,public:copy,copy_probe}=JSON.parse(readFileSync(0,'utf8'));
const calculatePrice=runInNewContext(calculator+'\ncalculatePrice');
for(const {selection,expected} of fixtures)
  assert.deepEqual(JSON.parse(JSON.stringify(calculatePrice(terms,selection))),expected);
for(const selection of invalid)
  assert.throws(()=>calculatePrice(terms,selection),{name:'RangeError'});
assert.doesNotMatch(html,/<(?:input|select|textarea)\b/i);
assert.doesNotMatch(html,/\b(?:fetch|XMLHttpRequest|WebSocket)\b/);
assert.ok(Buffer.byteLength(JSON.stringify(copy))<=1024);
copy.probe=copy_probe;
const day=Date.UTC(2026,10,12)/86400000;
const initial={l:labels.join('|'),s:2,v:3,u:0,qr:1,full:true,day:day-1,horizon:90,slots:'1'.repeat(91),can_date:true,d:[0,day,24,5,0,0,0,day,2,1,0,0,0]};
const elements=new Map();
const element=()=>({append(){},replaceChildren(){},dataset:{}});
const document={createElement:element,getElementById(id){if(!elements.has(id))elements.set(id,element());return elements.get(id)}};
const window={TelegramWidget:{publicData:JSON.stringify(copy),chatData:JSON.stringify(initial),onEvent(){},ready(){}}};
const context=createContext({document,window});
runInContext(source.match(/<script>([\s\S]*?)<\/script>/)[1],context);
assert.equal(runInContext('C.probe',context),String.raw`Мёд @AZ[\]^_~ Яя`);
// Changing arrival dates must update both the selected nights and the minus-button boundary.
for(const [month,dayOfMonth,minimum] of [[4,31,1],[5,1,2],[7,31,2],[8,1,1]]){
  const arrival=Date.UTC(2026,month,dayOfMonth)/86400000;
  runInContext('state.day='+ (Date.UTC(2026,4,1)/86400000) +';state.horizon=180;d=[1,state.day,24,5,0,0,0,'+arrival+',2,1,0,0,0,3];bound()',context);
  assert.equal(runInContext('d[9]',context),minimum);
  assert.equal(runInContext('lo[9]',context),minimum);
}
runInContext('state.day='+ (day-1) +';state.horizon=90',context);
for(const {selection,expected} of fixtures){
  const [p,g,t,r,q]=selection;
  const d=[0,p===2?day+2:day,p===0?24:32,g,t,r,q,day,2,1,0,0,0];
  const [lines,total]=runInContext('d='+JSON.stringify(d)+';estimate()',context);
  assert.deepEqual(JSON.parse(JSON.stringify(lines.map(x=>x[1]))),expected.lines.filter(x=>x!==0));
  assert.equal(total,expected.tot);
}
for(const [date,nights,guests,rent] of [
  [day,3,11,8100000],
  [Date.UTC(2026,7,31)/86400000,2,11,4450000],
  [Date.UTC(2026,4,31)/86400000,2,11,4450000],
]){
  const draft=[1,date,24,5,0,0,0,date,guests,nights,0,0,0,3];
  const [lines,total]=runInContext('state.day='+date+';d='+JSON.stringify(draft)+';estimate()',context);
  assert.equal(lines[0][1],rent);
  assert.equal(total,nights>=3?rent-Math.round(rent*.1):rent);
}
runInContext('state.day='+ (day-1),context);
const damaged=[2,day-20,-2,-2,-1,-1,-1,day-20,-1,0,-1,0,0,-3];
const normalized=runInContext('d='+JSON.stringify(damaged)+';render();d',context);
assert.deepEqual(Array.from(normalized),[2,day-1,20,2,0,0,0,day-1,1,1,0,0,0,3]);
assert.ok(runInContext('estimate()[1]>0',context));
assert.deepEqual(Array.from(runInContext(
  "for(const field of [1,2,3,7,8,9,13])for(let i=0;i<8;i++)run('v'+field+':-1');d",context
)),Array.from(normalized));
assert.deepEqual(Array.from(runInContext(
  'd=Array(14).fill(99999);render();d',context
)),[2,day+89,45,8,3,2,8,day+89,99,30,7,2,1,8]);
// A damaged client-side numeric limit must never leak a fractional guest count.
runInContext('lo[8]=1.1;hi[8]=99.1;d[8]=1.1;bound()',context);
assert.equal(runInContext('d[8]',context),1);
assert.equal(runInContext('lo[8]',context),1);
assert.equal(runInContext('hi[8]',context),99);
runInContext('d[8]=100;bound()',context);
assert.equal(runInContext('d[8]',context),99);
const badge=(bath,cottage,bg,cg)=>runInContext(
  `guest(${bath+cottage},${bath},${bg},${cg})`,context
).replaceAll('\u00a0',' ');
assert.equal(badge(2470000,5330000,8,8),'≈ 3 088 ₽ баня (на 8) + 6 663 ₽ коттедж (на 8)');
assert.equal(badge(2470000,5330000,10,6),'≈ 2 470 ₽ баня (на 10) + 8 883 ₽ коттедж (на 6)');
runInContext('d[0]=0',context);
assert.equal(badge(1350000,0,5,2),'≈ 2 700 ₽ (на 5)');
runInContext('d[0]=1',context);
assert.equal(badge(0,2850000,5,2),'≈ 14 250 ₽ (на 2)');
// Compiled production JS must boot with the same bridge, not just the source oracle.
runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1],{document,window});
console.log(fixtures.length);
