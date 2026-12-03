import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { WebSocket } from 'ws';
import { once } from 'node:events';
import { PlayerGame } from '../arknights/adapter/backend.mjs';
import { ROOT, startPreview } from '../arknights/replay/server.mjs';

test('a regulation preview and covenant player share a process without sharing season data', { timeout: 180000 }, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ark-season-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  fs.symlinkSync(path.join(ROOT, 'game'), path.join(root, 'game'), 'dir');
  const preview = await startPreview({ root, port: 0, host: '127.0.0.1', version: 'act3autochess@V3_1' });
  t.after(preview.close);
  const covenant = await PlayerGame.create({ root });
  t.after(() => covenant.close());
  const state = await covenant.reset({ seed: 1, difficulty: 'NORMAL' });
  assert.equal(state.version, 'act2autochess');
  assert.equal(state.public.modeId, 'mode_single_normal');
  assert.equal((await covenant.act({ type: 'confirm' })).accepted, true);
  assert.equal((await covenant.wait()).phase, 'BAND_DRAFT');

  const socket = new WebSocket(`ws://127.0.0.1:${preview.port}/ws`);
  t.after(() => socket.terminate());
  const messages = [];
  socket.on('message', data => messages.push(JSON.parse(data)));
  await once(socket, 'open');
  const waitFor = async predicate => {
    for (let attempt = 0; attempt < 200; attempt++) {
      const message = messages.find(predicate);
      if (message) return message;
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    assert.fail('Missing regulation preview reply');
  };
  const send = (type, fields = {}) => socket.send(JSON.stringify({ t: type, ...fields }));
  const request = async (type, rid, fields = {}) => {
    send(type, { ...fields, rid });
    assert.equal((await waitFor(message => message.rid === rid)).t, 'ok');
  };
  send('hello', { name: 'Probe' });
  await waitFor(message => message.t === 'welcome');
  await request('room.create', 1, { mode: 'solo', difficulty: 'NORMAL', version: 'act3autochess@V3_1' });
  const room = await waitFor(message => message.t === 'room.state');
  await request('room.contentReady', 2, { cs: room.content.cs });
  await request('room.start', 3);
  const briefing = await waitFor(message => message.t === 'm.public' && message.phase === 'INFO_CHECK');
  assert.equal(briefing.version, 'act3autochess@V3_1');
  assert.equal(briefing.modeId, 'mode_single_5');
  assert.equal(covenant.observe().public.modeId, 'mode_single_normal');
});
