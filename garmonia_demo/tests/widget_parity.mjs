import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

const {html, fixtures, invalid, terms, calculator, public: copy} = JSON.parse(readFileSync(0, 'utf8'));
const elements = new Map();
const document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, {});
    return elements.get(id);
  },
};
const today = Date.UTC(2026, 10, 11) / 86400000;
const initial = {s: 1, v: 2, u: 0, qr: null, day: today, horizon: 90, can_date: true, terms, slots: '1111330'.repeat(14), sel: [0, 5, 0, 0, 0]};
const saved = {...initial, u: 1, qr: 1, sel: [1, 5, 2, 1, 3]};
const requests = [];
const bridge = {
  publicData: JSON.stringify(copy),
  chatData: JSON.stringify(initial),
  onEvent(name, callback) { this.onChange = callback; },
  ready() {},
  async request(data) {
    requests.push(data);
    const answer = data.startsWith('b3R') ? {ok: 1, review: 'Проверьте заявку'} :
      data.startsWith('b3S') ? {ok: 1, sent: 1} : {ok: 1, state: saved};
    return {result: JSON.stringify(answer)};
  },
};
const window = {TelegramWidget: bridge};
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const calculatePrice = runInNewContext(calculator + '\ncalculatePrice');
runInNewContext(script, {document, window});
for (const {selection, expected} of fixtures) {
  assert.deepEqual(JSON.parse(JSON.stringify(calculatePrice(terms, selection))), expected,
                   'Selection ' + selection.join(','));
}
for (const selection of invalid) {
  assert.throws(() => calculatePrice(terms, selection), {name: 'RangeError'});
}
assert.doesNotMatch(html, /<(?:input|select|textarea)\b/i);
const click = id => elements.get(id).onclick();
const flush = () => new Promise(resolve => setImmediate(resolve));
assert.equal(elements.get('v0').textContent, '2026-11-12');
assert.equal(elements.get('v1').textContent, '15:00');
assert.match(elements.get('bathPrice').textContent, /10 500/);
click('j2');
assert.match(elements.get('bathPrice').textContent, /500 ₽/);
click('l2');
click('j1');
assert.equal(elements.get('v1').textContent, '15:30');
click('t1');
click('c2');
click('t2');
click('r1');
click('j3');
click('j3');
assert.match(elements.get('v3').textContent, /3/);
assert.match(elements.get('price').textContent, /Известная стоимость: 17 000/);
click('t6');
click('save');
await flush();
assert.match(requests[0], /^s1\|v2\|p1\|g5\|t2\|r1\|q3\|a1\|e0\|n[A-Za-z0-9]+$/);
click('t3');
assert.equal(elements.get('p3').hidden, false);
click('j4');
click('j5');
click('j6');
click('o0');
click('attach');
click('t5');
click('f2');
click('longStay');
click('t6');
assert.match(elements.get('price').textContent, /−1 575/);
click('apply');
await flush();
const combined = '1|' + (today + 1) + '|31|5|2|1|3|' + (today + 2) + '|3|3|1|2|1';
assert.equal(requests[1].split('|').slice(1).join('|'), combined);
click('t0');
click('j0');
click('t6');
click('apply');
await flush();
assert.match(requests[2], /^b3R/);
assert.notEqual(requests[2], requests[1]);
click('apply');
await flush();
assert.equal(requests[3], 'b3S' + requests[2].slice(3));
assert.equal(elements.get('apply').disabled, true);
click('t3');
click('attach');
assert.match(elements.get('review').textContent, /снята/);
click('only');
click('apply');
await flush();
assert.equal(requests[4].split('|')[2], '0');
console.log(fixtures.length);
