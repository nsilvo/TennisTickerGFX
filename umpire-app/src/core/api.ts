/**
 * Server API client (/api/v2/umpire). Keeps the tokens, refreshes the access token when it
 * expires, signs event uploads, and tracks the offset between the device and server clocks
 * (a signed request must be within 5 minutes of the server's clock).
 */
import type { Platform } from './platform';
import { requestSignature } from './sign';

export interface Official { id: string; name: string; username: string; role: string }

export interface Account {
  server: string;          // e.g. https://scores.nkpa.co.uk
  deviceId: string;
  official: Official;
}

export class ApiError extends Error {
  constructor(message: string, public status: number, public code: string, public data: any = {}) {
    super(message);
  }
}
/** No answer from the server (offline, timeout, server restarting). Safe to retry later. */
export class NetworkError extends Error {}

const SECRET_KEYS = { access: 'access_token', refresh: 'refresh_token', signing: 'signing_key', accessExp: 'access_expires_at' };
const SIGNED_OUT = ['revoked', 'expired', 'disabled', 'no_token'];

export interface ApiResult<T = any> { status: number; data: T }

export class Api {
  clockOffsetMs = 0;
  account: Account | null = null;
  onSignedOut: (reason: string) => void = () => {};
  /** Every server answer (true) or failure to reach it (false): drives the connection indicator. */
  onReachable: (ok: boolean, message?: string) => void = () => {};
  private refreshing: Promise<void> | null = null;

  constructor(private p: Platform, public timeoutMs = 15000) {}

  serverNow() { return this.p.now() + this.clockOffsetMs; }

  // ---- sign in ------------------------------------------------------------------
  async enrol(server: string, code: string, pin: string) {
    return this.signIn(server, '/auth/enrol', { code: code.trim().toUpperCase(), pin });
  }
  async login(server: string, username: string, pin: string) {
    return this.signIn(server, '/auth/login', { username: username.trim(), pin });
  }
  private async signIn(server: string, path: string, body: Record<string, unknown>) {
    server = normaliseServer(server);
    const res = await this.raw(server, 'POST', path, { ...body, device: this.p.deviceInfo }, null);
    if (res.status !== 200) throw apiError(res);
    await this.saveTokens(res.data);
    this.account = { server, deviceId: res.data.device_id, official: res.data.official };
    this.noteServerTime(res.data);
    return res.data as { device_id: string; official: Official; assignments: any[] };
  }
  async signOut() {
    if (this.account) {
      try { await this.call('POST', '/auth/logout', {}); } catch { /* offline: tokens are dropped anyway */ }
    }
    for (const k of Object.values(SECRET_KEYS)) await this.p.secrets.remove(k);
    this.account = null;
  }
  async hasTokens() { return Boolean(await this.p.secrets.get(SECRET_KEYS.refresh)); }

  private async saveTokens(d: any) {
    await this.p.secrets.set(SECRET_KEYS.access, d.access_token);
    await this.p.secrets.set(SECRET_KEYS.refresh, d.refresh_token);
    await this.p.secrets.set(SECRET_KEYS.accessExp, String(this.p.now() + (d.access_expires_in || 900) * 1000));
    if (d.signing_key) await this.p.secrets.set(SECRET_KEYS.signing, d.signing_key);
  }

  private async refresh() {
    if (!this.refreshing) {
      this.refreshing = (async () => {
        const token = await this.p.secrets.get(SECRET_KEYS.refresh);
        if (!token || !this.account) throw new ApiError('Signed out - sign in again.', 401, 'expired');
        const res = await this.raw(this.account.server, 'POST', '/auth/token', { refresh_token: token }, null);
        if (res.status !== 200) {
          const err = apiError(res);
          if (SIGNED_OUT.includes(err.code)) this.onSignedOut(err.message);
          throw err;
        }
        await this.saveTokens(res.data);
        this.account = { ...this.account, official: res.data.official || this.account.official };
      })().finally(() => { this.refreshing = null; });
    }
    return this.refreshing;
  }

  // ---- calls ---------------------------------------------------------------------
  /** Authenticated call; refreshes the access token and fixes the clock offset as needed. */
  async call<T = any>(method: string, path: string, body?: unknown, opts: { signed?: boolean } = {}): Promise<ApiResult<T>> {
    if (!this.account) throw new ApiError('Signed out - sign in again.', 401, 'no_token');
    const exp = Number(await this.p.secrets.get(SECRET_KEYS.accessExp) || 0);
    if (exp && this.p.now() > exp - 30_000) await this.refresh();
    for (let attempt = 0; ; attempt++) {
      const token = await this.p.secrets.get(SECRET_KEYS.access);
      const res = await this.raw(this.account.server, method, path, body, token, opts.signed);
      this.noteServerTime(res.data);
      if (res.status === 401 && attempt < 2) {
        const code = res.data?.code;
        if (code === 'token_expired') { await this.refresh(); continue; }
        if (code === 'bad_signature' && res.data?.server_time_ms) { continue; }   // offset now corrected
      }
      if (res.status === 401 && SIGNED_OUT.includes(res.data?.code)) this.onSignedOut(res.data?.error || 'Signed out');
      return res;
    }
  }

  private async raw(server: string, method: string, path: string, body: unknown, token: string | null,
                    signed = false): Promise<ApiResult> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    let payload: string | undefined;
    if (body !== undefined && method !== 'GET') {
      payload = JSON.stringify(body);
      headers['Content-Type'] = 'application/json';
    }
    if (token) headers.Authorization = `Bearer ${token}`;
    if (signed) {
      const key = await this.p.secrets.get(SECRET_KEYS.signing);
      if (key) {
        const ts = Math.round(this.serverNow());
        headers['X-Timestamp'] = String(ts);
        headers['X-Signature'] = requestSignature(key, ts, payload || '');
      }
    }
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), this.timeoutMs);
    let resp: Response;
    try {
      resp = await fetch(server + '/api/v2/umpire' + path, { method, headers, body: payload, signal: ctrl.signal });
    } catch (e) {
      const err = new NetworkError(ctrl.signal.aborted ? 'The server did not answer in time.' : 'No connection to the server.');
      this.onReachable(false, err.message);
      throw err;
    } finally {
      clearTimeout(timer);
    }
    let data: any = {};
    try { data = await resp.json(); } catch { data = {}; }
    if ((resp.status >= 502 && resp.status <= 504) || (resp.status === 503 && data?.code === 'starting')) {
      const err = new NetworkError('The server is restarting.');
      this.onReachable(false, err.message);
      throw err;
    }
    this.onReachable(true);
    return { status: resp.status, data };
  }

  private noteServerTime(data: any) {
    const ms = data?.server_time_ms ?? (data?.server_time ? data.server_time * 1000 : 0);
    if (ms) this.clockOffsetMs = ms - this.p.now();
  }
}

export function apiError(res: ApiResult) {
  return new ApiError(res.data?.error || `Server error ${res.status}`, res.status, res.data?.code || 'error', res.data);
}

/** Accepts "scores.example.com", a full URL, or an enrolment link; returns "https://host". */
export function normaliseServer(input: string): string {
  let s = input.trim();
  if (!/^https?:\/\//i.test(s)) s = 'https://' + s;
  const m = s.match(/^(https?:\/\/[^/?#]+)/i);
  return (m ? m[1] : s).replace(/\/+$/, '');
}

/** Read an enrolment QR / link: https://host/scorer/login?code=ABCD2345&mode=enrol */
export function parseEnrolLink(text: string): { server: string; code: string } | null {
  const m = text.trim().match(/^(https?:\/\/[^/?#]+)[^?#]*\?[^#]*\bcode=([A-Za-z0-9-]+)/);
  return m ? { server: m[1], code: m[2].toUpperCase() } : null;
}
