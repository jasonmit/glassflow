'use strict';
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { PassThrough } = require('node:stream');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

function helper(writeSync, openSync = () => 7) {
  let networkInput = false;
  const stdin = new PassThrough();
  const stdout = new EventEmitter();
  const replies = [];
  const requests = [];
  const closed = [];
  const sockets = [];
  const writes = [];
  stdout.write = (line) => replies.push(JSON.parse(line));
  const modules = {
    'node:child_process': {
      execFile(command, args, opts, callback) {
        requests.push((reply) => {
          if (args[2].endsWith('/getPointerInputSocket') && reply.socketPath) {
            networkInput = true;
          }
          callback(reply instanceof Error ? reply : null, JSON.stringify(reply));
        });
        return { kill() {} };
      },
    },
    'node:fs': {
      writeSync,
      readFileSync(path) {
        if (path === '/proc/bus/input/devices') {
          return networkInput ? 'N: Name="LGE Network Input"\nH: Handlers=kbd event7\n' : '';
        }
        return sockets.length ? '1920x1080' : '1280x720';
      },
      openSync,
      closeSync: (fd) => closed.push(fd),
    },
    'node:net': {
      connect() {
        const socket = new EventEmitter();
        socket.write = (bytes, ack) => {
          writes.push(bytes);
          ack();
        };
        socket.destroy = () => {
          socket.destroyed = true;
          socket.emit('close');
        };
        sockets.push(socket);
        return socket;
      },
    },
  };
  const source = ['input', 'controls', 'main']
    .map((name) => fs.readFileSync(require.resolve(`../bridge/tv/${name}.js`), 'utf8'))
    .join('\n;\n');
  let now = 0;
  const timers = new Set();
  function advance(ms) {
    const end = now + ms;
    while (timers.size) {
      const current = [...timers].sort((a, b) => a.at - b.at)[0];
      if (current.at > end) {
        break;
      }
      timers.delete(current);
      now = current.at;
      current.fn();
    }
    now = end;
  }
  vm.runInNewContext(source, {
    Buffer,
    Date: { now: () => -now },
    setTimeout(fn, ms) {
      const timer = { fn, at: now + ms };
      timers.add(timer);
      return timer;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    process: Object.assign(new EventEmitter(), {
      stdin,
      stdout,
      uptime: () => now / 1000,
      exit(code) {
        assert.equal(code, 0);
      },
    }),
    require: (name) => modules[name] || require(name),
  });
  function send(id, op, value, budget) {
    const deadline = budget === undefined ? undefined : (now + budget) / 1000;
    stdin.write(`${JSON.stringify({ id, op, value, deadline })}\n`);
  }
  function open(id) {
    send(id, 'open', { size: null, compensate: false });
    assert.equal(requests.length, 1, 'webOS creates the keyboard on pointer discovery');
    requests.shift()({ socketPath: '/run/pointer' });
    sockets.at(-1).emit('connect');
    return replies.pop().value;
  }
  return { open, send, requests, replies, closed, sockets, writes, advance, stdin };
}

test('EOF discards a click without LF after a split UTF-8 record', async () => {
  const { open, stdin, replies, writes } = helper();
  open(1);
  const packet = Buffer.from(
    '{"id":2,"op":"ping","value":"é"}\n{"id":3,"op":"pointer","value":{"click":true}}'
  );
  const split = packet.indexOf(0xc3) + 1;
  stdin.write(packet.subarray(0, split));
  stdin.end(packet.subarray(split));
  await new Promise((resolve) => stdin.once('end', resolve));
  assert.deepEqual(
    replies.map((r) => r.id),
    [2]
  );
  assert.equal(writes.length, 0);
});

test('cancelling after key-down is uncertain and a later button completes normally', () => {
  const keys = [];
  const { open, send, replies, advance } = helper((fd, b) => {
    keys.push(b.readInt32LE(12));
    return b.length;
  });
  open(1);
  send(2, 'button', 'ok', 500);
  send(0, 'retire');
  assert.equal(replies.pop().outcome, 'uncertain');
  send(3, 'button', 'left', 500);
  advance(50);
  assert.equal(replies.pop().outcome, 'applied');
  assert.deepEqual(keys, [1, 0, 1, 0]);
});

test('idle release retries are bounded and never repeat a key-down', () => {
  for (const recovers of [true, false]) {
    const keys = [];
    let attempts = 0;
    let blocked = true;
    const { open, send, advance } = helper((fd, b) => {
      const value = b.readInt32LE(12);
      if (!value) {
        attempts++;
        if (blocked) {
          return 0;
        }
      }
      keys.push(value);
      return b.length;
    });
    open(1);
    send(2, 'button', 'right', 500);
    advance(50);
    assert.deepEqual(keys, [1]);
    blocked = !recovers;
    advance(3000);
    assert.deepEqual(keys, recovers ? [1, 0] : [1]);
    const settled = attempts;
    advance(60000);
    assert.equal(attempts, settled);
    assert(attempts <= 8);
  }
});

function clickAfterKey(writes, [width, height]) {
  let x = width / 2;
  let y = height / 2;
  let first = true;
  for (const [event, dx, dy] of Buffer.concat(writes)
    .toString()
    .matchAll(/type:click|dx:(-?\d+)\ndy:(-?\d+)/g)) {
    if (event === 'type:click') {
      return [x, y];
    }
    // webOS may ignore the first horizontal delta after a key.
    x = Math.max(0, Math.min(width, x + (first ? 0 : Number(dx))));
    y = Math.max(0, Math.min(height, y + Number(dy)));
    first = false;
  }
  assert.fail('missing click');
}

test('motion while the keyboard is missing reaches its target before the next click', () => {
  let present = true;
  const { open, send, advance, writes } = helper(
    (fd, b) => {
      if (!present) {
        throw Object.assign(new Error('Removed'), { code: 'ENODEV' });
      }
      return b.length;
    },
    () => {
      if (!present) {
        throw new Error('Missing');
      }
      return 7;
    }
  );
  const size = open(1);
  send(0, 'pointer', { align: { x: 20, y: 30 } });
  writes.length = 0;
  send(2, 'button', 'tab', 500);
  present = false;
  advance(50);
  send(0, 'pointer', { move: { dx: 40, dy: 10 } });
  assert.equal(writes.length, 0);
  present = true;
  advance(200);
  send(3, 'pointer', { click: true }, 500);
  assert.deepEqual(clickAfterKey(writes, size), [60, 40]);
});

test('device removal retries only key-up on the replacement keyboard', () => {
  for (const removedDuring of ['press', 'release']) {
    let device = 7;
    const keys = [];
    const staleWrites = [];
    const { open, send, advance, replies, closed, writes } = helper(
      (fd, b) => {
        const code = b.readUInt16LE(10);
        const value = b.readInt32LE(12);
        if (fd !== device) {
          staleWrites.push(fd);
          throw Object.assign(new Error('Device removed'), { code: 'ENODEV' });
        }
        keys.push([fd, code, value]);
        return b.length;
      },
      () => {
        if (!device) {
          throw new Error('Keyboard not present');
        }
        return device;
      }
    );
    open(1);
    if (removedDuring === 'press') {
      device = null;
    }
    send(2, 'button', 'right', 500);
    device = null;
    advance(100);
    assert.equal(replies.pop().outcome, 'uncertain');
    send(3, 'pointer', { click: true }, 500);
    assert.equal(replies.pop().outcome, 'skipped');
    assert.equal(writes.length, 0);
    device = 8;
    advance(2000);
    assert.deepEqual(staleWrites, [7]);
    assert.deepEqual(closed, [7]);
    const initial = removedDuring === 'press' ? [] : [[7, 106, 1]];
    assert.deepEqual(keys, [...initial, [8, 106, 0]]);
    send(4, 'button', 'left', 500);
    advance(50);
    assert.equal(replies.pop().outcome, 'applied');
    assert.deepEqual(keys.slice(-2), [
      [8, 105, 1],
      [8, 105, 0],
    ]);
    send(5, 'pointer', { click: true }, 500);
    assert.match(writes[0].toString(), /type:click/);
  }
});

test('cold start retries a keyboard that appears after pointer discovery', () => {
  let present = false;
  const { open, send, requests, replies, sockets } = helper(undefined, () => {
    if (!present) {
      throw Object.assign(new Error('Device missing'), { code: 'ENODEV' });
    }
    return 11;
  });
  send(1, 'open', {});
  assert.equal(requests.length, 1);
  requests.shift()({ socketPath: '/run/pointer' });
  assert.equal(replies.pop().outcome, 'skipped');
  assert.equal(sockets.length, 0);
  present = true;
  assert.deepEqual(open(2), [1280, 720]);
});

test('keyboard permissions are reported separately from a missing device', () => {
  const { send, requests, replies } = helper(undefined, () => {
    throw Object.assign(new Error('Permission denied'), { code: 'EACCES' });
  });
  send(1, 'open', {});
  requests.shift()({ socketPath: '/run/pointer' });
  assert.equal(replies[0].outcome, 'refused');
  assert.match(replies[0].value, /EACCES/);
});

test('missing keyboard after reset does not discard an outstanding release', () => {
  let present = true;
  let blocked = true;
  const keys = [];
  const { open, send, requests, replies, advance } = helper(
    (fd, b) => {
      const value = b.readInt32LE(12);
      if (!value && blocked) {
        return 0;
      }
      keys.push([b.readUInt16LE(10), value]);
      return b.length;
    },
    () => {
      if (!present) {
        throw Object.assign(new Error('Device missing'), { code: 'ENODEV' });
      }
      return 7;
    }
  );
  open(1);
  send(2, 'button', 'shifttab', 500);
  send(0, 'reset');
  present = false;
  for (const failure of [new Error('Luna timed out'), { returnValue: true }]) {
    send(3, 'open', {});
    requests.shift()(failure);
    assert.equal(replies.pop().outcome, 'skipped');
  }
  send(3, 'open', {});
  requests.shift()({ socketPath: '/run/pointer' });
  assert.equal(replies.pop().outcome, 'skipped');
  present = true;
  blocked = false;
  open(4);
  send(5, 'button', 'tab', 500);
  advance(50);
  assert.deepEqual(keys, [
    [42, 1],
    [42, 0],
    [15, 1],
    [15, 0],
  ]);
});

test('a new SSH helper tolerates a lost first horizontal delta', () => {
  const { open, send, writes } = helper();
  const size = open(1);
  send(0, 'pointer', { align: { x: 0, y: 300 } });
  send(2, 'pointer', { click: true }, 500);
  assert.deepEqual(clickAfterKey(writes, size), [0, 300]);
});

test('reset after completed Tab realigns before clicking at either edge', () => {
  for (const target of [
    { x: 0, y: 300 },
    { x: 1919, y: 1079 },
  ]) {
    const { open, send, writes, advance, replies } = helper((fd, b) => b.length);
    open(1);
    send(2, 'button', 'tab', 500);
    advance(50);
    assert.equal(replies.pop().outcome, 'applied');
    send(0, 'reset');
    const size = open(3);
    send(0, 'pointer', { align: target });
    send(4, 'pointer', { click: true }, 500);
    assert.deepEqual(clickAfterKey(writes, size), [target.x, target.y]);
  }
});

test('first successful reopen after reset realigns before clicking', () => {
  let blocked = true;
  const { open, send, writes } = helper((fd, b) => (blocked && !b.readInt32LE(12) ? 0 : b.length));
  open(1);
  send(2, 'button', 'shifttab', 500);
  send(0, 'retire');
  send(0, 'reset');
  blocked = false;
  const size = open(3);
  send(0, 'pointer', { align: { x: 0, y: 300 } });
  send(4, 'pointer', { click: true }, 500);
  assert.deepEqual(clickAfterKey(writes, size), [0, 300]);
});

test('reset retains failed Shift release until a new keyboard confirms it', () => {
  let blocked = true;
  const keys = [];
  const { open, send, advance, replies, requests } = helper((fd, b) => {
    const value = b.readInt32LE(12);
    if (!value && blocked) {
      return 0;
    }
    keys.push([b.readUInt16LE(10), value]);
    return b.length;
  });
  open(1);
  send(2, 'button', 'shifttab', 500);
  send(0, 'retire');
  send(0, 'reset');
  advance(500);
  send(3, 'open', {});
  requests.shift()({ socketPath: '/run/pointer' });
  assert.equal(replies.pop().outcome, 'skipped');
  send(4, 'button', 'tab', 500);
  advance(100);
  assert.deepEqual(keys, [[42, 1]]);
  assert.notEqual(replies.pop().outcome, 'applied');
  blocked = false;
  open(5);
  send(6, 'button', 'tab', 500);
  advance(500);
  assert.deepEqual(keys, [
    [42, 1],
    [42, 0],
    [15, 1],
    [15, 0],
  ]);
});

test('seeded keyboard faults and screen crossings leave no inherited or replayed keys', () => {
  let seed = 0x51f7;
  function random(limit) {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return Math.floor((seed * limit) / 4294967296);
  }
  let blocked = false;
  const held = new Set();
  const events = [];
  const { open, send, advance, replies, requests } = helper((fd, b) => {
    const code = b.readUInt16LE(10);
    const down = b.readInt32LE(12);
    if (!down && blocked) {
      return 0;
    }
    if (down) {
      held.add(code);
    } else {
      held.delete(code);
    }
    events.push([code, down]);
    return b.length;
  });
  open(1);
  for (let i = 0; i < 1000; i++) {
    const label = `sequence ${i}, seed ${seed}`;
    const id = 4 * i + 2;
    blocked = true;
    send(id, 'button', 'shifttab', 500);
    const elapsed = random(150);
    advance(elapsed);
    send(0, random(2) ? 'leave' : 'retire');
    const reset = random(2);
    if (reset) {
      send(0, 'reset');
      blocked = !!random(2);
      if (blocked) {
        send(id + 1, 'open', {});
        requests.shift()({ socketPath: '/run/pointer' });
        assert.equal(replies.pop().outcome, 'skipped', label);
      } else {
        open(id + 1);
      }
    }
    advance(random(200));
    const reopen = reset && blocked;
    blocked = false;
    advance(random(300));
    if (reopen) {
      open(id + 2);
    }
    send(id + 3, 'button', 'right', 500);
    const start = events.length;
    assert.deepEqual([...held], [106], label);
    advance(49);
    assert.equal(events.length, start, label);
    advance(2000);
    assert.equal(held.size, 0, label);
    assert.deepEqual(
      events.filter(([, down]) => down).map(([code]) => code),
      elapsed >= 80 ? [42, 15, 106] : [42, 106],
      label
    );
    events.length = 0;
  }
});

test('an unresolved Shift release blocks clicks until recovery on reentry', () => {
  let blocked = true;
  const keys = [];
  const { open, send, replies, writes, closed } = helper((fd, b) => {
    const value = b.readInt32LE(12);
    if (!value && blocked) {
      return 0;
    }
    keys.push(value);
    return b.length;
  });
  open(1);
  send(2, 'button', 'shifttab', 500);
  send(0, 'retire');
  send(3, 'pointer', { click: true }, 500);
  assert.equal(writes.length, 0);
  assert.notEqual(replies.pop().outcome, 'applied');
  send(0, 'pointer', { move: { dx: 10, dy: 0 } });
  assert.deepEqual(closed, []);
  send(6, 'open', {});
  assert.equal(replies.pop().outcome, 'skipped');
  assert.equal(writes.length, 0);
  blocked = false;
  send(4, 'open', {});
  assert.deepEqual(keys, [1, 0]);
  send(5, 'pointer', { click: true }, 500);
  assert.match(writes[0].toString(), /type:click/);
});

test('new focus work waits for dispatched edits across screen exit', () => {
  for (const op of ['pointer', 'button', 'text']) {
    const { open, send, requests, writes, replies, advance } = helper((fd, b) => b.length);
    open(1);
    send(2, 'text', { text: 'a', replace: 0 }, 500);
    requests.shift()({ currentWidget: { focus: true } });
    const settle = requests.shift();
    send(0, 'cancelText', 2);
    send(0, 'leave');
    send(
      3,
      op,
      { pointer: { click: true }, button: 'tab', text: { text: 'b', replace: 0 } }[op],
      500
    );
    advance(60);
    assert.equal(writes.length + requests.length + replies.length, 0, op);
    settle({ returnValue: true });
    if (op === 'text') {
      requests.shift()({ currentWidget: { focus: true } });
      requests.shift()({ returnValue: true });
    }
    advance(50);
    assert.equal(replies.find((r) => r.id === 3).outcome, 'applied');
  }
});

test('expiry or another exit drops the waiting successor without delaying pointer movement', () => {
  for (const boundary of ['leave', 'retire', 'cancelButton', 'expiry']) {
    const { open, send, requests, writes, replies, advance } = helper((fd, b) => b.length);
    open(1);
    send(2, 'text', { text: 'a', replace: 0 }, 500);
    requests.shift()({ currentWidget: { focus: true } });
    const settle = requests.shift();
    send(0, 'leave');
    send(3, 'button', 'ok', 500);
    send(0, 'pointer', { move: { dx: 2, dy: 0 } });
    assert.equal(writes.length, 1);
    if (boundary === 'expiry') {
      advance(501);
    } else {
      send(0, boundary, 3);
    }
    settle({ returnValue: true });
    advance(50);
    assert.equal(
      replies.find((r) => r.id === 3).outcome,
      boundary === 'expiry' ? 'expired' : 'skipped'
    );
  }
});

test('unreleased Shift blocks IME edits too', () => {
  const { open, send, requests, replies } = helper((fd, b) => (b.readInt32LE(12) ? b.length : 0));
  open(1);
  send(2, 'button', 'shifttab', 500);
  send(0, 'retire');
  send(3, 'text', { text: 'a', replace: 0 }, 500);
  if (requests.length) {
    requests.shift()({ currentWidget: { focus: true } });
  }
  assert.equal(requests.length, 0);
  assert.notEqual(replies.find((r) => r.id === 3).outcome, 'applied');
});

test('failed playback discovery is refused unless retired or expired', () => {
  for (const boundary of ['active', 'retire', 'expired']) {
    const { send, requests, replies, advance } = helper();
    send(1, 'playpause', null, 500);
    requests.shift()(new Error('timeout'));
    if (boundary === 'retire') {
      send(0, 'retire');
    }
    if (boundary === 'expired') {
      advance(501);
    }
    requests.shift()(new Error('timeout'));
    assert.equal(replies.pop().outcome, boundary === 'active' ? 'refused' : 'skipped');
    assert.equal(requests.length, 0);
  }
});

test('partial keyboard write releases the key and restores position before a click', () => {
  const values = [];
  const { open, send, replies, writes } = helper((fd, bytes) => {
    values.push(bytes.readInt32LE(bytes.length / 2 - 4));
    return values.length === 1 ? bytes.length / 2 : bytes.length;
  });
  open(1);
  send(0, 'pointer', { align: { x: 20, y: 30 } });
  writes.length = 0;
  send(2, 'button', 'tab', 500);
  assert.deepEqual(values, [1, 0]);
  assert.equal(replies.pop().outcome, 'uncertain');
  send(3, 'pointer', { click: true }, 500);
  assert.match(writes[0].toString(), /dx:-1280\ndy:-720.*dx:20\ndy:30.*type:click/s);
});

test('native key outcome determines how queued clicks recover position', () => {
  for (const [reply, outcome] of [
    [{ returnValue: true }, 'applied'],
    [{ returnValue: false }, 'refused'],
    [new Error('timeout'), 'uncertain'],
    [{}, 'uncertain'],
  ]) {
    const { open, send, requests, replies, writes } = helper();
    open(1);
    send(0, 'pointer', { align: { x: 20, y: 30 } });
    writes.length = 0;
    send(2, 'playpause', null, 500);
    requests.shift()({ foregroundAppInfo: [] });
    send(3, 'pointer', { click: true }, 500);
    assert.equal(writes.length, 0);
    requests.shift()(reply);
    assert.equal(replies.find((r) => r.id === 2).outcome, outcome);
    const frames = writes[0].toString().match(/type:click|dx:-?\d+\ndy:-?\d+/g);
    const expected = {
      refused: ['type:click'],
      applied: ['dx:0\ndy:1', 'dx:-620\ndy:-331', 'type:click'],
      uncertain: ['dx:0\ndy:1', 'dx:-1280\ndy:-720', 'dx:20\ndy:30', 'type:click'],
    };
    assert.deepEqual(frames, expected[outcome]);
  }
});

test('lost app lookup cannot have edited text, but a lost key acknowledgement can', () => {
  for (const dispatched of [false, true]) {
    const { send, requests, replies } = helper();
    send(1, 'text', { text: 'a', replace: 0 }, 500);
    requests.shift()({ currentWidget: { focus: false } });
    requests.shift()({ windows: [{ windowType: '_WEBOS_WINDOW_TYPE_CARD', appId: 'other' }] });
    if (dispatched) {
      requests.shift()({ appInfo: { type: 'native', main: 'app' } });
    }
    requests.shift()(new Error('timeout'));
    assert.equal(replies.pop().outcome, dispatched ? 'uncertain' : 'refused');
  }
});

test('expired partial replacement is never reported as skipped', () => {
  const { send, requests, replies, advance } = helper();
  send(1, 'text', { text: 'a', replace: 1 }, 500);
  requests.shift()({ currentWidget: { focus: true } });
  advance(501);
  requests.shift()({ returnValue: true });
  assert.equal(requests.length, 0);
  assert.equal(replies.pop().outcome, 'uncertain');
});

test('leaving drops held scroll without cancelling a new screen entry', () => {
  const { open, send, requests, writes } = helper();
  open(1);
  send(2, 'playpause', null, 500);
  requests.shift()({ foregroundAppInfo: [] });
  send(0, 'pointer', { scroll: { dx: 0, dy: 1 } });
  send(0, 'leave');
  send(0, 'pointer', { move: { dx: 2, dy: 0 } });
  assert.equal(writes.length, 0);
  requests.shift()({ returnValue: true });
  assert.equal(writes.length, 1);
  assert.match(writes[0].toString(), /type:move/);
});

test('retire invalidates playback discovery but screen exit alone keeps media active', () => {
  for (const boundary of ['retire', 'leave']) {
    const { open, send, requests } = helper();
    open(1);
    send(2, 'playpause', null, 500);
    const lookup = requests.shift();
    send(0, boundary);
    lookup({ foregroundAppInfo: [] });
    assert.equal(requests.length, boundary === 'retire' ? 0 : 1);
  }
});

test('stale edits stop at the current lookup before window or app discovery', () => {
  for (const boundary of ['expiry', 'cancelText', 'retire']) {
    for (const stage of ['keyboard', 'windows', 'app']) {
      const { send, requests, replies, advance } = helper();
      send(1, 'text', { text: 'a', replace: 0 }, 500);
      const blur = { currentWidget: { focus: false } };
      const windows = {
        windows: [{ windowType: '_WEBOS_WINDOW_TYPE_CARD', appId: 'other' }],
      };
      if (stage !== 'keyboard') {
        requests.shift()(blur);
      }
      if (stage === 'app') {
        requests.shift()(windows);
      }
      if (boundary === 'expiry') {
        advance(500);
      } else {
        send(0, boundary, 1);
      }
      requests.shift()({ keyboard: blur, windows, app: new Error('timeout') }[stage]);
      assert.equal(requests.length, 0, `${boundary} after ${stage}`);
      assert.equal(replies.pop().outcome, 'skipped');
    }
  }
});

test('expired focus lookup cannot insert or delete text', () => {
  for (const edit of [
    { text: 'a', replace: 0 },
    { text: '', replace: 1 },
  ]) {
    const { send, requests, replies, advance } = helper();
    send(1, 'text', edit, 80);
    advance(81);
    requests.shift()({ currentWidget: { focus: true } });
    assert.equal(requests.length, 0);
    assert.equal(replies.pop().outcome, 'skipped');
  }
});

test('a wheel burst behind a key preserves fresh ticks and the following click', () => {
  const { open, send, requests, writes, advance, replies } = helper();
  open(1);
  send(2, 'playpause', null, 500);
  requests.shift()({ foregroundAppInfo: [] });
  for (let i = 0; i < 200; i++) {
    send(0, 'pointer', { scroll: { dx: 0, dy: 1 } }, 500);
    advance(1);
  }
  send(3, 'pointer', { click: true }, 500);
  advance(350);
  requests.shift()({ returnValue: true });
  const steps = writes.flatMap((w) => [...w.toString().matchAll(/dy:(\d+)\n/g)]);
  assert.equal(
    steps.reduce((sum, m) => sum + Number(m[1]), 0),
    149
  );
  assert.match(writes.at(-1).toString(), /type:click/);
  assert.equal(replies.find((r) => r.id === 3).outcome, 'applied');
});

test('scroll expires behind a native key without dropping later wheel ticks', () => {
  const { open, send, requests, writes, advance } = helper();
  open(1);
  send(2, 'playpause', null, 500);
  requests.shift()({ foregroundAppInfo: [] });
  send(0, 'pointer', { scroll: { dx: 0, dy: 1 } }, 500);
  advance(501);
  send(0, 'pointer', { scroll: { dx: 0, dy: -1 } }, 500);
  requests.shift()({ returnValue: true });
  assert.equal(writes.length, 1);
  assert.match(writes[0].toString(), /dy:-1\n/);
});

test('click expires behind a pending native key without disturbing fresh motion', () => {
  const { open, send, requests, writes, replies, advance } = helper();
  open(1);
  send(2, 'playpause', null, 500);
  requests.shift()({ foregroundAppInfo: [] });
  send(3, 'pointer', { click: true }, 30);
  advance(31);
  send(0, 'pointer', { move: { dx: 2, dy: 0 } });
  requests.shift()({ returnValue: true });
  assert.equal(writes.length, 1);
  assert.match(writes[0].toString(), /type:move/);
  assert.equal(replies.find((r) => r.id === 3).outcome, 'expired');
});

test('standby releases devices, drops late edits and redetects dimensions', () => {
  const { open, send, requests, closed, sockets, writes } = helper();
  assert.deepEqual(open(1), [1280, 720]);
  send(2, 'text', { text: 'old', replace: 0 });
  const late = requests.shift();
  send(0, 'reset');
  assert.deepEqual(closed, [7]);
  assert.equal(sockets[0].destroyed, true);
  assert.deepEqual(open(4), [1920, 1080]);
  send(0, 'pointer', { move: { dx: 11, dy: 0 } });
  assert.match(writes[0].toString(), /dx:11\ndy:0/);
  late({ returnValue: true, currentWidget: { focus: true } });
  assert.equal(requests.length, 0);
  send(5, 'playpause', null, 500);
  requests.shift()({ foregroundAppInfo: [] });
  send(0, 'pointer', { move: { dx: 8, dy: 2 } });
  send(6, 'retire');
  requests.shift()({ returnValue: true });
  assert.equal(writes.length, 1, 'late key reply must not flush motion after Deskflow disconnects');
  assert.equal(sockets[1].destroyed, undefined);
});
