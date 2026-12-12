/** Request signing, the same as officials.request_signature on the server. */
import { hmac } from '@noble/hashes/hmac.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js';

/** HMAC-SHA256 hex of "<timestamp_ms>." + body, keyed with the device's signing key. */
export function requestSignature(signingKey: string, timestampMs: number, body: string): string {
  return bytesToHex(hmac(sha256, utf8ToBytes(signingKey), utf8ToBytes(`${timestampMs}.${body}`)));
}
