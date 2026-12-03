import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { WebSocket } from 'ws';
import { STATE_DELTA_VERSION, StateReceiver } from '../game/shared/stateDelta.js';

const base = process.env.ARK_COLLECT_URL;

async function api(route, { organizer, participant, body } = {}) {
  const response = await fetch(base + '/api/collect' + route, {
    method: body === undefined ? 'GET' : 'POST',
    headers: {
      ...(organizer ? { 'X-Collect-Organizer': organizer } : {}),
      ...(participant ? { 'X-Collect-Participant': participant } : {}),
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  return { status: response.status, value: await response.json() };
}

async function until(check) {
  for (let attempt = 0; attempt < 200; attempt++) {
    const result = await check();
    if (result) return result;
    await delay(25);
  }
  assert.fail('Expected protocol state did not arrive');
}

async function client(context, reconnectToken) {
  const url = new URL('/ws', base);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(url), messages = [], publicViews = [], receiver = new StateReceiver();
  context.after(() => ws.terminate());
  const send = message => ws.send(JSON.stringify(message));
  ws.on('message', bytes => {
    const message = JSON.parse(bytes);
    messages.push(message);
    if (message.t === 'm.state') {
      const { message: view } = receiver.receive(message);
      if (view?.t === 'm.public') publicViews.push(view);
    }
    if (message._collect) {
      const { seq, epoch } = message._collect;
      send({ t: 'collect.seen', seq, epoch });
    }
  });
  await once(ws, 'open');
  const wait = predicate => until(() => messages.findLast(predicate));
  let nextRid = 0;
  const request = async (type, fields = {}) => {
    const rid = ++nextRid, meta = messages.findLast(message => message._collect)?._collect;
    if (meta && type.startsWith('g.')) {
      send({ t: 'collect.decision', rid, action: type, decision: {
        decisionId: 'proof-' + rid, decisionSeq: meta.seq, decisionEpoch: meta.epoch, matchId: meta.matchId, invokedAt: Date.now(),
      } });
    }
    send({ t: type, ...fields, rid });
    return wait(message => message.rid === rid);
  };
  send({ t: 'hello', name: 'Proof', delta: STATE_DELTA_VERSION, ...(reconnectToken ? { token: reconnectToken } : {}) });
  return { ws, wait, request, publicViews, welcome: await wait(message => message.t === 'welcome') };
}

test('automatic preview admits and reconnects humans, decodes state and protects partial capture', { skip: !base, timeout: 60000 }, async t => {
  const host = await client(t), guest = await client(t);
  for (const data of ['null', '[]', '{"t":"unknown"}', '{broken']) host.ws.send(data);
  assert.equal((await host.request('ping', { c: Date.now() })).t, 'pong');
  assert.equal((await host.request('room.create', { mode: 'coop', difficulty: 'NORMAL' })).t, 'ok');
  const room = await host.wait(message => message.t === 'room.state');
  const { collectionId: id, organizerKey: organizer } = room._collect.access;
  assert.equal((await guest.request('room.join', { code: room.code })).t, 'ok');
  const joined = await guest.wait(message => message.t === 'room.state');
  const { key: participant, participantId } = joined._collect.access;
  assert.equal(joined._collect.access.collectionId, id);
  assert.equal(Object.hasOwn(joined._collect.access, 'organizerKey'), false);
  const plugin = await host.request('room.setPlugins', { plugins: [{ id: 'proof-plugin', version: '1.0.0' }] });
  assert.equal(plugin.t, 'error');
  assert.match(plugin.detail, /vanilla server-combat/);
  assert.equal((await host.request('room.setMode', { modeId: 'script_proof' })).t, 'error');
  assert.equal((await guest.request('room.ready', { ready: true })).t, 'ok');
  assert.equal((await host.request('room.start')).t, 'ok');
  const opening = await guest.wait(message => message.t === 'm.state' && message.kind === 'm.public');
  const matchId = opening._collect.matchId;
  assert.equal(opening.full.phase, 'INFO_CHECK');
  assert.equal(guest.publicViews[0].combatMode, 'server');

  const guestClosed = once(guest.ws, 'close');
  guest.ws.terminate();
  await guestClosed;
  const resumed = await client(t, guest.welcome.token);
  assert.equal(resumed.welcome.playerId, guest.welcome.playerId);
  const rejoined = await resumed.wait(message => message.t === 'room.state');
  assert.equal(rejoined._collect.access.participantId, participantId);
  assert.notEqual(rejoined._collect.epoch, opening._collect.epoch);
  const resync = await resumed.wait(message => message.t === 'm.state' && message.kind === 'm.public');
  assert.equal(resync._collect.matchId, matchId);
  assert.equal(resync.full.phase, 'INFO_CHECK');
  assert.equal((await resumed.request('g.infoReady', { setupRevision: 999 })).t, 'error');
  const timeline = seat => `/${id}/timeline?match=${matchId}&seat=${seat}`;
  const raw = await api(timeline(1), { participant });
  assert.equal(raw.status, 200);
  assert(raw.value.some(row => row.kind === 'frame' && row.message.t === 'm.state'));
  const decoded = await api(timeline(1) + '&state=decoded', { participant });
  assert.equal(decoded.status, 200);
  assert(decoded.value.some(row => row.kind === 'frame' && row.message?.t === 'm.public' && row.message.phase === 'INFO_CHECK'));
  assert.equal((await api(timeline(0) + '&state=decoded', { participant })).status, 403);
  assert.equal((await api(`/${id}/export`, { participant, body: { profile: 'all-human' } })).status, 403);
  assert.deepEqual((await api('')).value, []);
  assert.deepEqual((await api(`/${id}`)).value.matches, []);
  const unrelated = await api('', { body: { label: 'Different organizer' } });
  assert.equal((await api(timeline(1), { organizer: unrelated.value.organizerKey })).status, 403);

  assert.equal((await resumed.request('g.leave')).t, 'ok');
  assert.equal((await host.request('g.leave')).t, 'ok');
  const sealed = await until(async () => {
    const { value } = await api(`/${id}`, { organizer });
    return value.matches[0]?.status !== 'recording' && value;
  });
  assert.equal(sealed.matches.length, 1);
  assert.equal(sealed.matches[0].status, 'partial');
  assert.equal(sealed.matches[0].complete, false);
  assert.equal(sealed.matches[0].victory, null);
  const exported = await api(`/${id}/export`, { organizer, body: { profile: 'all-human' } });
  assert.equal(exported.status, 200);
  assert.equal(exported.value.quality.samples, 0);
});
