import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync, sign } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { once } from 'node:events';
import { WebSocket } from 'ws';
import { Net } from '../game/public/js/net.js';
import { startServer } from '../game/server/index.js';
import { Match } from '../game/server/match/Match.js';
import { VirtualScheduler } from '../game/server/match/scheduler.js';
import { Battle } from '../game/server/sim/Battle.js';
import { installProbe } from '../arknights/collect/probe.mjs';
import { Collections, decodeCaptureFrames } from '../arknights/collect/store.mjs';
import { Collector } from '../arknights/collect/server.mjs';
import { createPreviewServer } from '../arknights/replay/server.mjs';

function signer() {
  const keys = generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
  return {
    config: { t: 'p2p.config', enabled: true, epoch: 'route', publicKey: keys.publicKey.export({ format: 'jwk' }) },
    frame(seq, deliverySeq, round) {
      const payload = JSON.stringify({ t: 'm.public', round, phase: 'PREP', serverNow: 1000 + deliverySeq,
        deliveryEpoch: 'room-stream', deliverySeq });
      const signature = sign('sha256', Buffer.from(JSON.stringify(['route', seq, payload])),
        { key: keys.privateKey, dsaEncoding: 'ieee-p1363' }).toString('base64');
      return { t: 'p2p.frame', epoch: 'route', seq, payload, signature };
    },
  };
}

test('decoded timeline applies relayed WebSocket snapshots and skips stale direct and relay deliveries', () => {
  const { config, frame } = signer();
  const direct = (deliverySeq, round) => ({ t: 'm.public', round, phase: 'PREP', serverNow: 1000 + deliverySeq,
    deliveryEpoch: 'room-stream', deliverySeq });
  const raw = [config, direct(1, 1), frame(1, 3, 3), direct(2, 2), { ...frame(1, 3, 3), fallback: true },
    { t: 'm.state', kind: 'm.public', seq: 1, full: direct(2, 2) },
    { t: 'm.state', kind: 'm.public', seq: 2, base: 1, patch: [[['deliverySeq'], 4], [['round'], 4]] }]
    .map((message, index) => ({ kind: 'frame', participantId: 'participant', epoch: 'socket', eventId: String(index), message }));
  const original = structuredClone(raw);
  const decoded = decodeCaptureFrames(raw);
  assert.deepEqual(decoded.filter(row => row.message?.t === 'm.public').map(row => [row.eventId, row.message.round]),
    [['1', 1], ['2', 3], ['6', 4]]);
  assert.deepEqual(raw, original);
});

test('decoded timeline places each action after its own peer snapshot at a shared socket watermark', () => {
  const { config, frame } = signer();
  const event = { participantId: 'guest', epoch: 'socket', matchId: 'match' };
  const watch = (deliverySeq, decisionSeq) => ({ ...event, kind: 'request', message: { t: 'g.watch' },
    decision: { decisionEpoch: 'socket', decisionSeq, decisionSocketSeq: 13,
      publicDelivery: { epoch: 'room-stream', seq: deliverySeq } } });
  const rows = [
    { ...event, kind: 'frame', clientSeq: 13, message: config },
    { ...event, kind: 'frame', transport: 'peer', clientSeq: 14, afterSeq: 13, message: frame(1, 7, 7) },
    watch(7, 14),
    { ...event, kind: 'frame', transport: 'peer', clientSeq: 15, afterSeq: 13, message: frame(2, 8, 8) },
    watch(8, 15),
  ];
  let round;
  const actionRounds = [];
  for (const row of decodeCaptureFrames(rows)) {
    if (row.message?.t === 'm.public') round = row.message.round;
    if (row.kind === 'request') actionRounds.push(round);
  }
  assert.deepEqual(actionRounds, [7, 8]);
});

test('export repairs a persisted peer watermark that predates the private frame', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ark-collect-watermark-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const store = new Collections(root), { id } = store.create('peer watermark');
  const event = { participantId: 'guest', playerId: 'p_guest', epoch: 'socket', matchId: 'match', seat: 0 };
  const append = row => store.append(id, 'players', { ...event, ...row });
  store.match(id, { id: 'match', roomCode: 'TEST', seats: [event] });
  const { config, frame } = signer(), action = { t: 'g.watch', fieldId: 'field' };
  append({ kind: 'frame', clientSeq: 31, message: config });
  append({ kind: 'frame', transport: 'peer', afterSeq: 31, clientSeq: 32, message: frame(1, 7, 7) });
  append({ kind: 'frame', clientSeq: 34, message: { t: 'm.private', playerId: event.playerId, funds: 17 } });
  append({ kind: 'request', requestId: 'watch', source: 'human', message: action, flushSeq: 34,
    decision: { matchId: 'match', decisionEpoch: 'socket', decisionSeq: 32, decisionSocketSeq: 34,
      publicDelivery: { epoch: 'room-stream', seq: 7 } } });
  append({ kind: 'ack', requestId: 'watch', status: 'accepted' });
  store.append(id, 'verification', { ...event, kind: 'handled', requestId: 'watch', status: 'accepted', action });
  store.finish(id, 'match', { victory: false, errors: 0 });
  const ref = store.export(id, 'all-human');
  assert.equal(ref.quality.samples, 1, JSON.stringify(ref.quality.exclusions));
  const sample = JSON.parse(fs.readFileSync(path.join(ref.path, 'samples.jsonl'), 'utf8'));
  assert.equal(sample.observation.own.funds, 17);
  assert.equal(sample.decisionSeq, 34);
});

test('probe reports a verified data-channel delivery before its listener sends an action', async t => {
  const { config, frame } = signer();
  const sent = [];
  class PeerConnection {
    constructor() { this.connectionState = 'connected'; }
    close() {}
  }
  const net = new Net({ p2p: { RTCPeerConnection: PeerConnection } });
  net.playerId = 'guest';
  net.ws = { readyState: 1, send: text => sent.push(JSON.parse(text)) };
  net.status = 'online';
  t.after(() => net.peers.reset());
  installProbe(net);
  net._onMessage(JSON.stringify({ ...config, relayId: 'relay', peers: ['relay', 'guest'],
    _collect: { seq: 10, epoch: 'socket', matchId: 'match' } }));
  const channel = { label: 'public-state', readyState: 'open', close() {} };
  net.peers.links.get('relay').pc.ondatachannel({ channel });
  net.on('m.public', () => net.send('g.ready', { ready: true }));
  const sendPeer = async packet => {
    channel.onmessage({ data: JSON.stringify(packet) });
    await net.peers.incoming;
  };
  const signed = frame(1, 2, 2);
  await sendPeer({ ...signed, payload: frame(1, 3, 3).payload });
  await sendPeer(signed);
  await sendPeer(signed);
  net._onMessage(JSON.stringify({ ...signed, _collect: { seq: 11, epoch: 'socket', matchId: 'match' } }));
  const captured = sent.filter(message => ['collect.peer', 'collect.decision', 'g.ready'].includes(message.t));
  assert.deepEqual(captured.map(message => message.t), ['collect.peer', 'collect.decision', 'g.ready']);
  assert.deepEqual(captured[0], { t: 'collect.peer', epoch: 'socket', afterSeq: 10, frame: signed });
  assert.deepEqual(captured[1].decision.publicDelivery, { epoch: 'room-stream', seq: 2 });
});

async function waitFor(check) {
  for (let attempt = 0; attempt < 240; attempt++) {
    const result = await check();
    if (result) return result;
    await delay(25);
  }
  assert.fail('Expected capture protocol event was not delivered');
}

async function socketClient(port, name) {
  const ws = new WebSocket(`ws://127.0.0.1:${port}/ws`), messages = [];
  const send = body => ws.send(JSON.stringify(body));
  ws.on('message', data => {
    const message = JSON.parse(data);
    messages.push(message);
    if (message._collect) send({ t: 'collect.seen', epoch: message._collect.epoch, seq: message._collect.seq });
  });
  await once(ws, 'open');
  let nextRid = 0;
  const request = async (type, fields = {}, decision = null) => {
    const rid = ++nextRid;
    if (decision) send({ t: 'collect.decision', rid, action: type, decision });
    send({ t: type, ...fields, rid });
    return waitFor(() => messages.find(message => message.rid === rid));
  };
  send({ t: 'hello', name });
  await waitFor(() => messages.find(message => message.t === 'welcome'));
  return { messages, send, request };
}

test('collector exports a peer decision at the latest private watermark and decodes each public copy once', { timeout: 180000 }, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ark-collect-peer-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const collector = new Collector(root, { automatic: true });
  class ClockedMatch extends Match {
    constructor(opts) { super({ ...opts, scheduler: new VirtualScheduler() }); }
  }
  const upstream = await startServer({ host: '127.0.0.1', port: 0, quiet: true, studio: false,
    assetIndex: false, seedFn: () => 17, versions: { enabled: ['act2autochess'], default: 'act2autochess' },
    MatchClass: collector.matchClass(ClockedMatch, Battle) });
  upstream.lobby.peerRelay.enabled = true;
  upstream.lobby.peerRelay.iceServers = [];
  const proxy = createPreviewServer({ upstream, collector, root });
  proxy.listen(0, '127.0.0.1');
  await once(proxy, 'listening');
  t.after(async () => {
    collector.close();
    proxy.destroyConnections();
    proxy.closeAllConnections();
    await Promise.all([upstream.close(), new Promise(resolve => proxy.close(resolve))]);
  });
  const { port } = proxy.address();
  const host = await socketClient(port, 'Host');
  const guest = await socketClient(port, 'Guest');
  const ok = async (client, type, fields, decision) => {
    const response = await client.request(type, fields, decision);
    assert.equal(response.t, 'ok', `${type}: ${response.code ?? ''}`);
  };
  await ok(host, 'p2p.enable', { enabled: true });
  await ok(guest, 'p2p.enable', { enabled: true });
  await ok(host, 'room.create', { mode: 'coop', difficulty: 'NORMAL' });
  const room = await waitFor(() => host.messages.find(message => message.t === 'room.state'));
  await ok(guest, 'room.join', { code: room.code });
  await ok(guest, 'room.ready', { ready: true });
  await ok(host, 'room.start');
  const initial = await waitFor(() => guest.messages.find(message => message.t === 'm.public' && message.phase === 'INFO_CHECK'));
  const matchId = initial._collect.matchId;
  const plan = await waitFor(() => guest.messages.findLast(message => message.t === 'p2p.config' && message.enabled && message._collect?.matchId === matchId));
  await ok(host, 'p2p.ready', { epoch: plan.epoch, ready: true, seq: 0 });
  await ok(guest, 'p2p.ready', { epoch: plan.epoch, ready: true, seq: 0 });
  const anchor = guest.messages.findLast(message => message._collect)._collect;
  const { _collect, ...publicView } = initial;
  upstream.lobby.broadcastRoom(upstream.lobby.rooms.get(room.code), { ...publicView, round: 7 });
  const relay = await waitFor(() => host.messages.find(message => message.t === 'p2p.frame' && message.epoch === plan.epoch));
  const { _collect: hostMeta, ...signed } = relay;
  assert.equal(hostMeta.matchId, matchId);
  assert.equal(guest.messages.some(message => message.t === 'p2p.frame' && message.epoch === plan.epoch), false);
  const { deliveryEpoch, deliverySeq } = JSON.parse(signed.payload);
  const { collectionId, organizerKey } = room._collect.access;
  const endpoint = `http://127.0.0.1:${port}/api/collect/${collectionId}`;
  const headers = { 'X-Collect-Organizer': organizerKey };
  const get = async route => {
    const response = await fetch(endpoint + route, { headers });
    assert.equal(response.status, 200);
    return response.json();
  };
  const timeline = seat => `/timeline?match=${matchId}&seat=${seat}`;
  const witness = { t: 'collect.peer', epoch: anchor.epoch, afterSeq: anchor.seq, frame: signed };
  guest.send({ ...witness, frame: { ...signed, payload: signed.payload.replace('"round":7', '"round":6') } });
  guest.send(witness);
  guest.send(witness);
  const receipt = await waitFor(async () => (await get(timeline(1))).find(row => row.transport === 'peer'));
  const own = guest.messages.findLast(message => message.t === 'm.private');
  const { _collect: ownMeta, ...privateView } = own;
  upstream.lobby.sendToPlayer(upstream.lobby.rooms.get(room.code), own.playerId, { ...privateView, funds: 123 });
  const privateFrame = await waitFor(() => guest.messages.find(message => message.t === 'm.private' && message.funds === 123));
  const privateSeq = privateFrame._collect.seq;
  assert.ok(privateSeq > receipt.clientSeq);
  const decision = { matchId, decisionSeq: privateSeq, decisionEpoch: ownMeta.epoch,
    publicDelivery: { epoch: deliveryEpoch, seq: deliverySeq } };
  await ok(guest, 'g.infoReady', { setupRevision: initial.setupRevision }, decision);
  await waitFor(() => guest.messages.find(message => message.t === 'p2p.frame' && message.epoch === plan.epoch));
  const guestRaw = await get(timeline(1));
  const receipts = guestRaw.filter(row => row.transport === 'peer');
  assert.equal(receipts.length, 1);
  assert.deepEqual(receipts[0].message, signed);
  const request = guestRaw.find(row => row.kind === 'request' && row.message.t === 'g.infoReady');
  assert.equal(request.decision.decisionSeq, privateSeq);
  for (const seat of [0, 1]) {
    const decoded = await get(timeline(seat) + '&state=decoded');
    assert.equal(decoded.filter(row => row.message?.t === 'm.public' && row.message.round === 7).length, 1);
  }
  assert.deepEqual(await get(timeline(1)), guestRaw);
  await ok(guest, 'g.leave');
  await ok(host, 'g.leave');
  const exported = await fetch(endpoint + '/export', { method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
    body: JSON.stringify({ profile: 'all-human' }) });
  assert.equal(exported.status, 200);
  const ref = await exported.json();
  assert.equal(ref.quality.samples, 1);
  const sample = JSON.parse(fs.readFileSync(path.join(ref.path, 'samples.jsonl'), 'utf8'));
  assert.equal(sample.observation.public.round, 7);
  assert.equal(sample.observation.own.funds, 123);
  assert.equal(sample.decisionSeq, privateSeq);
  assert.equal(sample.observationEventIds[0], receipts[0].eventId);
  assert.equal(sample.observationEventIds[1], guestRaw.find(row => row.clientSeq === privateSeq).eventId);
});
