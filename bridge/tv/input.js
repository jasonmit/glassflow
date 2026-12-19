function createInput(luna, fatal, held) {
  'use strict';
  const fs = require('node:fs');
  const crypto = require('node:crypto');
  let socket;
  let request;
  let opening;
  let ready = false;
  let closed = false;
  let ws = false;
  let keyboard;
  let timer;
  let pending;
  let retry;
  let retryIndex = 0;
  const retryDelays = [50, 150, 450, 1350];
  // Linux evdev key codes for the LGE Network Input device.
  const keys = {
    left: 105,
    right: 106,
    up: 103,
    down: 108,
    ok: 28,
    back: 412,
    pageup: 104,
    pagedown: 109,
    delete: 111,
    // LG remote codes are the TV's XKB keycodes minus 8.
    home: 773,
    input: 241, // IR_KEY_TV_VIDEO
    red: 398,
    green: 399,
    yellow: 400,
    blue: 401,
    tab: 15,
    shifttab: 15,
  };
  const eventSize = /64/.test(process.arch) ? 24 : 16;
  const endian = require('node:os').endianness();
  let size;
  let x;
  let y;
  let compensate;
  // A key from a previous helper can suppress the first horizontal delta.
  let recovery = 'sweep';
  let keyWrites = 0;
  /**
   * @typedef {{x: number, y: number}} Point
   * @typedef {{dx: number, dy: number}} Delta
   * @typedef {{align?: Point, move?: Delta, scroll?: Delta, click?: boolean}} PointerPayload
   * @typedef {{x: number[], y: number[]}} RelativePath
   * @typedef {object} QueuedPointer
   * @property {number} id Zero for streams that need no reply.
   * @property {PointerPayload} payload
   * @property {CommandDone} done
   * @property {number} [deadline] Dispatch cutoff in process.uptime() seconds.
   * @property {Point|null} target Clipped destination, or null in relative mode.
   * @property {RelativePath} [path] Turning points and endpoint for each axis.
   * @property {{payload: PointerPayload, deadline?: number}[]} [extraTicks]
   */
  /** @type {QueuedPointer[]} */
  const waiting = [];
  const POINTER_LIMIT = 128;
  const WHEEL_BATCH = 64;

  function screenSize() {
    // The UI plane need not be fb0. Panel and multi-buffer sizes can mislead.
    const root = '/sys/class/graphics';
    let devices;
    const fallback = [1920, 1080];
    try {
      devices = fs.readdirSync(root);
    } catch {
      devices = ['fb0'];
    }
    let found;
    for (const file of ['mode', 'modes']) {
      for (const device of devices) {
        if (!/^fb\d+$/.test(device)) {
          continue;
        }
        let mode;
        try {
          mode = fs.readFileSync(`${root}/${device}/${file}`, 'utf8').trim();
        } catch {
          continue;
        }
        // Accept a mode list only if it contains a single known UI mode.
        const match = /^(?:[A-Z]:)?(1280x720|1920x1080)[pi]?(?:-[\d.]+)?$/.exec(mode);
        if (!match) {
          continue;
        }
        if (found && found !== match[1]) {
          return fallback;
        }
        found = match[1];
      }
      if (found) {
        return found === '1280x720' ? [1280, 720] : fallback;
      }
    }
    return fallback;
  }

  function recoverKeys() {
    if (!pending && held.length) {
      return releaseHeld();
    }
  }

  // Luna can reset the cursor before acknowledging a key.
  function beginKey() {
    const stuck = recoverKeys();
    if (stuck) {
      return stuck;
    }
    keyWrites++;
  }

  function endKey(outcome) {
    // Overlapping keys can finish out of order. Uncertainty wins until
    // the next sweep; a refusal alone never changes the cursor.
    if (outcome === 'uncertain') {
      recovery = 'sweep';
    }
    if (outcome === 'applied' && !recovery) {
      recovery = 'center';
    }
    keyWrites--;
    flush();
  }

  function flush() {
    while (!keyWrites && !api.editing && waiting.length) {
      const event = waiting.shift();
      if (event.target && event.payload.move) {
        event.payload = { move: { dx: event.target.x - x, dy: event.target.y - y } };
      }
      pointer(event.payload, event.done, event.id, event.deadline, event.path);
      if (event.extraTicks) {
        for (const { payload, deadline } of event.extraTicks) {
          pointer(payload, event.done, 0, deadline);
        }
      }
    }
  }

  function findKeyboard() {
    const devices = fs.readFileSync('/proc/bus/input/devices', 'utf8').split(/\n\n+/);
    for (const device of devices) {
      if (!/^N: Name="LGE Network Input"/m.test(device)) {
        continue;
      }
      const match = /^H: Handlers=.*\b(event\d+)\b/m.exec(device);
      if (match) {
        return fs.openSync(`/dev/input/${match[1]}`, 'r+');
      }
    }
    /** @type {NodeJS.ErrnoException} */
    const missing = new Error('LGE Network Input keyboard not found');
    missing.code = 'ENODEV';
    throw missing;
  }

  function key(code, value) {
    // Native timeval, type, code, value; the second zero record is SYN_REPORT.
    const pair = Buffer.alloc(2 * eventSize);
    pair[`writeUInt16${endian}`](1, eventSize - 8);
    pair[`writeUInt16${endian}`](code, eventSize - 6);
    pair[`writeInt32${endian}`](value, eventSize - 4);
    try {
      if (fs.writeSync(keyboard, pair, 0, pair.length, null) !== pair.length) {
        throw new Error('Incomplete keyboard event');
      }
    } catch (error) {
      // The key event may have reached webOS without its SYN_REPORT.
      recovery = 'sweep';
      error.outcome = 'uncertain';
      if (error.code === 'ENODEV') {
        const stale = keyboard;
        keyboard = undefined;
        fs.closeSync(stale);
      }
      throw error;
    }
    if (value && !recovery) {
      recovery = 'center';
    }
  }

  function releaseHeld() {
    let error;
    for (let i = held.length - 1; i >= 0; i--) {
      try {
        // A removed device never recovers on the old fd. Rediscover
        // only for outstanding releases; never replay a press.
        if (keyboard === undefined) {
          if (closed) {
            break;
          }
          keyboard = findKeyboard();
        }
        key(held[i], 0);
        held.splice(i, 1);
      } catch (e) {
        error = e;
        error.outcome = 'uncertain';
        if (keyboard === undefined) {
          break;
        }
      }
    }
    // Only unconfirmed key-ups survive. Cancel any idle retry before another press.
    if (!error) {
      clearTimeout(retry);
      retry = null;
      retryIndex = 0;
    } else if (!closed && !retry && retryIndex < retryDelays.length) {
      retry = setTimeout(() => {
        retry = null;
        releaseHeld();
      }, retryDelays[retryIndex++]);
    }
    return error;
  }

  function release(error) {
    clearTimeout(timer);
    // Retry only unconfirmed key-ups. Never replay a key-down.
    const failed = releaseHeld();
    if (failed) {
      error = releaseHeld() || error;
    }
    const done = pending;
    pending = null;
    if (done) {
      done(error || null, !error);
    }
  }

  function cancelButton() {
    if (!pending) {
      return;
    }
    /** @type {CommandError} */
    const error = new Error('Button cancelled');
    error.outcome = 'uncertain';
    release(error);
  }

  function button(name, done, deadline) {
    if (!ready || pending) {
      return done(new Error('Keyboard unavailable or busy'));
    }
    if (typeof name !== 'string' || !Object.hasOwn(keys, name)) {
      return done(new Error('Unknown button'));
    }
    const stuck = releaseHeld();
    if (stuck) {
      return done(stuck);
    }
    pending = done;
    function press(code, delay, next) {
      if (deadline !== undefined && process.uptime() >= deadline) {
        /** @type {CommandError} */
        const error = new Error('Button expired');
        error.outcome = held.length ? 'uncertain' : 'expired';
        return release(error);
      }
      held.push(code);
      try {
        key(code, 1);
      } catch (e) {
        return release(e);
      }
      timer = setTimeout(next, delay);
    }
    function tap() {
      press(keys[name], 50, release);
    }
    if (name === 'shifttab') {
      press(42, 80, tap); // Hold KEY_LEFTSHIFT before tapping Tab.
    } else {
      tap();
    }
  }

  function close(error) {
    if (closed) {
      return;
    }
    closed = true;
    ready = false;
    clearTimeout(retry);
    error ||= new Error('Input closed');
    release(error);
    while (waiting.length) {
      waiting.shift().done(error);
    }
    if (keyboard !== undefined) {
      fs.closeSync(keyboard);
    }
    if (request) {
      request.abort();
    }
    if (socket) {
      socket.destroy();
    }
    if (opening) {
      opening(error);
    }
  }

  function lost(error) {
    if (closed) {
      return;
    }
    const connected = ready;
    error ||= new Error('Pointer socket lost');
    close(error);
    if (connected) {
      fatal(error);
    }
  }

  function connected() {
    if (closed) {
      return;
    }
    ready = true;
    const done = opening;
    opening = null;
    done(null, size);
  }

  function write(bytes, done) {
    function complete(error) {
      if (error) {
        lost(error);
      }
      if (done) {
        done(error || (closed ? new Error('Pointer closed') : null), !closed);
      }
    }
    if (socket.bufferSize + bytes.length > 65536) {
      return complete(new Error('Pointer write backlog exceeded'));
    }
    socket.write(bytes, complete);
  }

  function watchFrames(head) {
    let rest = Buffer.alloc(0);
    function receive(chunk) {
      if (closed) {
        return;
      }
      rest = rest.length ? Buffer.concat([rest, chunk]) : chunk;
      while (!closed && rest.length >= 2) {
        const op = rest[0] & 15;
        let size = rest[1];
        let start = 2;
        // No extensions, server masks or large messages on this input channel.
        if (
          rest[0] & 112 || // RSV1–3 must be clear.
          size >= 127 ||
          (op >= 3 && op <= 7) ||
          op >= 11 ||
          // Control frames must set FIN and carry at most 125 bytes.
          (op >= 8 && (!(rest[0] & 128) || size > 125))
        ) {
          return lost(new Error('Invalid pointer frame'));
        }
        if (size === 126) {
          if (rest.length < 4) {
            return;
          }
          size = rest.readUInt16BE(2);
          start = 4;
        }
        if (rest.length < start + size) {
          return;
        }
        const body = rest.slice(start, start + size);
        rest = rest.slice(start + size);
        if (op === 8) {
          write(masked(8, body));
          return lost(new Error('Pointer WebSocket closed'));
        }
        if (op === 9) {
          write(masked(10, body)); // Pong echoes the ping payload.
        }
      }
    }
    if (head?.length) {
      receive(head);
    }
    if (!closed) {
      socket.on('data', receive);
    }
  }

  function attach(client, head) {
    socket = client;
    socket.on('error', lost);
    socket.on('close', () => {
      lost();
    });
    if (!ws) {
      return socket.once('connect', connected);
    }
    watchFrames(head);
    connected();
  }

  function upgrade(path) {
    const { URL } = require('node:url');
    const url = new URL(path);
    const nonce = crypto.randomBytes(16).toString('base64');
    const accept = crypto
      .createHash('sha1')
      .update(`${nonce}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
      .digest('base64');
    request = require(url.protocol === 'wss:' ? 'node:https' : 'node:http').request({
      hostname: url.hostname,
      port: url.port,
      path: url.pathname + url.search,
      agent: false,
      headers: {
        Connection: 'Upgrade',
        Upgrade: 'websocket',
        'Sec-WebSocket-Version': '13',
        'Sec-WebSocket-Key': nonce,
      },
    });
    request.on('error', lost);
    request.on('response', (res) => {
      res.resume();
      lost(new Error(`Pointer upgrade refused: ${res.statusCode}`));
    });
    request.on('upgrade', (res, client, head) => {
      request = null;
      if (closed || res.statusCode !== 101 || res.headers['sec-websocket-accept'] !== accept) {
        client.destroy();
        return lost(new Error('Invalid pointer upgrade'));
      }
      attach(client, head);
    });
    request.end();
  }

  function retire() {
    cancelButton();
    // Keep the socket and outstanding key barrier, not the previous session's events.
    while (waiting.length) {
      const event = waiting.shift();
      event.done(event.id === 0 ? null : new Error('Pointer session ended'), false);
    }
    return releaseHeld();
  }

  function open(done, override, compensateMotion) {
    if (closed || opening) {
      return done(new Error('Input opening or closed'));
    }
    size = override || screenSize();
    compensate = compensateMotion !== false;
    x = y = null;
    function unavailable(reason, temporary) {
      opening = null;
      // Replacing this helper would forget any unconfirmed key-ups.
      if (temporary || held.length) {
        return done(null, reason, 'skipped');
      }
      done(new Error(reason));
    }
    if (ready) {
      return retire() ? unavailable('Keyboard release pending') : done(null, size);
    }
    opening = done;
    // On cold boot this request creates the LGE Network Input keyboard.
    luna('com.webos.service.networkinput/getPointerInputSocket', {}, (error, reply) => {
      if (closed) {
        return;
      }
      const path = reply?.socketPath;
      if (error || typeof path !== 'string' || !path) {
        return unavailable(error ? error.message : 'Missing pointer socket', true);
      }
      if (keyboard === undefined) {
        try {
          keyboard = findKeyboard();
        } catch (e) {
          return unavailable(
            `Keyboard unavailable: ${e.code || e.message}`,
            e.code === 'ENOENT' || e.code === 'ENODEV'
          );
        }
      }
      if (releaseHeld()) {
        return unavailable('Keyboard release pending');
      }
      try {
        ws = /^wss?:\/\//.test(path);
        if (ws) {
          upgrade(path);
        } else {
          attach(require('node:net').connect(path));
        }
      } catch (e) {
        lost(e);
      }
    });
  }

  function masked(op, body) {
    // Commands and control frames fit the short WebSocket header.
    const bytes = Buffer.alloc(body.length + 6);
    bytes[0] = 0x80 | op;
    bytes[1] = 0x80 | body.length;
    crypto.randomBytes(4).copy(bytes, 2);
    body.copy(bytes, 6);
    for (let i = 0; i < body.length; i++) {
      bytes[i + 6] ^= bytes[2 + (i % 4)];
    }
    return bytes;
  }

  function frame(text) {
    if (ws) {
      return masked(1, Buffer.from(text));
    }
    const bytes = Buffer.alloc(text.length + 4);
    bytes.writeUInt32BE(text.length, 0);
    bytes.write(text, 4);
    return bytes;
  }

  function delta(n) {
    return Number.isInteger(n) && Math.abs(n) <= 65535;
  }

  function motion(type, point) {
    if (!point || !delta(point.dx) || !delta(point.dy)) {
      throw new Error('Invalid pointer event');
    }
    const suffix = type === 'move' ? '\ndown:0' : '';
    return frame(`type:${type}\ndx:${point.dx}\ndy:${point.dy}${suffix}\n\n`);
  }

  // Measured per-axis webOS pointer acceleration. Larger steps saturate at 58 px.
  const pixels = [0, 1, 2, 5, 8, 11, 14, 18, 22, 27, 31, 36, 41, 46, 52, 58];
  function step(distance) {
    let n = pixels.length - 1;
    while (pixels[n] > Math.abs(distance)) {
      n--;
    }
    return distance < 0 ? -n : n;
  }

  function movePixels(parts, dx, dy) {
    if (!compensate) {
      if (dx || dy) {
        parts.push(motion('move', { dx, dy }));
      }
      return;
    }
    while (dx || dy) {
      const sx = step(dx);
      const sy = step(dy);
      parts.push(motion('move', { dx: sx, dy: sy }));
      dx -= sx < 0 ? -pixels[-sx] : pixels[sx];
      dy -= sy < 0 ? -pixels[-sy] : pixels[sy];
    }
  }

  function clip(value, extent) {
    return Math.max(0, Math.min(extent - 1, value));
  }

  // Until a path spans the screen, only its two extremes and endpoint
  // affect clipping. A full traversal erases the earlier motion entirely.
  function extendPath(path, step, extent) {
    const end = path[2] + step;
    const low = Math.min(path[0], path[1]);
    const high = Math.max(path[0], path[1]);
    if (end - low >= extent) {
      return [0, extent, extent];
    }
    if (high - end >= extent) {
      return [0, -extent, -extent];
    }
    if (end > high) {
      return [low, end, end];
    }
    if (end < low) {
      return [high, end, end];
    }
    return [path[0], path[1], end];
  }

  function position(parts, payload, path) {
    const [width, height] = size;
    let fromX = x;
    let fromY = y;
    if (payload.move && (!delta(payload.move.dx) || !delta(payload.move.dy))) {
      throw new Error('Invalid movement');
    }
    if (payload.align) {
      if (!delta(payload.align.x) || !delta(payload.align.y)) {
        throw new Error('Invalid entry');
      }
      x = payload.align.x;
      y = payload.align.y;
    } else if (x === null) {
      // Without an entry sweep there is no absolute target to clamp or restore.
      if (path) {
        const { x: px, y: py } = path;
        movePixels(parts, px[0], py[0]);
        movePixels(parts, px[1] - px[0], py[1] - py[0]);
        movePixels(parts, px[2] - px[1], py[2] - py[1]);
      } else if (payload.move) {
        movePixels(parts, payload.move.dx, payload.move.dy);
      }
      return;
    }
    // webOS can drop the first X delta after a key, even on re-entry.
    if (recovery) {
      parts.push(motion('move', { dx: 0, dy: 1 }));
    }
    if (payload.align || recovery === 'sweep') {
      fromX = x < width / 2 ? 0 : width;
      fromY = y < height / 2 ? 0 : height;
      movePixels(parts, fromX ? width : -width, fromY ? height : -height);
    } else if (recovery === 'center') {
      fromX = Math.floor(width / 2);
      fromY = Math.floor(height / 2) + 1;
    }
    if (payload.move) {
      x += payload.move.dx;
      y += payload.move.dy;
    }
    x = clip(x, width);
    y = clip(y, height);
    movePixels(parts, x - fromX, y - fromY);
  }

  function cancelClick(id) {
    for (let i = 0; i < waiting.length; i++) {
      if (waiting[i].id === id && waiting[i].payload.click) {
        waiting.splice(i, 1)[0].done(new Error('Click cancelled'));
        return;
      }
    }
  }

  function enqueue(payload, done, id, deadline) {
    const last = waiting.at(-1);
    let target = last ? last.target : x === null ? null : { x, y };
    let path;
    if (payload.align) {
      target = { x: clip(payload.align.x, size[0]), y: clip(payload.align.y, size[1]) };
    }
    if (payload.move) {
      const { dx, dy } = payload.move;
      if (!delta(dx) || !delta(dy)) {
        return done(new Error('Invalid movement'));
      }
      const prev = id === 0 && last?.id === 0 && last.payload.move;
      if (target) {
        // Clip each step, but only send the final destination between actions.
        target = { x: clip(target.x + dx, size[0]), y: clip(target.y + dy, size[1]) };
      } else if (id === 0) {
        path = {
          x: extendPath(prev ? last.path.x : [0, 0, 0], dx, size[0]),
          y: extendPath(prev ? last.path.y : [0, 0, 0], dy, size[1]),
        };
      }
      if (prev) {
        last.target = target;
        last.path = path;
        return done(null, true);
      }
    }
    // A burst occupies bounded groups while a key write blocks the socket.
    // Check each deadline at dispatch, including reversals within a group.
    if (payload.scroll && id === 0 && last?.id === 0 && last.payload.scroll) {
      last.extraTicks ??= [];
      if (last.extraTicks.length < WHEEL_BATCH - 1) {
        last.extraTicks.push({ payload, deadline });
        return;
      }
    }
    if (waiting.length >= POINTER_LIMIT) {
      const error = new Error('Pointer backlog exceeded during key write');
      lost(error);
      return done(error);
    }
    waiting.push({
      id,
      payload,
      done,
      deadline,
      target,
      path,
    });
  }

  /**
   * @param {PointerPayload} payload
   * @param {CommandDone} done
   * @param {number} id
   * @param {number} [deadline]
   * @param {RelativePath} [path]
   */
  function pointer(payload, done, id, deadline, path) {
    if (!ready) {
      return done(new Error('Pointer unavailable'));
    }
    if (deadline !== undefined && process.uptime() >= deadline) {
      return done(null, 'Pointer command expired', 'expired');
    }
    if (!payload || !(payload.align || payload.move || payload.click || payload.scroll)) {
      return done(new Error('Invalid pointer payload'));
    }
    // IME edits delay only clicks and the motion following those clicks.
    if (keyWrites || (api.editing && (payload.click || waiting.length))) {
      return enqueue(payload, done, id, deadline);
    }
    const parts = [];
    try {
      position(parts, payload, path);
      // Keep the aligned destination but never send a modified click or
      // kill the helper that still owns the failed release on stream input.
      if (recoverKeys()) {
        return done(null, 'Keyboard release pending', 'skipped');
      }
      // Only consume recovery when the aligned frames can actually be sent.
      if (x !== null) {
        recovery = null;
      }
      if (payload.click === true) {
        parts.push(frame('type:click\n\n'));
      }
      if (payload.scroll !== undefined) {
        parts.push(motion('scroll', payload.scroll));
      }
    } catch (e) {
      return done(e);
    }
    if (!parts.length) {
      return done(null, true);
    }
    write(Buffer.concat(parts), done);
  }

  const api = {
    open,
    pointer,
    button,
    cancelButton,
    editing: false,
    flush,
    recoverKeys,
    cancelClick,
    beginKey,
    endKey,
    retire,
    close,
  };
  return api;
}
