/**
 * @typedef {'applied'|'expired'|'skipped'|'refused'|'uncertain'} CommandOutcome
 * @typedef {Error & {outcome?: CommandOutcome}} CommandError
 * @callback CommandDone
 * @param {CommandError|null} error
 * @param {unknown} [value]
 * @param {CommandOutcome} [outcome]
 */

function createControls(luna, input, editing) {
  'use strict';

  const ime = 'com.webos.service.ime/';
  const key = 'com.webos.service.networkinput/test/sendKeyCode';

  let activeEdit;
  let session = 0;

  function currentEdit(edit, done) {
    if (edit === activeEdit && (edit.deadline === undefined || process.uptime() < edit.deadline)) {
      return true;
    }
    /** @type {CommandError} */
    const error = new Error('Edit cancelled or expired');
    error.outcome = 'skipped';
    done(error);
    return false;
  }

  function write(uri, payload, done, edit) {
    if (edit && !currentEdit(edit, done)) {
      return;
    }
    const nativeKey = uri === key && input;
    if (nativeKey || (edit && input)) {
      const stuck = nativeKey ? input.beginKey() : input.recoverKeys();
      if (stuck) {
        return done(stuck);
      }
    }
    if (edit && editing) {
      editing(true);
    }
    luna(uri, payload, (error, reply) => {
      // A missing acknowledgement does not prove the TV ignored the key.
      const outcome =
        reply?.returnValue === false
          ? 'refused'
          : !error && reply?.returnValue === true
            ? 'applied'
            : 'uncertain';
      if (nativeKey) {
        input.endKey(outcome);
      }
      if (edit && editing) {
        editing(false);
      }
      if (outcome !== 'applied') {
        error ||= new Error(`TV did not confirm ${uri}`);
        error.outcome = outcome;
        return done(error);
      }
      if (edit) {
        edit.changed = true;
      }
      done(null, null);
    });
  }

  function powerState(raw) {
    if (typeof raw !== 'string') {
      return null;
    }
    const state = raw.toLowerCase().replace(/[\s_-]/g, '');
    if (['active', 'on', 'screensaver'].includes(state)) {
      return true;
    }
    const off = [
      'screenoff',
      'alwaysready',
      'alwaysondisplay',
      'activestandby',
      'standby',
      'suspend',
      'preparesuspend',
      'requestpoweroff',
      'poweroff',
      'off',
      'prepared',
      'processing',
    ];
    return off.includes(state) ? false : null;
  }

  function readiness(error, reply) {
    if (error || !reply || reply.returnValue === false) {
      return null;
    }
    if (powerState(reply['sub state']) === false) {
      return false;
    }
    return powerState(reply.state);
  }

  function ready(done) {
    luna('com.webos.service.tvpower/power2/getPowerState', {}, (error, reply) => {
      const state = readiness(error, reply);
      if (state !== null) {
        return done(null, state);
      }
      luna('com.webos.service.tvpower/power/getPowerState', {}, (err, old) => {
        done(null, readiness(err, old));
      });
    });
  }

  function integer(value, max) {
    return Number.isInteger(value) && value >= 0 && value <= max;
  }

  function audio(done) {
    luna('com.webos.service.audio/master/getVolume', {}, (error, reply) => {
      const status = !error && reply && reply.returnValue !== false && reply.volumeStatus;
      if (status && integer(status.volume, 100) && typeof status.muteStatus === 'boolean') {
        return done(null, { volume: status.volume, muted: status.muteStatus });
      }
      luna('com.webos.audio/getVolume', {}, (err, old) => {
        if (err) {
          return done(err);
        }
        if (
          !old ||
          old.returnValue === false ||
          !integer(old.volume, 100) ||
          typeof old.muted !== 'boolean'
        ) {
          return done(new Error('Unknown audio state'));
        }
        done(null, { volume: old.volume, muted: old.muted });
      });
    });
  }

  function volume(batch, deadline, done) {
    if (
      !batch ||
      !integer(batch.level, 100) ||
      (batch.step !== 1 && batch.step !== -1) ||
      !Array.isArray(batch.ages) ||
      batch.ages.length > 100
    ) {
      return done(new Error('Invalid volume batch'));
    }
    const remaining = deadline - process.uptime();
    const count = batch.ages.filter((age) => age < remaining).length;
    const target = Math.max(0, Math.min(100, batch.level + batch.step * count));
    if (target === batch.level) {
      return done(null, null, 'skipped');
    }
    write('com.webos.audio/setVolume', { volume: target }, (error) => {
      done(error, target);
    });
  }

  function playPause(deadline, done) {
    const owner = session;
    // LG players use KEY_PAUSE (119) and KEY_PLAY (207). HDMI-CEC toggles on play.
    function toggle(players, state, type) {
      const playing = players.some(
        (player) => player?.[state] === 'playing' && player[type] !== 'external input'
      );
      if (owner !== session || process.uptime() >= deadline) {
        return done(null, null, 'skipped');
      }
      write(key, { keyCode: playing ? 119 : 207 }, done);
    }
    luna('com.webos.media/getForegroundAppInfo', {}, (error, reply) => {
      if (
        !error &&
        reply &&
        reply.returnValue !== false &&
        Array.isArray(reply.foregroundAppInfo)
      ) {
        return toggle(reply.foregroundAppInfo, 'playState', 'type');
      }
      if (owner !== session || process.uptime() >= deadline) {
        return done(null, null, 'skipped');
      }
      luna('com.webos.service.acb/getForegroundAppInfo', {}, (err, result) => {
        if (owner !== session || process.uptime() >= deadline) {
          return done(null, null, 'skipped');
        }
        if (err || !result || result.returnValue === false || !Array.isArray(result.acbs)) {
          return done(new Error('Unknown playback state'));
        }
        toggle(result.acbs, 'playStateNow', 'playerType');
      });
    });
  }

  function typeIme(edit, done) {
    function insert(error) {
      if (error || !edit.text) {
        return done(error, null);
      }
      write(`${ime}insertText`, { text: edit.text }, done, edit);
    }
    if (edit.replace) {
      write(`${ime}deleteCharacters`, { count: edit.replace }, insert, edit);
    } else {
      insert(null);
    }
  }

  // Index is the Linux key code. Spaces pad unused slots; KEY_SPACE is 57.
  // Network input has no Shift modifier.
  const layout = "  1234567890-=  qwertyuiop[]  asdfghjkl;'` \\zxcvbnm,./";
  function typeKeys(edit, done) {
    const total = edit.replace + edit.text.length;
    if (total > 50) {
      return done(new Error('Too many key presses'));
    }
    // Check the entire edit before sending even the first Backspace.
    const codes = [];
    for (const ch of edit.text) {
      const code = ch === ' ' ? 57 : layout.indexOf(ch);
      if (code < 0) {
        return done(new Error('Unsupported keyboard character'));
      }
      codes.push(code);
    }
    let pos = 0;
    function next(error) {
      if (error || pos === total) {
        return done(error, null);
      }
      // Send KEY_BACKSPACE (14) once per character to replace.
      const code = pos < edit.replace ? 14 : codes[pos - edit.replace];
      pos++;
      write(key, { keyCode: code }, next, edit);
    }
    next(null);
  }

  function typeInApp(appId, edit, done) {
    if (appId === 'org.litefin.app') {
      return typeKeys(edit, done);
    }
    luna('com.webos.applicationManager/getAppInfo', { id: appId }, (err, reply) => {
      if (!currentEdit(edit, done)) {
        return;
      }
      // An unconfirmed lookup still means no edit was dispatched.
      const info = !err && reply && reply.returnValue !== false && reply.appInfo;
      if (
        !info ||
        info.type !== 'native' ||
        typeof info.main !== 'string' ||
        !info.main.trim() ||
        info.main.trim().toLowerCase() === 'cobalt'
      ) {
        return done(new Error('Unsupported typing target'));
      }
      typeKeys(edit, done);
    });
  }

  function text(edit, done) {
    if (
      !edit ||
      typeof edit.text !== 'string' ||
      edit.text.length > 500 ||
      !integer(edit.replace, 500)
    ) {
      return done(new Error('Invalid text edit'));
    }
    luna(`${ime}registerRemoteKeyboard`, { subscribe: true }, (error, reply) => {
      if (!currentEdit(edit, done)) {
        return;
      }
      const registration = error || reply?.returnValue === false ? null : reply;
      const widget = registration?.currentWidget;
      if (widget?.focus === true) {
        return typeIme(edit, done);
      }
      // Newer TVs can show the LG keyboard without reporting widget focus.
      luna('com.webos.surfacemanager/getForegroundWindowInfo', {}, (err, result) => {
        if (!currentEdit(edit, done)) {
          return;
        }
        const windows = !err && result && result.returnValue !== false && result.windows;
        if (!Array.isArray(windows)) {
          return done(new Error('Unknown foreground windows'));
        }
        if (windows.some((window) => window?.windowType === '_WEBOS_WINDOW_TYPE_KEYBOARD')) {
          return typeIme(edit, done);
        }
        const subscribed = registration?.subscribed === true && widget === undefined;
        if (!subscribed && widget?.focus !== false) {
          return done(new Error('Unknown keyboard focus'));
        }
        // Use the same snapshot for keyboard visibility and app identity.
        const card = windows.length === 1 && windows[0];
        if (
          !card ||
          card.windowType !== '_WEBOS_WINDOW_TYPE_CARD' ||
          typeof card.appId !== 'string' ||
          !card.appId.trim()
        ) {
          return done(new Error('Unknown foreground app'));
        }
        typeInApp(card.appId, edit, done);
      });
    });
  }

  return function control(op, value, done, deadline) {
    switch (op) {
      case 'ready':
        return ready(done);
      case 'audio':
        return audio(done);
      case 'volume':
        return volume(value, deadline, done);
      case 'mute':
        if (typeof value !== 'boolean') {
          return done(new Error('Invalid mute'));
        }
        return write('com.webos.audio/setMuted', { muted: value }, done);
      case 'playpause':
        return playPause(deadline, done);
      // LG IR_KEY_GOTONEXT, IR_KEY_GOTOPREV and IR_KEY_STOP.
      case 'next':
        return write(key, { keyCode: 814 }, done);
      case 'previous':
        return write(key, { keyCode: 813 }, done);
      case 'stop':
        return write(key, { keyCode: 128 }, done);
      case 'retire':
        session++;
        activeEdit = null;
        return done(null);
      case 'cancelText':
        activeEdit = null;
        return done(null);
      case 'text': {
        const edit = {
          text: value?.text,
          replace: value?.replace,
          deadline,
          changed: false,
        };
        activeEdit = edit;
        return text(edit, (error, result) => {
          // A failed insert after a successful deletion is not a skipped edit.
          if (error && edit.changed) {
            error.outcome = 'uncertain';
          }
          done(error, result);
        });
      }
      default:
        return done(new Error('Unknown control'));
    }
  };
}
