# Umpire Scoring App — Design

Native iOS and Android app for chair umpires to score tennis and padel matches
directly into the scores app (scores.nkpa.co.uk), replacing paper scorecards and
the browser `/score` page for officiated courts.

Status: **proposal** (December 2026). Nothing here is built yet.

---

## 1. Goals

1. An umpire signs in, sees only the matches they are allowed to score, picks one
   and scores it point by point.
2. Every point reaches the scores app within a second when online, and is never
   lost when offline.
3. The app knows the rules: tennis and padel formats, serving order, change of
   ends, tiebreak rotation, golden/star point, time limits and penalty ladders.
   The umpire records what happened; the app works out the score.
4. Scoring a point takes **one or two taps** in normal play. Extra detail (serve
   placement, shot type, error type) is optional and never blocks the next point.
5. The output feeds everything that already reads the scores app: vMix columns,
   Caspar graphics, the commentary screen, results, history and player stats.

Out of scope for v1: line calling, video review, player-facing apps, betting-grade
data feeds.

---

## 2. What already exists (and is reused)

| Piece | Where | Reuse |
|---|---|---|
| Scoring engine: sets, tiebreaks, match tiebreak, Fast4, short sets, no-ad, golden point, **star point**, server rotation, deuce counting, undo, point log, stats, match/set/break point flags, change of ends | `manual_scoring.py` | Becomes the **server-side authority**. Ported to TypeScript for the app (section 6). |
| Format presets (14 tennis/padel formats) | `manual_scoring.PRESETS`, `GET /api/v1/manual/presets` | App reads these directly |
| Manual scoring API with feed overlay, lock, resync, complete | `POST /api/v1/manual/<id>` | Kept for the web page; app gets a new authenticated event API (section 5) |
| Overlay of the manual score onto feed rows → vMix, Caspar, history, `manual_stats` | `apply_to_match`, `record_history`, `broadcast_matches` | Unchanged — app-scored matches flow out exactly like today |
| Court schedule and staged matches | `/api/v1/schedule`, `/api/v1/schedule/court/<court>` | Match picker source |
| Live push | Socket.IO `live_updates` | App subscribes for corrections and feed changes |
| Browser scoring page (installable PWA) | `/score` | Stays as the fallback scorer; gets the same login |

**Security gap to fix first:** `/api/v1/manual/<id>` currently accepts writes from
anyone who can reach the site. That must be closed before an app is published
(section 4.5).

---

## 3. Architecture

```
 ┌──────────────── Umpire device (iOS / Android) ────────────────┐
 │  UI (React Native)                                             │
 │   └─ Scoring engine (TypeScript port, instant local result)   │
 │        └─ Event log in SQLite (append-only, survives crashes) │
 │             └─ Sync worker → HTTPS + Socket.IO                 │
 └───────────────────────────────┬────────────────────────────────┘
                                 │ batch of signed-in events
                                 ▼
 ┌──────────────────── scores app (Flask) ────────────────────────┐
 │  /api/v2/umpire/*  auth, assignments, events, timers          │
 │   └─ replays event log through manual_scoring.py (authority)  │
 │        └─ manual_scores table + history  → vMix / Caspar /    │
 │           commentary / results (existing code paths)          │
 └────────────────────────────────────────────────────────────────┘
```

### 3.1 Event sourcing

The app does not send scores. It sends **events**: `serve_fault`, `let`,
`point {winner, how}`, `time_violation`, `medical_timeout_start`, `undo` and so on.
Each event carries:

```json
{
  "id": "0f6c…-uuid",          // client-generated, makes retries idempotent
  "seq": 214,                  // per-match sequence on this device
  "match": "48213",
  "device": "dev_8c1…",
  "at": "2026-12-12T14:03:11.412Z",
  "clock_offset_ms": -38,      // device vs server clock, for timers
  "type": "point",
  "data": { "winner": 1, "how": "ace", "serve": 1, "placement": "T", "side": "deuce" }
}
```

* The **server** replays the event list through `manual_scoring.py` and stores the
  resulting state. This is the score everyone else sees.
* The **app** runs the same rules locally, so the board updates the instant the
  umpire taps, with or without signal.
* After each sync the server returns its score hash. If it differs from the app's
  (should never happen; it means the two engines disagree), the app shows a
  banner and adopts the server state. Both engines are tested against the same
  test vectors (section 9) to keep this from happening.
* Undo is an event (`undo {target: <event id>}`), so the audit trail keeps what was
  undone and by whom.

### 3.2 One scorer per match (lease)

Only one device may score a match at a time. Starting a match takes a **lease**
(renewed every 30 s by the sync worker). A second device trying to score sees who
holds it and can only:

* watch read-only, or
* request takeover, which the current holder accepts, or an admin forces (for a
  dead battery or broken phone). The new device picks up the full event log.

The web `/score` page uses the same lease, so the app and a browser can't fight.

### 3.3 Feed interaction

Today, whichever source changed most recently wins, and `lock` keeps the manual
score on air. For an umpire-scored match the umpire is the official source, so the
app **always takes the lease with `feed_lock` on**. The TennisTicker score for that
match is still shown in the admin view for comparison, and a divergence banner
appears if TennisTicker disagrees for more than two points.

---

## 4. Security

### 4.1 Accounts and roles

New `officials` table: name, email (optional), role, PIN hash (argon2), active flag,
created/last-seen times.

| Role | Can |
|---|---|
| `umpire` | Score matches assigned to them (or on courts they are assigned to for the day) |
| `referee` | Everything an umpire can do on any court of the tournament; force takeovers; correct finished results |
| `admin` | Existing admin login: manage officials, devices, assignments |

Accounts are created by an admin in the scores app (new **Officials** page). No
self-registration, so nobody can sign up to score.

### 4.2 Sign-in flow

1. The admin creates the umpire and gets a **one-time enrolment code**, shown as a QR
   code (valid 24 h). It can be sent by message or printed on accreditation.
2. The umpire scans it in the app, or types a username and code, and sets a
   **6-digit PIN**. The device is now registered against that umpire.
3. Daily use: PIN (or Face ID / fingerprint once enabled) unlocks the stored
   session.
4. The server issues a short-lived **access token** (15 min) and a **refresh
   token** (30 days, rotating, bound to the device id). Both are kept in the
   iOS Keychain / Android Keystore (`expo-secure-store`), never in plain storage.
5. 5 wrong PINs → 15-minute lockout; 10 → the device is de-registered and needs a
   new enrolment code.

Why not email or password logins: umpires change from event to event, and
admin-issued codes give clean control without inboxes or password resets. No
third-party login (Google/Facebook) is used, so Apple's "Sign in with Apple"
requirement does not apply.

### 4.3 Authorisation on every request

* Every `/api/v2/umpire/*` call checks the token, the role, the match assignment
  and the lease.
* Events for a match the umpire is not assigned to → `403`.
* Events after the match is confirmed complete → `409` (only a referee can reopen).

### 4.4 Transport and device

* HTTPS only (nginx already terminates TLS). The app rejects plain HTTP and sets
  iOS App Transport Security and the Android network security config to TLS-only.
* Certificate pinning (pin the Let's Encrypt intermediate set plus a backup key) is
  an option, but it can brick the app when certificates rotate. Recommended only
  once release automation is in place.
* The app's local SQLite holds only match data and the event queue, no secrets.
* Admin can **revoke a device** instantly; its refresh token stops working and
  queued events are rejected with a clear message.

### 4.5 Server-side hardening (prerequisite)

1. `/api/v1/manual/<id>` POST: require either the admin session or an official's
   token. The browser `/score` page gets the same PIN login.
2. Rate-limit auth endpoints (per IP and per account).
3. `SESSION_COOKIE_SECURE=true` in production (already behind HTTPS).
4. Remove or gate the `test_update_request` Socket.IO event.
5. Audit log table: every event, with official, device, IP and receive time. It
   is append-only and queryable from the admin page (score disputes).

---

## 5. Server API (new, `/api/v2/umpire`)

| Method | Path | Purpose |
|---|---|---|
| POST | `/auth/enrol` | enrolment code + PIN + device info → tokens |
| POST | `/auth/token` | refresh token → new access + refresh |
| POST | `/auth/logout` | revoke this device |
| GET | `/me` | official, role, tournament, assigned courts/matches |
| GET | `/matches?court=` | matches this official may score (schedule + feed + staged), with status, players, format, sport |
| GET | `/matches/<id>` | full match: players (with bios/photos), format, current state, lease holder, event log tail |
| POST | `/matches/<id>/lease` | take/renew the lease (`takeover: true` to request) |
| DELETE | `/matches/<id>/lease` | hand back |
| POST | `/matches/<id>/events` | batch of events (idempotent by id) → `{accepted, state, hash}` |
| GET | `/matches/<id>/events?after=seq` | catch-up after reconnect or takeover |
| GET | `/presets` | formats + rule-set defaults per sport and tournament |

Socket.IO room `umpire:<matchid>` pushes `state` and `lease` changes, for example an
admin correction or a referee takeover.

Admin side, under the existing admin login:

* **Officials** page: create/disable officials, issue enrolment QR codes, see
  devices (model, app version, last seen, battery, signal), revoke.
* **Assignments**: officials ↔ courts per day, or ↔ matches. Drag onto the
  existing schedule view.
* **Live scorers** panel: every court, who is scoring, lease age, queue depth,
  last sync. A red flag appears when a device has been silent for more than 60 s
  during a live match.

---

## 6. Scoring engine

`manual_scoring.py` already covers formats and score logic. It needs extending in
these places (Python first, then ported to TypeScript):

| Addition | Detail |
|---|---|
| Doubles serving order | Per set: which player serves first for each team; rotation A1→B1→A2→B2; can be changed at the start of each set (tennis and padel) |
| Receiving positions (doubles) | Who receives on the deuce and advantage sides, per team per set |
| Court ends | Which end each side starts at; the app shows "Player A — near end" and flips on changes |
| Service side | Deuce/advantage side derived from points played; shown for the server |
| No-let rule | Rule flag: a net-cord serve that lands in is in play |
| Let events | Serve let (replays that serve only); let during a rally (replays the whole point, first serve) |
| Fault detail | Fault type stored on the serve event (section 7.3) |
| Point detail | `how`, shot, placement, rally length, net-point flags; optional fields in the log entry |
| Violations | Time and code violations, penalty ladder per rule set; point/game penalties applied by the engine |
| Timers | Warm-up, shot clock, changeover, set break, MTO, toilet/attire, heat break, suspension; durations from the rule set |
| Challenges (optional) | Per-set allowance plus an extra in a tiebreak; overturned → replay or award |
| Ball changes | "New balls" reminder after N games (e.g. 7/9), configurable |
| Wrong server / wrong ends | Record and correct per the rules: points stand, order corrected from the next game |
| Suspension/resume | Status plus reason (rain, light, darkness, medical, other), timestamps; resume restores order and ends |
| Signoff | Umpire confirms the result (and optional referee confirmation) → locks the match |

### 6.1 Keeping two engines identical

* Test vectors in `docs/umpire-app/vectors/*.json`: an event list plus the expected
  state after each event. They cover every preset, deuce mode, tiebreak edge case,
  doubles rotation, penalties and undo chains.
* `pytest` runs them against `manual_scoring.py`; `jest` runs them against the
  TypeScript engine; CI fails if either diverges.
* A fuzz test generates random legal event streams and compares the two engines
  through a small Node/Python harness.

---

## 7. What the umpire records

The requirements below come from the ITF Rules of Tennis 2026, the ITF Duties and
Procedures for Officials 2026, the LTA officials' procedures (Start of Point and
serve/shot clock) and the FIP Rules of Padel (applicable from 01.01.2026). Durations
and penalty ladders differ between tours and events, so they live in a **rule set**
chosen per tournament (section 8), not in code.

### 7.1 Before the match

* Match selection: tournament → court → match (from the schedule/feed), with
  event, round, players/teams, photos and nationality.
* Sport (tennis / padel), set from the event and overridable.
* Format: preset (all existing presets) plus overrides: best of, games per set,
  tiebreak at/points, deciding set (full / advantage / 10-point / match tiebreak),
  deuce mode (advantage / golden / star point, star after N deuces), no-let.
* Officials: chair umpire, referee (optional), line umpires (optional).
* **Coin toss**: who won; their choice (serve / receive / end / defer); the
  opponent's resulting choice.
* Starting ends: which side starts at which end, shown relative to the chair.
* Doubles: serving order and receiving sides for set 1.
* Warm-up timer (5 min by default; per rule set) with a 1-minute warning.
* "Players on court" and "Warm-up start" timestamps (useful for schedulers and
  graphics).

### 7.2 Start of point

* **SoP button**: optional. When used it marks "point in play" (as on ITF tablets),
  freezing the score graphics and allowing timing of points. Pressing it again
  after a re-toss does nothing.
* **Serve/shot clock**: starts when the score is entered (as in LTA procedure),
  runs only before first serves, can be paused with one tap, and shows big on the
  umpire screen. The time can optionally be output to graphics (`shot_clock` vMix
  column).

### 7.3 The serve

For each serve the umpire taps **In**, **Fault** or **Let**.

**Fault types — tennis**

| Code | Meaning |
|---|---|
| `net` | Into the net |
| `long` | Beyond the service line |
| `wide` | Outside the service box sideline |
| `foot` | Foot fault |
| `miss` | Missed the ball when trying to hit it |
| `partner` | Ball hits the server's partner (doubles) |
| `fixture` | Hits a permanent fixture before bouncing |
| `time` | Fault from a time violation (second offence by the server) |

**Fault types — padel** (underhand serve; the ball must bounce in the server's own
area first and be struck at or below the waist)

| Code | Meaning |
|---|---|
| `net` | Into the net |
| `long` | Bounces beyond the service line |
| `wide` | Bounces outside the service box (side) |
| `mesh` | Bounces in the box, then hits the metal mesh/fence (a serve that hits the glass after the bounce is good) |
| `foot` | Foot fault (on or over the line, not behind the service line, both feet off the ground) |
| `height` | Struck above the waist |
| `bounce` | Did not bounce before being struck, or bounced outside the server's area |
| `miss` | Missed the ball |
| `partner` | Hits the server's partner |
| `time` | Time-violation fault |

**Lets:** `net` (touches the net and lands in; in padel only if it doesn't then
hit the mesh), `not_ready` (receiver not ready), `interruption` (in-rally
hindrance or ball on court → **replay the whole point**, first serve). Lets don't
change the serve number, except a rally let, which goes back to first serve. With
the no-let rule on, the `net` let is not offered.

**Optional serve detail** (off by default, toggled per match):

* Placement: **Wide / Body / T** (deuce and advantage side known automatically).
* Type: Flat / Slice / Kick (tennis) or Flat / Slice / Topspin / Lob (padel).
* Speed (typed from a radar display).

### 7.4 How the point ended

Default flow: tap the side that won the point. If detail mode is on, a sheet
slides up with the most likely endings for the situation. It can be dismissed by
tapping the next serve result, so it never slows the umpire down.

| Ending | Tennis | Padel |
|---|---|---|
| Ace | ✓ | ✓ |
| Service winner (unreturned, touched) | ✓ | ✓ |
| Double fault | auto | auto |
| Return winner / return error | ✓ | ✓ |
| Winner — shot type | FH, BH, volley, half-volley, smash, drop, lob, passing | FH, BH, volley, bandeja, víbora, smash, smash out **x3** (over the side wall) / **x4** (over the back wall), bajada (off the wall), chiquita, lob, drop |
| Forced error | ✓ | ✓ |
| Unforced error — where | net, long, wide | net, out (direct to glass or mesh), double bounce on own side |
| Not up (double bounce) | ✓ | ✓ |
| Touch (net or ball hits player) | ✓ | ✓ |
| Hindrance (point to the hindered side, or let if unintentional) | ✓ | ✓ |
| Hit before the ball crossed the net | ✓ | ✓ |
| Ball hits a fixture | ✓ | ✓ (e.g. ceiling/lights indoors) |
| Penalty point (from a code/time violation) | auto | auto |

Extra point fields (optional): **rally length** (shot count), **net approach**
(approached / won at net), and **who** hit it in doubles (A1/A2) for individual
player stats.

### 7.5 Officiating events

| Event | Detail |
|---|---|
| **Time violation** | Server or receiver; ladder from the rule set (ITF default: 1st = warning; later = fault for the server, point penalty for the receiver) |
| **Code violation** | Category: audible obscenity, visible obscenity, verbal abuse, physical abuse, ball abuse, racquet/equipment abuse, unsportsmanlike conduct, coaching (where not allowed), delay, best effort, leaving the court. Ladder: warning → point penalty → game penalty(s) → referee may default. The engine applies the penalty point or game, and the announcement text is shown for the umpire to read out. |
| **Medical** | Evaluation start/end, MTO start (3 min clock), treatment on changeovers (max 2 per condition), bleeding/emergency stoppage, count per player |
| **Toilet / change of attire** | Count per player, timer, rule-set limits (e.g. not before a 6-6 tiebreak) |
| **Heat / extreme weather break** | 10-min break timer where the rule set allows |
| **Challenge** (if available) | Player, call challenged, upheld/overturned, remaining count; overturned → replay or point award |
| **Overrule / correction** | Umpire overrules a call → replay or award; logged |
| **Coaching** | Logged where restricted |
| **Suspension** | Reason (rain, light, darkness, medical, crowd, other), score frozen, resume time, court change |
| **Retirement / walkover / default / disqualification** | Winner side + reason; the existing `end` action |
| **Wrong server / wrong ends / wrong receiver** | Recorded with the rules-based correction |
| **New balls** | Reminder at the configured game counts; ball-change event logged |
| **Score correction** | Free correction with a reason; referee role, or umpire before the next point; audited |
| **Result signoff** | Umpire confirms (optionally the referee too) → result locked and sent to results |

### 7.6 Timers on screen

* Shot clock — 25 s tennis; padel uses a 20 s between-points limit. Rule-set values.
* Changeover 90 s (none after the first game of a set or during tiebreaks).
* Set break 120 s.
* Warm-up, MTO, toilet, heat break, suspension (counts up).
* Match duration and set durations.

At each timer's end the device gives a haptic buzz plus a visual flash. The umpire
announces "Time" themselves; the app never makes a sound unless enabled.

### 7.7 Automatic prompts

* "**Change ends**": after odd games, at set ends as required, and every 6 points
  in a tiebreak.
* "**Golden point** — receivers choose" / "**Star point**" banners (padel).
* Match / set / break point flags (already in the engine).
* "**New balls**" at the configured game.
* "Doubles: set 2 serving order?" at the start of each set.
* Penalty announcement text ("Code violation, racquet abuse, point penalty,
  Smith").

---

## 8. Rule sets

A rule set is a named bundle, chosen per tournament and overridable per match:

```yaml
id: itf-2026-tennis
sport: tennis
shot_clock: 25
changeover: 90
set_break: 120
warmup: 300
mto: 180
no_let: false
challenges: { per_set: 3, tiebreak_extra: 1, enabled: false }
new_balls: [7, 9]          # after the first 7 games, then every 9
time_violation: { server: [warning, fault], receiver: [warning, point] }
code_violation: [warning, point, game]
toilet_breaks: 1           # per player per match
```

Shipped rule sets: `itf-2026-tennis`, `itf-2026-tennis-no-let`, `lta-club-tennis`,
`fip-2026-padel`, `fip-2026-padel-star`, `lta-padel`. The penalty ladders and
durations for padel and for each tour **must be checked against the current
rulebook PDFs** before an event. Sources disagree on several padel values (e.g.
medical time-out length), so they are editable in the admin page.

---

## 9. App design

### 9.1 Technology

**React Native with Expo (TypeScript)**: one codebase for iPhone, iPad, Android
phones and tablets.

* The team already writes the web pages in JavaScript; the engine port and the
  web page can share code.
* EAS Build and Submit produce signed iOS and Android builds without maintaining
  Xcode and Gradle setups by hand. EAS Update can push urgent JS fixes on event
  day without store review (rules-engine fixes only; never new features, per
  store guidelines).
* `expo-sqlite` for the event log, `expo-secure-store` for tokens,
  `expo-keep-awake`, `expo-haptics`, `expo-local-authentication` (Face ID /
  fingerprint), `expo-camera` for the enrolment QR.
* Recent Expo SDKs run the React Native New Architecture by default, so UI updates
  are fast enough for 120 Hz displays.

Alternatives considered: Flutter (equally capable, but Dart and no code sharing
with the web pages) and two native apps (twice the work, no benefit here).

### 9.2 Screens

1. **Enrol / sign in**: QR scan or code, then PIN, then biometrics.
2. **Matches**: today's assigned courts and matches, as cards with live status. A
   match the umpire can't score (not assigned, or another device has the lease) is
   shown, but locked with the reason.
3. **Match setup**: format (pre-filled), coin toss, ends, doubles order, warm-up.
4. **Scoring** (main screen, landscape on tablets, portrait on phones):
   * Big scoreboard: sets, games, points, server dot, 1st/2nd serve, ends
     indicator, flags (break/set/match point, golden/star point).
   * Two large **point buttons** (one per side, positioned to match the court ends
     from the chair, flipping on change of ends).
   * Serve strip: **Fault**, **Let**, **Ace**, **Double fault** (shown on 2nd serve).
   * Detail sheet (optional) for fault type / point ending / placement.
   * Timer bar with the active timer; one tap pauses it.
   * Undo (always visible) and a menu for violations, medical, suspension, correction.
   * Sync indicator: green (synced), amber (queued N), red (offline for over 60 s).
5. **Stats**: live stats for both sides (for the umpire, and as a check on the data
   going to TV).
6. **Finish**: result summary, reason, signoff.

### 9.3 Feel

* Touch targets of at least 64 pt for the main buttons; haptic tick on every tap.
* Response within 50 ms (local engine; the network is never on the tap path).
* High-contrast theme for direct sunlight; dark theme for indoor/night.
* Keep the screen awake while scoring. Guided Access (iOS) and screen pinning
  (Android) are recommended so the umpire can't leave the app by accident.
* Left-handed layout option; font scaling respected.
* Optional spoken score (TTS) for practice, off by default.

### 9.4 Reliability

* Every tap is written to SQLite **before** the UI updates, so a crash or force-quit
  loses nothing; on restart the state is rebuilt from the log.
* The sync worker sends batches with exponential backoff; the server de-duplicates
  by event id.
* Clock offset is measured on every sync so timers match the server and graphics.
* The battery and signal level are reported with each sync to the admin
  **Live scorers** panel.

### 9.5 Delivery guarantee and audit (server side built Dec 2026)

The server and the app each track what the other holds, so a point entered on the
phone can't be lost without someone seeing it:

| Mechanism | How |
|---|---|
| Event identity | Every action carries `id` (unique), `seq` (1, 2, 3… per device and match) and `at` (device time, ISO 8601 ms). |
| Retry safety | The server applies each `device:id` once. A resend is reported as a duplicate, never applied twice. The check runs inside the scoring lock. |
| Gap detection | Every sync response includes `sync: {acked_through, highest, missing[]}`. `missing` lists sequence numbers the server never received although later ones arrived; the app resends them. `GET …/matches/<id>/sync` asks for the same thing after reconnecting. |
| Receipts | Each accepted event returns `{srv_seq, received_ms, hash}`. The app stores the receipt beside the event and marks it delivered only then. |
| Signing | At sign-in each app device gets a `signing_key`, kept in the iOS Keychain / Android Keystore. Every sync is signed: `X-Timestamp` (ms) plus `X-Signature` = HMAC-SHA256(key, timestamp + "." + body). The server rejects unsigned, altered or replayed requests, and requests more than 5 minutes off the server clock. Each audit row records whether it was signed. |
| Encryption | TLS 1.2+ in transit (nginx). On the device, the event queue lives in SQLCipher, with its key in the Keychain/Keystore. At rest on the server: disk encryption on the volume. The audit rows' integrity comes from the chain below. |
| Timestamps | Server receive time in ms, device time and the device clock offset are all recorded for every action. |
| Tamper-evident log | Each match's events form a hash chain: `hash = HMAC-SHA256(AUDIT_KEY, prev_hash + canonical event)`. Changing, removing or reordering any row breaks the chain from that point on. `AUDIT_KEY` lives in the server environment, not in the database, so someone with database access can't rebuild the chain. **Admin → Audit** checks every match and exports CSV. |
| Browser scorers | `/score` gives each tap an id, seq and time, keeps it in local storage until the server acknowledges it, and resends automatically. A pill shows "✓ Saved" or "⏳ N unsent". The commentary Score tab resends with the same id. |

`AUDIT_KEY` must stay constant. If it isn't set, it is derived from `SECRET_KEY`.
Changing either one makes older chains show as broken.

**Token refresh retry.** A refresh whose reply is lost courtside would leave the app
re-presenting the old refresh token, which used to revoke the device mid-match. The
previous refresh token is therefore accepted again for 120 s after a rotation, but only
while the tokens from that rotation have never been used. Once the device uses its new
access token, re-use of the old refresh token revokes the device as before.

### 9.6 Build status (Dec 2026)

The app is in `umpire-app/` (Expo SDK 58). Built and tested:

* **Engine.** A TypeScript port of `manual_scoring.py`. `npm test` replays random matches
  generated by the Python engine. Across 3,000 matches (684k actions) the state hash
  matched after every action, and so did every statistic, flag and label.
* **Offline first.** Every tap is saved in one SQLite transaction before the UI changes.
  The database is SQLCipher, with a per-install key in the Keychain/Keystore. Android
  backup is off.
* **Sync.** Signed batches, receipts and resend of `missing`. If the server reports less
  than the device holds (a restored database), the device resends the whole match. A
  heartbeat keeps the lease, and the server's score hash is checked after every sync. The
  device corrects its clock offset from the server's time.
* **Screens.** QR or code enrolment, PIN sign-in, matches, setup (format, toss,
  warm-up), scoring, statistics, and sync & audit. The scoring screen has:
  * the scoreboard and flags;
  * Fault / Double fault and Ace;
  * point buttons that follow the change of ends;
  * optional detailed entry (winner / forced / unforced);
  * a menu for suspend, change server, penalties, award game, correct games, swap ends
    and end early;
  * result sign-off.
* **Takeover.** A referee can force a takeover. The score is rebuilt from the server's
  audit log and hash-checked. The old device's refused actions block its queue until
  the umpire chooses "Use server's score".
* **Tests.** `scripts/e2e.ts` runs the app core against the Docker server. 22 checks
  passed, covering:
  * offline scoring, an app kill, a server restart and server data loss;
  * token refresh, including a lost refresh reply;
  * a device clock 10 minutes fast;
  * a referee takeover.

Added in the second build (see [REQUIREMENTS.md](REQUIREMENTS.md), build steps 1–3):

* tabs, colour-coded players, the court picture and the tablet layout;
* break timers and the match clock;
* Let and the Log tab.

Not built yet:

* the shot clock and warm-up timer;
* sending non-scoring notes (lets, timer changes) to the server;
* fault types and placement;
* doubles serving order;
* biometrics;
* the dark and sunlight themes;
* tablet landscape layout;
* reporting battery level to the Live scorers panel (signal type is sent);
* store builds (EAS and developer accounts).

---

## 10. What the rest of the system gets

* **vMix / Caspar**: the existing columns, plus `shot_clock`, `point_in_play`,
  `timer_kind`/`timer_remaining` (changeover, MTO …), `last_point` ("ACE",
  "DOUBLE FAULT", "BREAK"), `serve_speed`, `violation` (latest, for a lower third).
* **Commentary screen**: the "This match" row fills from the app's own point log
  (aces, DFs, 1st serve %, 1st/2nd serve points won, break points, winners and
  unforced errors, net points, serve direction split, average rally). This removes
  the dependency on TennisTicker's stats feed for officiated courts.
* **Player stats** (event and career, on the players pages) gain real serve and
  error data from every umpired match.
* **Results**: signed-off results, with retirement/walkover/default reasons and
  match duration.
* **Audit**: full point-by-point history per match for disputes.

---

## 11. Distribution

| | Pilot | Live events |
|---|---|---|
| **iOS** | TestFlight (internal testers via App Store Connect; builds expire after 90 days) | **Unlisted app distribution**: on the App Store but only reachable by direct link. Needs App Review approval first, so provide a demo umpire account and a demo match in the review notes. |
| **Android** | Play Console **internal testing** (up to 100 testers, no review wait) | Production on Play (app is useless without an enrolment code, so a public listing is harmless), or **private app** via managed Google Play if the umpires' devices are organisation-managed |

Points to check on the accounts:

* **Google Play account type.** Personal accounts created after 13 Nov 2023 must run
  a closed test with **12+ testers for 14 days** before production access.
  Organisation accounts are exempt.
* Both stores need a privacy policy URL (data held: official's name, device id,
  match events; no tracking, no ads). Use Apple's privacy "nutrition label" and
  Google's Data safety form.
* Bundle id suggestion: `uk.co.nkpa.umpire`.

---

## 12. Delivery plan

| Phase | Scope | Rough size |
|---|---|---|
| **0 — Server foundations** | Lock down `/api/v1/manual`; officials, devices, assignments, audit tables; `/api/v2/umpire` auth + events + lease; Officials and Live scorers admin pages; PIN login on `/score` | ~1–1.5 weeks |
| **1 — Engine extensions** | Lets/fault types, doubles order/positions, ends, violations + ladders, timers, rule sets, test vectors (Python) | ~1 week |
| **2 — App MVP** | Expo project, enrolment/PIN, match list, setup, quick scoring (point/fault/let/ace/DF/undo), change ends, shot clock + changeover timers, offline queue, sync; TestFlight + Play internal | ~2 weeks |
| **3 — Full officiating** | Detail sheets (fault/point endings, placement, shot types, padel x3/x4…), violations, medical, suspension, challenges, corrections, signoff, stats screen | ~1.5 weeks |
| **4 — Broadcast + polish** | New vMix/Caspar columns, commentary "This match" from app data, accessibility, sunlight theme, tablet layout, store listings, review submission | ~1 week |
| **Pilot** | One umpire on one court alongside the existing scorer for a full day; compare against TennisTicker; fix | 1 event |

Phases 0–1 are independent of the app technology and are useful immediately: they
secure the existing `/score` page and improve its data.

---

## 13. Decisions needed

1. **Technology**: Expo / React Native (recommended) or Flutter.
2. **Google Play account**: organisation or personal (decides whether the 12-tester
   rule applies).
3. **Sign-in**: admin-issued enrolment code + PIN (recommended) or email codes.
4. **Who assigns umpires**: per court per day (simpler, recommended) or per match.
5. **Default detail level**: quick scoring with optional detail (recommended), or
   full detail on every point for TV courts.
6. **Rule sets** in use at your events (ITF/LTA tennis, FIP/LTA padel, any local
   variations such as no-let or short sets).

---

## Sources

* ITF Rules of Tennis 2026 — https://www.itftennis.com/media/7221/2026-rules-of-tennis-english.pdf
* ITF Duties and Procedures for Officials 2026 — https://www.world.tennis/media/2509/duties-procedures-for-officials-2026.pdf
* ITF Code of Conduct for Officials 2026 — https://www.itftennis.com/media/2511/2026-code-of-conduct-for-officials.pdf
* 2026 Official Grand Slam Rule Book — https://www.world.tennis/media/5986/grand-slam-rulebook-2026-f2.pdf
* ITF World Tennis Tour Juniors 2026 Regulations (no-let rule) — https://www.itftennis.com/media/15524/2026-itf-world-tennis-tour-juniors-regulations.pdf
* LTA: Start of Point functionality — https://lta.org.uk/494efa/siteassets/lta-officials/my-resources/role-specific-resources/start-of-point-functionality-sop-eng.pdf
* LTA: Serve/Shot Clock procedures — https://lta.org.uk/494f0e/siteassets/lta-officials/my-resources/role-specific-resources/serve-shot-clock-procedures-2023.pdf
* FIP Rules of Padel (applicable 01.01.2026) — https://www.padelfip.com/wp-content/uploads/2025/12/FIP_Rules-of-Padel.pdf
* LTA Rules of Padel — https://www.lta.org.uk/490bb5/siteassets/compete/padel/file/rules-of-padel.pdf
* FIP Technical Rules Book (international tournaments) — https://www.padelfip.com/wp-content/uploads/2023/08/6-TECHNICAL-RULES-BOOK-INTERNATIONAL-TOURNAMENTS-FIP-TOUR-2023.pdf
* Padel serve/mesh rules summary — https://www.judgemate.com/en/guides/padel-referee-guide
* Star point summary — https://www.lawsofsports.com/blog/padel-rules-and-scoring-explained
* Apple unlisted app distribution — https://developer.apple.com/support/unlisted-app-distribution
* Google Play testing tracks — https://play.google.com/console/about/internal-testing/
* Google Play personal-account testing requirement — https://support.google.com/googleplay/android-developer/answer/14151465
* Expo New Architecture — https://docs.expo.dev/guides/new-architecture
* Expo local-first / SQLite — https://docs.expo.dev/guides/local-first.md
