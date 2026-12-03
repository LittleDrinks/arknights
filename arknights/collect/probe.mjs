// Installed on the original Net instance before main.js boots. Never changes Session/Net semantics.
export function installProbe(net, credentials = null) {
  if (net.__collectProbe) return net.__collectProbe;
  const state = { seq: 0, epoch: null, matchId: null, decisions: new Map(), active: null };
  net.__collectProbe = state;
  if (credentials) {
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    net.url = `${scheme}//${location.host}/ws?collection=${encodeURIComponent(credentials.collectionId)}&participant=${encodeURIComponent(credentials.key)}`;
  }
  let receivingSocket = false, peerFrame = null, publicDelivery = null;
  const accept = net.peers.accept;
  net.peers.accept = function(frame, generation) {
    const previous = peerFrame;
    peerFrame = receivingSocket ? null : frame;
    try { return accept.call(this, frame, generation); }
    finally { peerFrame = previous; }
  };
  const emit = net._emit;
  net._emit = function(type, message) {
    if (type === 'm.public') {
      publicDelivery = typeof message.deliveryEpoch === 'string' && Number.isSafeInteger(message.deliverySeq) && message.deliverySeq > 0
        ? { epoch: message.deliveryEpoch, seq: message.deliverySeq } : null;
      if (peerFrame && state.matchId && this.ws?.readyState === 1) {
        this.ws.send(JSON.stringify({ t: 'collect.peer', epoch: state.epoch, afterSeq: state.seq,
          frame: { t: 'p2p.frame', epoch: peerFrame.epoch, seq: peerFrame.seq,
            payload: peerFrame.payload, signature: peerFrame.signature } }));
      }
    }
    return emit.call(this, type, message);
  };
  const receive = net._onMessage;
  net._onMessage = function(data) {
    let meta;
    try { meta = JSON.parse(data)?._collect; } catch { /* non-JSON */ }
    if (meta) {
      if (state.epoch !== meta.epoch || state.matchId !== meta.matchId) publicDelivery = null;
      Object.assign(state, { seq: meta.seq, epoch: meta.epoch, matchId: meta.matchId });
    }
    if (meta?.access) {
      const { organizerKey, ...access } = meta.access;
      try {
        sessionStorage.setItem('ark-collection', JSON.stringify(access));
        localStorage.setItem('ark-participant:' + access.collectionId, JSON.stringify(access));
        if (organizerKey) localStorage.setItem('ark-organizer:' + access.collectionId, organizerKey);
      } catch { /* recording continues if browser storage is unavailable */ }
    }
    let result;
    const previous = receivingSocket;
    receivingSocket = true;
    try { result = receive.call(this, data); }
    finally { receivingSocket = previous; }
    if (meta && this.ws?.readyState === 1) {
      this.ws.send(JSON.stringify({ t: 'collect.seen', seq: meta.seq, epoch: meta.epoch }));
    }
    return result;
  };
  const next = net._nextRid;
  net._nextRid = function() { const rid = next.call(this); if (state.active) state.decisions.set(rid, state.active); if (state.decisions.size > 512) state.decisions.delete(state.decisions.keys().next().value); return rid; };
  const stamp = () => ({ decisionId: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`, decisionSeq: state.seq,
    decisionEpoch: state.epoch, matchId: state.matchId, invokedAt: Date.now(),
    ...(publicDelivery ? { publicDelivery } : {}) });
  const request = net.request;
  net.request = function(t, fields, opts) {
    state.active = stamp();
    try { return request.call(this, t, fields, opts); } finally { state.active = null; }
  };
  const send = net.send;
  net.send = function(t, fields) {
    state.active = stamp(); try { return send.call(this, t, fields); } finally { state.active = null; }
  };
  const raw = net._sendRaw;
  net._sendRaw = function(message) {
    const decision = state.decisions.get(message.rid) || state.active;
    if (decision && this.ws?.readyState === 1 && (message.t.startsWith('g.') || message.t.startsWith('b.') || message.t === 'room.loadout')) {
      this.ws.send(JSON.stringify({ t: 'collect.decision', rid: message.rid, action: message.t, decision }));
      state.decisions.delete(message.rid);
    }
    return raw.call(this, message);
  };
  return state;
}
