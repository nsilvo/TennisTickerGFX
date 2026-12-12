# TT Umpire (on-device scoring app)

React Native / Expo (SDK 58, TypeScript) app for chair umpires. The score is kept **on the
phone**: every tap is saved to an encrypted SQLite database before the screen changes, so
scoring carries on if the connection drops or the server is restarted or restored. Saved
actions are sent to the server, signed, as soon as it answers. Design: [`docs/umpire-app/DESIGN.md`](../docs/umpire-app/DESIGN.md).

## How it works

| Layer | Files | What it does |
|---|---|---|
| Engine | `src/engine/scoring.ts`, `actions.ts` | Line-for-line port of the server's `manual_scoring.py`, plus the server's state hash. `npm test` replays random matches from the Python engine and checks they are identical after every action. |
| Store | `src/core/store.ts` | SQLite: one row per match (score, card) and one per action (id, seq, device time, hash after, server receipt). Every tap is one transaction. |
| API | `src/core/api.ts`, `sign.ts` | `/api/v2/umpire`: enrol / sign in, token refresh, HMAC-SHA256 request signing, clock offset from the server's time. |
| Sync | `src/core/sync.ts` | Sends unsent actions in order (≤200 per request) with backoff. Stores each receipt (`srv_seq`, hash) and resends what the server reports missing, everything if the server lost its data. Sends a 30 s heartbeat to keep the scoring lease, and checks the server's score hash after every sync. |
| Controller | `src/core/umpire.ts` | Sign-in, match list, start, takeover (the score is rebuilt from the server's audit log and hash-checked), discard refused actions. |
| Screens | `src/app/` (Expo Router) | Sign in / QR enrol, matches, setup, scoring, statistics, sync & audit. |
| Platform | `src/platform/expo.ts` | SQLCipher database (key in Keychain/Keystore), secure token storage, device info. `expo.web.ts` is for browser previews only. |

## Develop

```bash
npm install                 # .npmrc sets legacy-peer-deps (an optional web peer dependency conflicts)
npm run typecheck
npm test                    # engine parity with ../manual_scoring.py (needs python3)
npx expo start              # needs a development build: npx expo run:android / run:ios, or EAS
```

SQLCipher and the camera are native modules, so the app runs in a **development build**,
not Expo Go.

End-to-end test against a running server (it covers offline scoring, an app restart, a server
restart, server data loss, token refresh including a lost reply, clock skew and referee
takeover):

```bash
BASE=http://127.0.0.1:5077 UMP_CODE=XXXX-XXXX REF_CODE=YYYY-YYYY MATCH=1001 \
RESTART_CMD='docker restart ttapp' WIPE_CMD='…' npm run test:e2e
```

`UMP_CODE` is an umpire assigned to the match's court; `REF_CODE` is a referee.

## Build and release

Use EAS (`npx eas-cli@latest build -p android|ios`). Bundle id / package: `uk.co.nkpa.umpire`.
Store submission needs an Expo account, an Apple developer account and a Google Play
account; none are set up yet.
