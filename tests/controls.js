'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const file = path.join(__dirname, '../bridge/tv/controls.js');
assert.ok(fs.existsSync(file), 'TV controls missing');
const createControls = require('node:vm').runInThisContext(
  `${fs.readFileSync(file, 'utf8')}\ncreateControls`
);

// Simulate only the Luna boundary. Unscripted writes (including retries) fail.
function check(op, value, calls, expected) {
  let completed = false;
  function luna(uri, payload, done) {
    const step = calls.shift();
    assert.ok(step, `unexpected ${uri}`);
    assert.strictEqual(uri, step[0]);
    assert.deepStrictEqual(payload, step[1]);
    if (step[2] instanceof Error) {
      return done(step[2]);
    }
    done(null, step[2] || { returnValue: true });
  }
  createControls(luna)(
    op,
    value,
    (error, result) => {
      assert.strictEqual(completed, false);
      completed = true;
      if (expected === Error) {
        return assert.ok(error);
      }
      assert.strictEqual(error, null);
      assert.deepStrictEqual(result, expected);
    },
    process.uptime() + 0.5
  );
  assert.ok(completed, `${op} did not finish`);
  assert.strictEqual(calls.length, 0);
}

const power = 'com.webos.service.tvpower/power/getPowerState';
const power2 = 'com.webos.service.tvpower/power2/getPowerState';
const unavailable = [power2, {}, new Error('missing service')];
check(
  'ready',
  null,
  [[power2, {}, { state: 'ACTIVE', 'sub state': 'active', returnValue: true }]],
  true
);
check('ready', null, [[power2, {}, { state: 'ACTIVE', 'sub state': 'always on display' }]], false);
check('ready', null, [[power2, {}, { state: 'always on display' }]], false);
check('ready', null, [unavailable, [power, {}, { state: 'Active' }]], true);
check('ready', null, [unavailable, [power, {}, { state: 'Screen Off' }]], false);
check('ready', null, [[power2, {}, { state: 'Active Standby' }]], false);
check(
  'ready',
  null,
  [
    [power2, {}, {}],
    [power, {}, { state: 'unknown' }],
  ],
  null
);

const master = 'com.webos.service.audio/master/getVolume';
check('audio', null, [[master, {}, { volumeStatus: { volume: 0, muteStatus: false } }]], {
  volume: 0,
  muted: false,
});
check(
  'audio',
  null,
  [
    [master, {}, new Error('missing service')],
    ['com.webos.audio/getVolume', {}, { volume: 33, muted: true }],
  ],
  { volume: 33, muted: true }
);
check(
  'volume',
  { level: 1, step: -1, ages: [0, 0] },
  [['com.webos.audio/setVolume', { volume: 0 }]],
  0
);
check(
  'volume',
  { level: 99, step: 1, ages: [0, 0] },
  [['com.webos.audio/setVolume', { volume: 100 }]],
  100
);
check('volume', { level: 100, step: 1, ages: [0] }, [], null);
check('mute', false, [['com.webos.audio/setMuted', { muted: false }]], null);
check('mute', 'false', [], Error);
check('volume', 101, [], Error);

const key = 'com.webos.service.networkinput/test/sendKeyCode';
check('next', null, [[key, { keyCode: 814 }]], null);
check('previous', null, [[key, { keyCode: 813 }]], null);
check('stop', null, [[key, { keyCode: 128 }]], null);
const media = 'com.webos.media/getForegroundAppInfo';
const acb = 'com.webos.service.acb/getForegroundAppInfo';
function slowDiscovery(fallback) {
  let now = 1000;
  const controls = require('node:vm').runInNewContext(
    `${fs.readFileSync(file, 'utf8')}\ncreateControls`,
    {
      process: {
        uptime: function () {
          return now / 1000;
        },
      },
    }
  );
  let pending;
  let completed = false;
  const expected = fallback ? [media, acb] : [media];
  controls((uri, payload, done) => {
    assert.strictEqual(uri, expected.shift());
    pending = done;
  })(
    'playpause',
    null,
    (error) => {
      assert.ifError(error);
      completed = true;
    },
    1.25
  );
  if (fallback) {
    now += 150;
    pending(new Error('unavailable'));
  }
  now = 1250;
  pending(null, fallback ? { acbs: [] } : { foregroundAppInfo: [] });
  assert.strictEqual(expected.length, 0);
  assert.ok(completed);
}
slowDiscovery(false);
slowDiscovery(true);
check(
  'playpause',
  null,
  [
    [media, {}, { foregroundAppInfo: [{ playState: 'paused' }, { playState: 'playing' }] }],
    [key, { keyCode: 119 }],
  ],
  null
);
check(
  'playpause',
  null,
  [
    [media, {}, { foregroundAppInfo: [{ playState: 'playing', type: 'external input' }] }],
    [key, { keyCode: 207 }],
  ],
  null
);
check(
  'playpause',
  null,
  [
    [media, {}, new Error('unavailable')],
    [acb, {}, { acbs: [{ playStateNow: 'playing' }] }],
    [key, { keyCode: 119 }],
  ],
  null
);

const ime = 'com.webos.service.ime/';
const focus = [
  `${ime}registerRemoteKeyboard`,
  { subscribe: true },
  { currentWidget: { focus: true } },
];
const blur = [focus[0], focus[1], { currentWidget: { focus: false } }];
const windows = 'com.webos.surfacemanager/getForegroundWindowInfo';
const edit = { text: 'É!', replace: 2 };
check(
  'text',
  edit,
  [focus, [`${ime}deleteCharacters`, { count: 2 }], [`${ime}insertText`, { text: 'É!' }]],
  null
);
check(
  'text',
  edit,
  [focus, [`${ime}deleteCharacters`, { count: 2 }, { returnValue: false }]],
  Error
);
check(
  'text',
  { text: '', replace: 1 },
  [
    blur,
    [windows, {}, { windows: [{ windowType: '_WEBOS_WINDOW_TYPE_KEYBOARD' }] }],
    [`${ime}deleteCharacters`, { count: 1 }],
  ],
  null
);

const subscribed = [focus[0], focus[1], { subscribed: true }];
function card(id) {
  return { appId: id, windowType: '_WEBOS_WINDOW_TYPE_CARD' };
}
function target(id) {
  return [windows, {}, { windows: [card(id)] }];
}
const search = { text: 'ab', replace: 1 };
const litefin = [subscribed, target('org.litefin.app')];
check(
  'text',
  search,
  litefin.concat([
    [key, { keyCode: 14 }],
    [key, { keyCode: 30 }],
    [key, { keyCode: 48 }],
  ]),
  null
);
check('text', { text: 'aB', replace: 1 }, litefin.slice(), Error);
check('text', edit, litefin.slice(), Error);
check('text', search, [[focus[0], focus[1], {}], litefin[1]], Error);
check('text', { text: '', replace: -1 }, [], Error);
[
  new Error('unavailable'),
  {},
  { windows: [] },
  { windows: [null] },
  { windows: [card('')] },
  { windows: [card('org.litefin.app'), card('other')] },
  { returnValue: false, windows: [card('org.litefin.app')] },
].forEach((response) => {
  check('text', search, [blur, [windows, {}, response]], Error);
});
const info = 'com.webos.applicationManager/getAppInfo';
check(
  'text',
  search,
  [
    blur,
    target('native.player'),
    [info, { id: 'native.player' }, { appInfo: { type: 'native', main: 'player' } }],
    [key, { keyCode: 14 }],
    [key, { keyCode: 30 }, new Error('key refused')],
  ],
  Error
);
[
  { type: 'web', main: 'index.html' },
  { type: 'native' },
  { type: 'native', main: 'cobalt' },
].forEach((appInfo) => {
  check('text', search, [blur, target('other'), [info, { id: 'other' }, { appInfo }]], Error);
});
console.log('TV controls passed');
