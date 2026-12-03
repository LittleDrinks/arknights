import { createPublicKey, verify } from 'node:crypto';

export function peerConfig(message) {
  if (message.enabled !== true || typeof message.epoch !== 'string') return null;
  try {
    return { epoch: message.epoch, key: createPublicKey({ format: 'jwk', key: message.publicKey }), seq: 0 };
  } catch {
    return null;
  }
}

export function verifiedPublic(frame, config) {
  if (!config || frame?.t !== 'p2p.frame' || frame.epoch !== config.epoch ||
      !Number.isSafeInteger(frame.seq) || frame.seq <= config.seq ||
      typeof frame.payload !== 'string' || frame.payload.length > 60 * 1024 ||
      typeof frame.signature !== 'string' || frame.signature.length > 128) return null;
  try {
    const payload = JSON.parse(frame.payload);
    if (payload?.t !== 'm.public' || Object.hasOwn(payload, 'rid') || !Number.isFinite(payload.serverNow) ||
        typeof payload.deliveryEpoch !== 'string' || !Number.isSafeInteger(payload.deliverySeq) || payload.deliverySeq < 1) return null;
    const signed = Buffer.from(JSON.stringify([frame.epoch, frame.seq, frame.payload]));
    return verify('sha256', signed, { key: config.key, dsaEncoding: 'ieee-p1363' },
      Buffer.from(frame.signature, 'base64')) ? payload : null;
  } catch {
    return null;
  }
}

export function acceptPublicDelivery(stream, message) {
  if (typeof message.deliveryEpoch === 'string' && Number.isSafeInteger(message.deliverySeq) && message.deliverySeq > 0) {
    if (message.deliveryEpoch === stream.deliveryEpoch && message.deliverySeq <= stream.deliverySeq) return false;
    stream.deliveryEpoch = message.deliveryEpoch;
    stream.deliverySeq = message.deliverySeq;
  } else if (Number.isFinite(message.serverNow) && message.serverNow < stream.serverNow) {
    return false;
  }
  if (Number.isFinite(message.serverNow)) stream.serverNow = Math.max(stream.serverNow ?? -Infinity, message.serverNow);
  return true;
}
