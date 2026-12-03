import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { WebSocket } from 'ws';
import { STATE_DELTA_VERSION } from '../game/shared/stateDelta.js';
import { startServer } from '../game/server/index.js';
import { Match } from '../game/server/match/Match.js';
import { VirtualScheduler } from '../game/server/match/scheduler.js';
import { Battle } from '../game/server/sim/Battle.js';
import { Collector } from '../arknights/collect/server.mjs';
import { createPreviewServer } from '../arknights/replay/server.mjs';

test('annotation page labels an action from the last decoded public delta', { skip: !process.env.ARK_CHROME, timeout: 60000 }, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ark-collect-browser-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const collector = new Collector(root, { automatic: true });
  const server = http.createServer(async (req, res) => {
    if (!(await collector.http(req, res, new URL(req.url, 'http://localhost').pathname))) {
      res.writeHead(404).end();
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(async () => {
    collector.close();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  });
  const url = `http://127.0.0.1:${server.address().port}`;
  const response = await fetch(url + '/api/collect', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ label: 'Delta annotation' }) });
  assert.equal(response.status, 201);
  const { id, organizerKey } = await response.json();
  collector.store.match(id, { id: 'm-test', roomCode: 'TEST', matchNo: 1, seats: [{ seat: 0, playerId: 'human', isBot: false }] });
  const append = row => collector.store.append(id, 'players', { matchId: 'm-test', seat: 0, epoch: 'test', ...row });
  append({ kind: 'frame', clientSeq: 1, message: { t: 'm.state', kind: 'm.public', seq: 1,
    full: { t: 'm.public', round: 1, phase: 'ROUND_START' } } });
  append({ kind: 'frame', clientSeq: 2, message: { t: 'm.state', kind: 'm.public', seq: 2,
    base: 1, patch: [[['round'], 2], [['phase'], 'PREP']] } });
  append({ kind: 'request', requestId: 'ready', message: { t: 'g.ready', ready: true } });
  const { default: puppeteer } = await import('puppeteer-core');
  const browser = await puppeteer.launch({ executablePath: process.env.ARK_CHROME, headless: true,
    pipe: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(10000);
  await page.evaluateOnNewDocument((collectionId, key) => localStorage.setItem('ark-organizer:' + collectionId, key), id, organizerKey);
  await page.goto(url + '/collect', { waitUntil: 'domcontentloaded' });
  await page.waitForSelector('.seat-actions button');
  await page.click('.seat-actions button');
  await page.waitForSelector('#start option');
  assert.equal(await page.$eval('#start option', option => option.textContent), 'R2 PREP · g.ready');
});

test('two native matches on one connection decode the second timeline from the first match baseline', { timeout: 90000 }, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ark-collect-delta-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const collector = new Collector(root, { automatic: true });
  const schedulers = [];
  class ClockedMatch extends Match {
    constructor(opts) {
      const scheduler = new VirtualScheduler();
      super({ ...opts, scheduler, journal: false });
      schedulers.push(scheduler);
    }
  }
  const previousTestMode = process.env.SP_TEST_MODE;
  process.env.SP_TEST_MODE = 'force';
  let upstream;
  try {
    upstream = await startServer({ port: 0, host: '127.0.0.1', quiet: true, studio: false, assetIndex: false,
      seedFn: () => 17, versions: { enabled: ['act2autochess'], default: 'act2autochess' },
      MatchClass: collector.matchClass(ClockedMatch, Battle) });
  } finally {
    if (previousTestMode === undefined) delete process.env.SP_TEST_MODE;
    else process.env.SP_TEST_MODE = previousTestMode;
  }
  const proxy = createPreviewServer({ upstream, root, collector });
  proxy.listen(0, '127.0.0.1');
  await once(proxy, 'listening');
  t.after(async () => {
    collector.close();
    proxy.destroyConnections();
    proxy.closeAllConnections();
    await Promise.all([upstream.close(), new Promise(resolve => proxy.close(resolve))]);
  });
  const port = proxy.address().port;
  const ws = new WebSocket(`ws://127.0.0.1:${port}/ws`);
  const messages = [];
  ws.on('message', data => messages.push(JSON.parse(data)));
  await once(ws, 'open');
  const waitFor = async predicate => {
    for (let attempt = 0; attempt < 200; attempt++) {
      const message = messages.find(predicate);
      if (message) return message;
      await delay(25);
    }
    assert.fail(`Missing reply after ${messages.map(message => message.t).join(', ')}`);
  };
  let nextRid = 0;
  const request = async (type, fields = {}) => {
    const rid = ++nextRid;
    ws.send(JSON.stringify({ t: type, ...fields, rid }));
    const reply = await waitFor(message => message.rid === rid);
    assert.equal(reply.t, 'ok', `${type} ${reply.code ?? ''} ${reply.detail ?? ''}`);
  };
  ws.send(JSON.stringify({ t: 'hello', name: 'Delta replay', delta: STATE_DELTA_VERSION }));
  await waitFor(message => message.t === 'welcome');
  await request('room.create', { mode: 'solo', difficulty: 'NORMAL', test: true });
  const room = await waitFor(message => message.t === 'room.state');
  const { collectionId, organizerKey } = room._collect.access;
  await request('room.start');
  const first = await waitFor(message => message.t === 'm.state' && message.full?.phase === 'INFO_CHECK');
  const firstMatch = first._collect.matchId;
  await request('g.infoReady', { setupRevision: first.full.setupRevision });
  schedulers[0].advance(1000);
  await request('g.test', { cmd: 'phase', args: { name: 'battleCheck' } });
  await request('g.test', { cmd: 'lp', args: { value: 0 } });
  await request('g.test', { cmd: 'round', args: { round: 2 } });
  assert.equal((await waitFor(message => message.t === 'm.result')).reason, 'eliminated');
  await waitFor(message => message.t === 'room.state' && !message.inMatch && message._collect.seq > first._collect.seq);
  await request('room.start');
  const second = await waitFor(message => message.t === 'm.state' && message._collect.matchId && message._collect.matchId !== firstMatch);
  assert.equal(second._collect.epoch, first._collect.epoch);
  assert(messages.some(message => message.t === 'm.state' && message.seq === second.base && message._collect.matchId === firstMatch));
  const timeline = `http://127.0.0.1:${port}/api/collect/${collectionId}/timeline?match=${second._collect.matchId}&seat=0`;
  const headers = { 'X-Collect-Organizer': organizerKey };
  const readTimeline = async suffix => {
    const response = await fetch(timeline + suffix, { headers });
    assert.equal(response.status, 200);
    return response.json();
  };
  const raw = await readTimeline('');
  const rawOpening = raw.find(row => row.clientSeq === second._collect.seq);
  assert.equal(rawOpening.message.t, 'm.state');
  const decoded = await readTimeline('&state=decoded');
  const opening = decoded.find(row => row.eventId === rawOpening.eventId);
  assert.equal(opening.message.t, 'm.public');
  assert.equal(opening.message.phase, 'INFO_CHECK');
  assert(decoded.every(row => row.matchId === second._collect.matchId && row.seat === 0));
  assert.deepEqual(await readTimeline(''), raw);
});
