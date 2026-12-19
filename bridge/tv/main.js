(function () {
  'use strict';
  const { execFile } = require('node:child_process');
  let fragment = '';
  let stopping = false;
  let children = [];
  // Reset replaces the device handles, not the TV's physical key state.
  const held = [];
  let input = createInput(luna, fatal, held);
  let control = createControls(luna, input, editing);
  let textId;
  let buttonId;
  let deferred;

  // The desktop serializes focus commands, but can cancel its wait on exit.
  // Preserve one successor until the actual Luna write settles.
  function editing(active) {
    input.editing = active;
    if (active) {
      return;
    }
    input.flush();
    if (deferred) {
      const next = deferred;
      deferred = null;
      dispatch(next.line);
    }
  }

  function luna(uri, payload, done) {
    const owner = input;
    function unconfirmed(message) {
      /** @type {CommandError} */
      const error = new Error(message);
      error.outcome = 'uncertain';
      done(error);
    }
    const child = execFile(
      'luna-send',
      ['-n', '1', `luna://${uri}`, JSON.stringify(payload)],
      { timeout: 2000, killSignal: 'SIGKILL' },
      (error, stdout) => {
        let value;
        if (stopping || owner !== input) {
          return;
        }
        children.splice(children.indexOf(child), 1);
        if (error) {
          return unconfirmed('Luna request failed');
        }
        try {
          value = JSON.parse(stdout);
        } catch {
          return unconfirmed('Invalid Luna response');
        }
        if (!value) {
          return unconfirmed('Missing Luna response');
        }
        if (value.returnValue === false) {
          return done(new Error(value.errorText || 'Luna request refused'), value);
        }
        done(null, value);
      }
    );
    children.push(child);
  }

  function reset() {
    const previous = input;
    input = createInput(luna, fatal, held);
    control = createControls(luna, input, editing);
    deferred = null;
    textId = buttonId = undefined;
    for (const child of children) {
      child.kill('SIGKILL');
    }
    children = [];
    previous.close();
  }

  function stop(code) {
    if (stopping) {
      return;
    }
    stopping = true;
    for (const child of children) {
      child.kill('SIGKILL');
    }
    input.close();
    process.exit(code);
  }

  function fatal() {
    stop(1);
  }
  process.stdout.on('error', fatal);
  process.stdin.on('error', fatal);
  process.on('SIGTERM', fatal);
  process.on('SIGHUP', fatal);
  process.stdin.setEncoding('utf8');
  process.stdin.on('end', () => {
    stop(0);
  });
  process.stdin.on('data', (chunk) => {
    // readline also emits the final unterminated fragment at EOF.
    const records = (fragment + chunk).split('\n');
    fragment = records.pop();
    for (const line of records) {
      if (stopping) {
        break;
      }
      dispatch(line);
    }
  });

  function sendReply({ id, op }, error, value, outcome) {
    if (id === 0) {
      if (error) {
        fatal();
      }
      return;
    }
    const result = error ? String(error.message || error) : value;
    const reply = {
      id,
      outcome: outcome || (error ? error.outcome || 'refused' : 'applied'),
      value: result ?? null,
    };
    if (op === 'ping' || op === 'ready') {
      reply.uptime = process.uptime();
    }
    process.stdout.write(`${JSON.stringify(reply)}\n`);
  }

  // Return true when the command has already completed or must wait.
  function handleFocus({ id, op, value }, line, done) {
    if (
      deferred &&
      (op === 'leave' ||
        op === 'retire' ||
        ((op === 'cancelText' || op === 'cancelButton') && value === deferred.id))
    ) {
      deferred.done(null, 'Cancelled before dispatch', 'skipped');
      deferred = null;
    }
    if (op === 'cancelText' && value !== textId) {
      done(null);
      return true;
    }
    if (input.editing && (op === 'text' || op === 'button')) {
      if (deferred) {
        done(new Error('Focus command pending'));
      } else {
        deferred = { id, line, done };
      }
      return true;
    }
    if (op === 'text') {
      textId = id;
    }
    if (op === 'button' || (op === 'pointer' && value.click)) {
      control('cancelText', null, () => {});
    }
    return false;
  }

  function execute({ id, op, value, deadline }, done) {
    switch (op) {
      case 'ping':
        return done(null, true);
      case 'retire':
        input.retire();
        return control('retire', null, done);
      case 'leave':
        input.retire();
        return control('cancelText', null, done);
      case 'open':
        return input.open(done, value?.size, value?.compensate);
      case 'pointer':
        return input.pointer(value, done, id, deadline);
      case 'cancelClick':
        input.cancelClick(value);
        return done(null);
      case 'button':
        if (buttonId !== undefined) {
          return done(new Error('Keyboard busy'));
        }
        buttonId = id;
        return input.button(value, done, deadline);
      case 'cancelButton':
        if (value === buttonId) {
          input.cancelButton();
        }
        return done(null);
      default:
        return control(op, value, done, deadline);
    }
  }

  function dispatch(line) {
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      return fatal();
    }
    if (typeof message?.id !== 'number' || typeof message.op !== 'string') {
      return fatal();
    }

    let owner = input;
    /** @type {CommandDone} */
    function done(error, value, outcome) {
      if (stopping || owner !== input) {
        return;
      }
      if (message.id === buttonId) {
        buttonId = undefined;
      }
      sendReply(message, error, value, outcome);
    }

    try {
      if (message.deadline !== undefined && process.uptime() >= message.deadline) {
        return done(null, 'Input expired in transit', 'expired');
      }
      if (message.op === 'reset') {
        try {
          reset();
        } catch {
          return fatal();
        }
        owner = input;
        return done(null);
      }
      if (!handleFocus(message, line, done)) {
        execute(message, done);
      }
    } catch (error) {
      done(error);
    }
  }
})();
