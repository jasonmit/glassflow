'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto');
const { EventEmitter } = require('node:events');
const test = require('node:test');
const source = require.resolve('../bridge/tv/input.js');

function tv(arch = 'arm', ws = false, head = Buffer.alloc(0), graphics = {}) {
  const socket = new EventEmitter();
  const writes = [];
  const events = [];
  const failures = [];
  socket.write = (bytes, ack) => writes.push({ bytes, ack });
  socket.destroy = () => socket.emit('close');
  let now = 0;
  let timer;
  let upgrade;
  let mode;
  const devices = {
    readdirSync(path) {
      assert.equal(path, '/sys/class/graphics');
      return Object.keys(graphics);
    },
    readFileSync(path) {
      const fb = /^\/sys\/class\/graphics\/(fb\d+)\/(modes?)$/.exec(path);
      if (fb) {
        if (graphics[fb[1]]?.[fb[2]]) {
          return graphics[fb[1]][fb[2]];
        }
        throw new Error('Missing framebuffer attribute');
      }
      assert.equal(path, '/proc/bus/input/devices');
      return (
        'N: Name="Other"\nH: Handlers=kbd event0\n\n' +
        'N: Name="LGE Network Input"\nH: Handlers=kbd event17 leds\n'
      );
    },
    openSync(path, flags) {
      assert.equal(path, '/dev/input/event17');
      mode = flags;
      return 7;
    },
    closeSync(fd) {
      assert.equal(fd, 7);
    },
    writeSync(fd, data) {
      assert.equal(fd, 7);
      const size = arch === 'arm' ? 16 : 24;
      for (let p = size - 8; p < data.length; p += size) {
        events.push([now, data.readUInt16LE(p), data.readUInt16LE(p + 2), data.readInt32LE(p + 4)]);
      }
      return data.length;
    },
  };
  const modules = {
    'node:fs': devices,
    'node:net': {
      connect(path) {
        assert.equal(path, '/run/lg');
        return socket;
      },
    },
    'node:http': {
      request(opts) {
        assert.equal(opts.path, '/input?q=1');
        const req = new EventEmitter();
        req.end = () => {
          const accept = crypto
            .createHash('sha1')
            .update(`${opts.headers['Sec-WebSocket-Key']}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
            .digest('base64');
          upgrade = () =>
            req.emit(
              'upgrade',
              { statusCode: 101, headers: { 'sec-websocket-accept': accept } },
              socket,
              head
            );
        };
        return req;
      },
    },
  };
  const ctx = vm.createContext({
    Buffer,
    process: { arch, uptime: () => now / 1000 },
    require: (id) => modules[id] || require(id),
    setTimeout(fn, ms) {
      return (timer = () => {
        timer = null;
        now += ms;
        fn();
      });
    },
    clearTimeout(id) {
      if (timer === id) {
        timer = null;
      }
    },
  });
  vm.runInContext(fs.readFileSync(source, 'utf8'), ctx);
  const input = ctx.createInput(
    (uri, payload, cb) => {
      assert.equal(uri, 'com.webos.service.networkinput/getPointerInputSocket');
      cb(null, {
        returnValue: true,
        socketPath: ws ? 'ws://localhost:1234/input?q=1' : '/run/lg',
      });
    },
    (e) => failures.push(e),
    []
  );
  let opened = false;
  input.open((err) => {
    assert.equal(err, null);
    opened = true;
  });
  if (ws) {
    upgrade();
  } else {
    socket.emit('connect');
  }
  assert(opened);
  return {
    input,
    devices,
    socket,
    writes,
    events,
    failures,
    mode,
    tick() {
      if (timer) {
        timer();
      }
    },
  };
}

test('retirement releases Shift before the delayed Tab can fire', () => {
  const { input, events, tick } = tv();
  input.button('shifttab', (err) => assert(err));
  input.retire();
  tick();
  assert.deepEqual(
    events.filter((e) => e[1] === 1).map((e) => e.slice(2)),
    [
      [42, 1],
      [42, 0],
    ]
  );
});

test('keyboard open cannot create a missing event node', () => {
  assert.equal(tv().mode, 'r+');
});

test('failed Shift release blocks new keys and is retried before reuse or close', () => {
  for (const action of ['button', 'close']) {
    const { input, devices, events, tick } = tv();
    const write = devices.writeSync;
    let blocked = true;
    devices.writeSync = (fd, bytes) => {
      if (blocked && bytes.readUInt16LE(10) === 42 && bytes.readInt32LE(12) === 0) {
        return 0;
      }
      return write(fd, bytes);
    };
    let failure;
    input.button('shifttab', (err) => (failure = err));
    tick();
    tick();
    assert.equal(failure.outcome, 'uncertain');
    input.button('left', (err) => assert(err, 'accepted Left while Shift was still down'));
    tick();
    const { control, replies } = delayedKeys(input);
    let refused;
    control('playpause', null, (err) => (refused = err));
    assert(refused, 'sent a native key while Shift was still down');
    assert.equal(replies.length, 0);
    blocked = false;
    if (action === 'button') {
      input.button('left', assert.ifError);
      tick();
    }
    input.close();
    const expected = [
      [42, 1],
      [15, 1],
      [15, 0],
      [42, 0],
    ];
    if (action === 'button') {
      expected.push([105, 1], [105, 0]);
    }
    assert.deepEqual(
      events.filter((e) => e[1] === 1).map((e) => e.slice(2)),
      expected
    );
  }
});

test('a transient key-up failure is retried even without another button', () => {
  const { input, devices, events, tick } = tv();
  const write = devices.writeSync;
  devices.writeSync = (fd, bytes) => {
    if (bytes.readInt32LE(12) === 0) {
      devices.writeSync = write;
      throw new Error('temporary device failure');
    }
    return write(fd, bytes);
  };
  input.button('tab', assert.ifError);
  tick();
  assert.deepEqual(
    events.filter((e) => e[1] === 1).map((e) => e.slice(2)),
    [
      [15, 1],
      [15, 0],
    ]
  );
});

test('cancel during Shift lead releases Shift without injecting Tab on re-entry', () => {
  const { input, events, tick } = tv();
  let cancelled;
  input.button('shifttab', (err) => (cancelled = err));
  input.cancelButton();
  tick();
  assert(cancelled);
  input.button('left', assert.ifError);
  tick();
  assert.deepEqual(
    events.filter((e) => e[1] === 1).map((e) => e.slice(2)),
    [
      [42, 1],
      [42, 0],
      [105, 1],
      [105, 0],
    ]
  );
});

test('expiry before key down reports confirmed expiry', () => {
  const { input, events } = tv();
  let error;
  input.button('tab', (err) => (error = err), 0);
  assert.equal(error.outcome, 'expired');
  assert.equal(events.length, 0);
});

test('Shift is released without Tab when the remaining budget runs out', () => {
  const { input, events, tick } = tv();
  let error;
  input.button('shifttab', (err) => (error = err), 0.07);
  tick();
  assert.deepEqual(
    events.filter((e) => e[1] === 1).map((e) => e.slice(2)),
    [
      [42, 1],
      [42, 0],
    ]
  );
  assert(error);
});

test('re-entry reuses ready input', () => {
  const { input } = tv();
  let result;
  input.open((err, value) => {
    assert.equal(err, null);
    result = value;
  });
  assert.deepEqual([...result], [1920, 1080]);
});

test('prefer active UI modes across framebuffers; avoid guessing from panel or ambiguous modes', () => {
  const hd = 'U:1280x720p-60\n';
  const full = 'U:1920x1080p-60\n';
  const panel = 'U:3840x2160p-30\n';
  for (const [graphics, expected] of [
    [{ fb0: { modes: hd } }, [1280, 720]],
    [{ fb0: { modes: hd + panel } }, [1920, 1080]],
    [{ fb0: { mode: panel, modes: full }, fb2: { mode: hd } }, [1280, 720]],
    [{ fb0: { modes: hd }, fb1: { mode: full } }, [1920, 1080]],
    [{ fb0: { mode: hd }, fb1: { mode: full } }, [1920, 1080]],
    [{ fb0: { mode: panel } }, [1920, 1080]],
  ]) {
    const { input } = tv('arm', false, Buffer.alloc(0), graphics);
    input.open((err, value) => {
      assert.ifError(err);
      assert.deepEqual([...value], expected);
    });
  }
});

test('unaligned motion stays relative across keys and after reopening aligned input', () => {
  const device = tv();
  const input = device.input;
  const writes = device.writes;
  function move() {
    input.pointer({ move: { dx: 58, dy: -58 } }, assert.ifError);
    const write = writes.shift();
    assert(write);
    assert.equal(write.bytes.toString('ascii', 4), 'type:move\ndx:15\ndy:-15\ndown:0\n\n');
    write.ack();
  }
  for (let i = 0; i < 20; i++) {
    move();
  }
  input.button('tab', assert.ifError);
  device.tick();
  move();
  input.pointer({ align: { x: 1919, y: 0 } }, assert.ifError);
  writes.shift().ack();
  input.pointer({ move: { dx: 58, dy: -58 } }, assert.ifError);
  assert.equal(writes.length, 0);
  input.open(assert.ifError);
  move();
});

test('direct steps bypass acceleration for alignment and ordinary movement', () => {
  const device = tv();
  const input = device.input;
  input.open(assert.ifError, [1280, 720], false);
  input.pointer({ align: { x: 20, y: 30 } }, assert.ifError);
  input.pointer({ move: { dx: 95, dy: -20 } }, assert.ifError);
  assert.deepEqual(
    Buffer.concat(
      device.writes.map((w) => {
        return w.bytes;
      })
    )
      .toString()
      .match(/dx:-?\d+\ndy:-?\d+/g),
    ['dx:0\ndy:1', 'dx:-1280\ndy:-720', 'dx:20\ndy:30', 'dx:95\ndy:-20']
  );
});

test('direct re-entry after Tab tolerates a lost first horizontal delta', () => {
  const { input, writes, tick } = tv();
  input.open(assert.ifError, [1920, 1080], false);
  input.button('tab', assert.ifError);
  tick();
  input.retire();
  input.open(assert.ifError, [1920, 1080], false);
  input.pointer({ align: { x: 0, y: 300 } }, assert.ifError, 0);
  let x = 960;
  let y = 540;
  let first = true;
  for (const [, dx, dy] of writes[0].bytes.toString().matchAll(/dx:(-?\d+)\ndy:(-?\d+)/g)) {
    x = Math.max(0, x + (first ? 0 : Number(dx)));
    y = Math.max(0, y + Number(dy));
    first = false;
  }
  assert.deepEqual([x, y], [0, 300]);
});

test('jitter behind a key preserves clipped destinations at clicks and scrolls', () => {
  const { input, writes, failures } = tv();
  input.open(assert.ifError, [1280, 720], false);
  input.pointer({ align: { x: 1200, y: 30 } }, assert.ifError, 0);
  writes.shift().ack();
  input.beginKey();
  const move = (dx, dy = 0) => input.pointer({ move: { dx, dy } }, assert.ifError, 0);
  for (let i = 0; i < 500; i++) {
    move(1, i % 2 ? 1 : -1);
  }
  move(-10);
  input.pointer({ click: true }, assert.ifError, 2);
  move(-20, -60);
  move(1, 5);
  input.pointer({ scroll: { dx: 0, dy: 1 } }, assert.ifError, 0);
  move(50, -10);
  move(-1, 1);
  assert.equal(writes.length, 0);
  input.endKey('refused');
  assert.deepEqual(failures, []);
  const frames = Buffer.concat(writes.map((w) => w.bytes)).toString();
  assert.deepEqual(frames.match(/type:click|type:\w+\ndx:-?\d+\ndy:-?\d+/g), [
    'type:move\ndx:69\ndy:0',
    'type:click',
    'type:move\ndx:-19\ndy:-25',
    'type:scroll\ndx:0\ndy:1',
    'type:move\ndx:28\ndy:-4',
  ]);
});

test('unaligned jitter behind a key preserves edge clipping without a known start', () => {
  const { input, writes, failures } = tv();
  input.open(assert.ifError, [1280, 720], false);
  input.beginKey();
  const move = (dx, dy) => input.pointer({ move: { dx, dy } }, assert.ifError, 0);
  for (let i = 0; i < 500; i++) {
    move(1, i % 2 ? 1 : -1);
  }
  move(-10, 0);
  input.pointer({ click: true }, assert.ifError, 2);
  for (let i = 0; i < 500; i++) {
    move(-1, i % 2 ? -1 : 1);
  }
  input.pointer({ scroll: { dx: 0, dy: 1 } }, assert.ifError, 0);
  move(1500, -900);
  move(-20, 30);
  input.pointer({ click: true }, assert.ifError, 3);
  assert.equal(writes.length, 0);
  input.endKey('applied');
  assert.deepEqual(failures, []);
  const frames = Buffer.concat(writes.map((w) => w.bytes)).toString();
  for (const [start, expected] of [
    [
      [0, 0],
      [
        [490, 1],
        [0, 1],
      ],
    ],
    [
      [640, 360],
      [
        [1130, 360],
        [630, 360],
      ],
    ],
    [
      [1280, 720],
      [
        [1270, 720],
        [770, 719],
      ],
    ],
  ]) {
    let [x, y] = start;
    const positions = [];
    for (const [, type, dx, dy] of frames.matchAll(/type:(\w+)(?:\ndx:(-?\d+)\ndy:(-?\d+))?/g)) {
      if (type !== 'move') {
        positions.push([x, y]);
      } else {
        x = Math.max(0, Math.min(1280, x + Number(dx)));
        y = Math.max(0, Math.min(720, y + Number(dy)));
      }
    }
    assert.deepEqual(positions, [...expected, [1260, 30]]);
  }
});

test('motion behind a key respects queued alignment and unaligned reversals', () => {
  const { input, writes } = tv();
  input.open(assert.ifError, [1280, 720], false);
  input.beginKey();
  const move = (dx) => input.pointer({ move: { dx, dy: 0 } }, assert.ifError, 0);
  move(-10);
  move(5);
  input.pointer({ align: { x: 2, y: 0 } }, assert.ifError, 0);
  move(-10);
  move(5);
  input.endKey('refused');
  assert.deepEqual(
    Buffer.concat(writes.map((w) => w.bytes))
      .toString()
      .match(/dx:-?\d+/g),
    ['dx:-10', 'dx:5', 'dx:0', 'dx:-1280', 'dx:2', 'dx:3']
  );
});

test('reopening drops queued entry and click but still waits for the outstanding key', () => {
  const device = tv();
  const input = device.input;
  let cancelled;
  input.beginKey();
  input.pointer({ align: { x: 0, y: 0 } }, assert.ifError, 0);
  input.pointer(
    { click: true },
    (err) => {
      cancelled = err;
    },
    4
  );
  input.open(assert.ifError);
  input.pointer({ move: { dx: -1, dy: 0 } }, assert.ifError, 0);
  assert.equal(device.writes.length, 0);
  input.endKey('applied');
  assert(cancelled);
  assert.equal(device.writes.length, 1);
  assert.equal(device.writes[0].bytes.toString('ascii', 4), 'type:move\ndx:-1\ndy:0\ndown:0\n\n');
});

test('accelerated webOS cursor follows entry, motion and first movement after Shift+Tab', () => {
  const { input, writes, tick } = tv();
  let x = 100;
  let y = 200;
  function send(payload) {
    input.pointer(payload, assert.ifError);
    const distance = [0, 1, 2, 5, 8, 11, 14, 18, 22, 27, 31, 36, 41, 46, 52, 58];
    const pixels = (n) => Math.sign(n) * distance[Math.min(15, Math.abs(n))];
    for (const { bytes, ack } of writes.splice(0)) {
      for (const [, dx, dy] of bytes.toString().matchAll(/dx:(-?\d+)\ndy:(-?\d+)/g)) {
        // The cursor can travel six pixels past the app's last visible hotspot.
        x = Math.max(0, Math.min(1920, x + pixels(dx)));
        y = Math.max(0, Math.min(1080, y + pixels(dy)));
      }
      ack();
    }
  }
  send({ align: { x: 1919, y: 700 } });
  assert.equal(y, 700);
  send({ move: { dx: -605, dy: -380 } });
  assert.deepEqual([x, y], [1314, 320]);
  input.button('shifttab', assert.ifError);
  tick();
  tick();
  assert.equal(writes.length, 0, 'typing must not wake the pointer');
  x = 960;
  y = 540;
  send({ move: { dx: 1, dy: 1 } });
  assert.deepEqual([x, y], [1315, 321]);
  send({ move: { dx: -10, dy: 15 } });
  assert.deepEqual([x, y], [1305, 336]);
});

function delayedKeys(input) {
  const replies = [];
  const controls = vm.runInNewContext(
    `${fs.readFileSync(require.resolve('../bridge/tv/controls.js'), 'utf8')}\ncreateControls`,
    { process }
  );
  const control = controls((uri, payload, done) => {
    if (uri.endsWith('/sendKeyCode')) {
      return replies.push(done);
    }
    if (uri.endsWith('/getForegroundAppInfo')) {
      return done(null, { foregroundAppInfo: [] });
    }
    if (uri.endsWith('/registerRemoteKeyboard')) {
      return done(null, { subscribed: true });
    }
    assert(uri.endsWith('/getForegroundWindowInfo'));
    done(null, {
      windows: [{ windowType: '_WEBOS_WINDOW_TYPE_CARD', appId: 'org.litefin.app' }],
    });
  }, input);
  return { replies, control };
}

test('motion and click wait for both native writes and recover once', () => {
  const { input, writes } = tv();
  const { control, replies } = delayedKeys(input);
  input.pointer({ align: { x: 970, y: 540 } }, assert.ifError);
  writes.shift().ack();
  control('text', { text: 'a', replace: 0 }, assert.ifError);
  control('playpause', null, assert.ifError);
  input.pointer({ move: { dx: 1, dy: 1 } }, assert.ifError);
  input.pointer({ click: true }, assert.ifError);
  assert.equal(writes.length, 0);
  replies[1](null, { returnValue: true });
  assert.equal(writes.length, 0);
  replies[0](null, { returnValue: true });
  assert.equal(writes.length, 2);
  // Wake at center + (0, 1), then webOS maps a 5-step X delta to 11 pixels.
  assert.deepEqual(writes[0].bytes.toString().match(/dx:-?\d+\ndy:-?\d+/g), [
    'dx:0\ndy:1',
    'dx:5\ndy:0',
  ]);
  assert.equal(writes[1].bytes.toString('ascii', 4), 'type:click\n\n');
});

test('refused native key releases motion without recovery; close discards waiting clicks', () => {
  const { input, writes } = tv();
  const { control, replies } = delayedKeys(input);
  control('playpause', null, assert);
  input.pointer({ move: { dx: 1, dy: 0 } }, assert.ifError);
  assert.equal(writes.length, 0);
  replies.shift()(null, { returnValue: false });
  assert.equal(writes.shift().bytes.toString('ascii', 4), 'type:move\ndx:1\ndy:0\ndown:0\n\n');
  control('playpause', null, assert.ifError);
  let failed;
  input.pointer({ click: true }, (err) => (failed = err));
  input.close();
  replies.shift()(null, { returnValue: true });
  assert(failed);
  assert.equal(writes.length, 0);
});

test('cancelling a queued click preserves motion and a newer click', () => {
  const { input, writes } = tv();
  const { control, replies } = delayedKeys(input);
  control('playpause', null, assert.ifError);
  let cancelled;
  input.pointer({ click: true }, (err) => (cancelled = err), 11);
  input.pointer({ move: { dx: 2, dy: 0 } }, assert.ifError, 0);
  input.pointer({ click: true }, assert.ifError, 12);
  input.cancelClick(11);
  replies.shift()(null, { returnValue: true });
  assert(cancelled);
  assert.equal(writes.length, 2);
  assert.match(writes[0].bytes.toString(), /type:move/);
  assert.match(writes[1].bytes.toString(), /type:click/);
});

test('drag flags cannot send button presses', () => {
  const { input, writes } = tv();
  input.pointer({ move: { dx: 1, dy: 2, down: true }, down: true, up: true }, assert.ifError);
  assert.equal(writes[0].bytes.toString('ascii', 4), 'type:move\ndx:1\ndy:2\ndown:0\n\n');
});

test('a stalled socket fails instead of queuing stale motion', () => {
  const { input, socket, writes, failures } = tv();
  socket.bufferSize = 65535;
  let error;
  input.pointer({ move: { dx: 1, dy: 0 } }, (e) => (error = e));
  assert.equal(writes.length, 0);
  assert.equal(failures.length, 1);
  assert(error);
});

test('Pong echoes binary Ping across upgrade head and split reads', () => {
  const { socket, writes } = tv('arm', true, Buffer.from([0x89, 3, 0xff]));
  socket.emit('data', Buffer.from([0, 1, 0x89, 0]));
  assert.equal(writes.length, 2);
  const pong = writes[0].bytes;
  assert.deepEqual([...pong.slice(0, 2)], [0x8a, 0x83]);
  assert.deepEqual([...pong.slice(6).map((b, i) => b ^ pong[2 + i])], [255, 0, 1]);
  assert.deepEqual([...writes[1].bytes.slice(0, 2)], [0x8a, 0x80]);
});

test('reserved WebSocket opcodes stop pointer input', () => {
  for (const op of [3, 4, 5, 6, 7, 11, 12, 13, 14, 15]) {
    const { socket, failures, writes } = tv('arm', true);
    socket.emit('data', Buffer.from([0x80 | op, 0, 0x89, 0]));
    assert.equal(failures.length, 1, `opcode ${op}`);
    assert.equal(writes.length, 0, 'must not answer a subsequent Ping');
  }
});

test('Close stops input and prevents late click success', () => {
  const { socket, input, writes, failures } = tv('arm', true);
  let pending;
  let next;
  input.pointer({ click: true }, (e) => (pending = e));
  socket.emit('data', Buffer.from([0x81, 2, 0x88, 0, 0x88]));
  assert.equal(failures.length, 0);
  socket.emit('data', Buffer.from([2, 3, 232]));
  assert.equal(failures.length, 1);
  writes[0].ack();
  input.pointer({ click: true }, (e) => (next = e));
  assert(pending && next);
});

{
  const { input, socket, writes, failures } = tv();
  let ack;
  input.pointer(
    { move: { dx: 5, dy: -18 }, click: true, scroll: { dx: -2, dy: 1 } },
    (e) => (ack = e)
  );
  const bytes = Buffer.concat(writes.map((w) => w.bytes));
  let pos = 0;
  for (const command of [
    'type:move\ndx:3\ndy:-7\ndown:0\n\n',
    'type:click\n\n',
    'type:scroll\ndx:-2\ndy:1\n\n',
  ]) {
    assert.equal(bytes.readUInt32BE(pos), command.length);
    pos += 4;
    assert.equal(bytes.toString('ascii', pos, pos + command.length), command);
    pos += command.length;
  }
  assert.equal(pos, bytes.length);
  assert.equal(ack, undefined);
  writes.pop().ack();
  assert.equal(ack, null);
  socket.emit('error', new Error('lost'));
  socket.emit('close');
  assert.equal(failures.length, 1);
}

{
  const { input, writes } = tv('arm', true);
  input.pointer({ click: true }, assert.ifError);
  const frame = writes[0].bytes;
  assert.equal(frame[0], 0x81);
  assert.equal(frame[1], 0x80 | 12);
  assert.equal(
    frame
      .slice(6)
      .map((b, i) => b ^ frame[2 + (i % 4)])
      .toString(),
    'type:click\n\n'
  );
  input.close();
}

function key(time, code, value) {
  return [
    [time, 1, code, value],
    [time, 0, 0, 0],
  ];
}
{
  const { input, events, tick } = tv('arm64');
  let result;
  input.button('shifttab', (e) => (result = e));
  tick();
  assert.equal(result, undefined);
  tick();
  assert.equal(result, null);
  assert.deepEqual(events, [
    ...key(0, 42, 1),
    ...key(80, 15, 1),
    ...key(130, 15, 0),
    ...key(130, 42, 0),
  ]);
}
for (const tabHeld of [false, true]) {
  const { input, events, tick, failures } = tv();
  let cancelled;
  input.button('shifttab', (e) => (cancelled = e));
  if (tabHeld) {
    tick();
  }
  input.close();
  tick();
  assert(cancelled);
  assert.deepEqual(failures, []);
  assert.deepEqual(events, [
    ...key(0, 42, 1),
    ...(tabHeld ? [...key(80, 15, 1), ...key(80, 15, 0)] : []),
    ...key(tabHeld ? 80 : 0, 42, 0),
  ]);
}
// LG IR_KEY_BACK navigates back; Linux KEY_BACK (158) dismisses instead.
for (const [name, code] of Object.entries({
  left: 105,
  right: 106,
  up: 103,
  down: 108,
  ok: 28,
  back: 412,
  home: 773,
  input: 241,
  delete: 111,
  pageup: 104,
  pagedown: 109,
  red: 398,
  green: 399,
  yellow: 400,
  blue: 401,
  tab: 15,
})) {
  const { input, events, tick } = tv();
  input.button(name, assert.ifError);
  tick();
  assert.deepEqual(events, [...key(0, code, 1), ...key(50, code, 0)]);
}
