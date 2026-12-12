# Organiser and Coach Portals, Score Sources and Design System — Design

Status: **proposal** (December 2026). Builds on Phase 0 of the umpire app
(`docs/umpire-app/DESIGN.md`): official accounts, roles, leases and the scoring
audit log.

Three requests:

1. **Organiser self-service**: an organiser pastes their tournament link and the
   system pulls in players and the schedule automatically.
2. **Score source switch** per tournament: TennisTicker on (if they use it), or
   off with the built-in scoring (umpire app / courtside pages).
3. **Coach portal**: coaches see each of their players' data from every scored
   event, and follow matches live.

Plus: **one professional, clean design** across every web page and the apps.

> **Update (12 Dec 2026): LTA events only, for now.** The platform is currently used only
> for LTA-organised events. LTA handles all entries, so organisers do **not** need
> self-service sign-up or a tournament wizard. An admin pastes the LTA tournament
> address on **Config → LTA Tournament**. That one address then drives everything:
>
> * the order of play is refreshed every 5 minutes;
> * the players (entrants and their LTA profiles) are imported straight away and
>   refreshed every 6 hours, fetching only new entrants and stale profiles;
> * results LTA records appear in Completed / Results, even if TennisTicker never
>   saw the match. They are linked to the TennisTicker match automatically when the
>   feed has it: same day, or an earlier day whose set scores agree.
>
> Sections 3–4 (multi-tournament and the organiser portal) are on hold until
> non-LTA events are needed. Already built and live in the main site:
>
> * **Referee overview** (`/overview`, for referees and admins): matches flash
>   when they start and when they finish, with an optional chime. Final scores
>   show the winner. Each finished result stays highlighted until it is on the
>   LTA website, either detected automatically from LTA or marked "entered" by hand.
> * **Court screens** (`/display`): one full-screen scoreboard link per court for
>   venue TVs. Each screen follows its court (live score → result → next match).
> * **White tennis theme** on every operator page (court green and optic yellow).

---

## 1. What exists today

| Capability | Where | Limitation |
|---|---|---|
| LTA Competitions tournament → player list + profiles (records, WTN, form, titles) | `run_lta_import`, `lta_tournament_players`, `lta_profile_details` | One tournament at a time, started by hand |
| LTA order of play → staged matches per court, refreshed every 5 min | `lta_schedule`, `lta_schedule_tick`, `staged_match_rows` | One global schedule |
| Padel player data (Padel API, FIP) | `/api/v1/padel_import`, `/api/v1/fip_import` | Global |
| TennisTicker feed with pause switch and interval | scraper loop, `/admin` | One feed (one userid/contract/tournid) for the whole server |
| Built-in point-by-point scoring with stats | `manual_scoring.py`, `/score`, umpire API | Stats are per match only; no player-level history |
| Accounts | Admin password; officials with PIN (Phase 0) | No organiser or coach accounts; nothing is per tournament |

The main gap is that **the app is single-tournament**: settings, feed
credentials, the LTA schedule and the courts are global. Self-service for several
organisers needs every tournament to be its own space. That is the first and
biggest piece of work (section 3).

---

## 2. Roles

| Role | Signs in with | Scope | Can |
|---|---|---|---|
| **Platform admin** | password + TOTP | everything | approve organisers, see all tournaments, support |
| **Organiser** | email + password (+ TOTP, recommended) | their tournaments | create tournaments, choose the score source, manage officials, publish/close |
| **Referee / umpire / scorer** | PIN on a device (Phase 0) | assigned tournament(s) | score, as today |
| **Coach** | email + password (+ TOTP) | players linked to them | view player history, stats and live matches |
| **Viewer** (optional) | none | public pages | live scores, results |

Officials from Phase 0 gain a `tournament_id` scope. Organisers and coaches are a
new `users` table with email sign-in, because they are self-service, unlike
officials who are issued codes.

Email sign-in needs outgoing email (verification, password reset, invites).
**Amazon SES** fits, as the server already runs on AWS.

---

## 3. Multi-tournament foundation

New `tournaments` table, and a `tournament_id` on everything that is per event:

```
tournaments
  id, slug (scores.nkpa.co.uk/t/<slug>), name, sport (tennis|padel|mixed),
  organiser_id, status (draft|live|finished|archived), starts_on, ends_on, timezone,
  source_url (LTA / other link), source_kind (lta|manual|csv),
  score_source (builtin|tennisticker|both),
  tt_userid, tt_contract, tt_tournid (encrypted), tt_polling, tt_interval,
  logo, colours, default_format (preset), rule_set,
  created_at, updated_at
```

Per-tournament data: matches (already carry `tournid`), courts, schedule,
officials and assignments, manual scoring states, settings now in
`app_settings`, uploaded logos.

Global state in `server.py` (`CURRENT_TOURNAMENT_ID`, `TT_USERID`,
`lta_schedule` …) becomes **one runtime object per live tournament**:

* One scraper task per tournament with TennisTicker on, each with its own
  credentials, interval and pause switch. gevent handles many of these cheaply.
* One LTA schedule refresher per tournament with an LTA link.
* Socket.IO rooms gain a tournament prefix: `t:<id>:court_<n>`.
* All URLs get a tournament scope: `/t/<slug>/…` for pages and
  `/api/v1/t/<slug>/…` for APIs. The current URLs keep working and point at a
  "default" tournament, so existing vMix and Caspar setups don't break.

**Data isolation:** every query filters by `tournament_id`, enforced in one data
layer rather than in each route. Tests try to reach tournament B's data while
signed in to tournament A.

---

## 4. Organiser portal

### 4.1 Getting an account

* "Run your tournament on Scores" → sign-up (name, organisation, email, password)
  → email verification.
* New organisers start **pending** until the platform admin approves them, so
  strangers can't create tournaments and set off scraping. This can be relaxed
  later (for example, auto-approve LTA-verified venue emails).

### 4.2 New tournament wizard

1. **Paste the link**: an LTA Competitions tournament URL (the format already
   parsed by `LTA_TOURNAMENT_RE`). Other sources later: CSV upload, manual entry.
2. **Preview** (fetched in the background, progress shown):
   * tournament name, dates, venue;
   * events (draws) and player count per event;
   * courts found in the order of play;
   * player list with LTA profile links matched.
   The organiser can untick events (e.g. cover only the finals day).
3. **Sport and format**: tennis or padel per event, default scoring format (from
   the presets), rule set (ITF / LTA / FIP).
4. **Score source** (section 5).
5. **Branding**: logo upload (as on Config today), primary colour, sponsor strip.
   Used on public pages and sent to vMix as `tournament_logo`.
6. **Officials**: invite umpires and scorers (enrolment codes from Phase 0),
   assign courts per day.
7. **Publish**: public pages go live at `/t/<slug>`. The draft stays private
   until then.

### 4.3 Running the tournament

The dashboard has these views:

* **Today**: courts and their current match, scorer device status (from Phase 0's
  live scorers), and an alert when TennisTicker and an umpire disagree.
* **Schedule**: the order of play (refreshed from LTA every 5 min) with manual
  overrides — move a match to another court, set it next, mark walkover.
* **Players**: imported list, profile refresh, merge duplicates (the existing
  players page, scoped).
* **Results**: signed-off results, export CSV, and a "send to LTA" checklist
  (LTA results entry stays manual unless the LTA offers an API).
* **Broadcast**: vMix/Caspar URLs for this tournament, with a copy button.
* **Settings**: score source, feed credentials, branding, close tournament.

### 4.4 Import mechanics

* The import runs as a background job with progress (as `lta_feed_import_status`
  does), so the page never waits.
* LTA politeness: one tournament's import at a time per server, a shared request
  budget across all tournaments, cached profiles (`LTA_REFRESH_HOURS`), and a
  clear User-Agent. **Check the LTA Competitions terms of use for automated
  access** before opening sign-up widely; at scale this may need an agreement
  with the LTA.
* Padel: FIP / Padel API lookups run for padel events, using the existing
  importers.

---

## 5. Score source per tournament

| Setting | What happens |
|---|---|
| **Built-in** (default) | No TennisTicker requests. Scores come from the umpire app, `/score` and commentary scoring. |
| **TennisTicker** | The organiser enters their TennisTicker userid, contract and tournament id. A **Test connection** button fetches once and shows the matches found. Polling with pause and interval, as on `/admin` today. |
| **Both** | TennisTicker scores every court; umpires on chosen courts override it (the umpire's lease locks the feed for that match, as in Phase 0). |

* Credentials are stored **encrypted** (Fernet with a server key from the
  environment), never shown again in full, and never sent to the browser.
* The switch can change mid-event. Turning TennisTicker off keeps the last data
  and hands live matches to built-in scoring.
* The TennisTicker per-match stats call (currently failing for this account) is
  only used when switched on.

---

## 6. Coach portal

### 6.1 Linking coaches to players

A coach must only see players they genuinely coach. Many players are juniors, so
this needs care under UK GDPR and LTA safeguarding expectations:

1. The coach creates an account and requests a link to a player (search by name or
   LTA profile).
2. The **player approves**, or **a parent/guardian for under-18s**, through an
   emailed link. The organiser of a tournament the player is in can also verify a
   link for that event only.
3. Links can be revoked by the player, parent or platform admin. Every view by
   a coach is logged.
4. Optional: the LTA coach accreditation number is recorded on the coach's profile.

Player identity across tournaments uses the **LTA profile id** (already scraped,
`LTA_PROFILE_RE`) or the FIP / Padel API id for padel, plus the existing alias
merging. This lets a player's data follow them from event to event.

**Before launch:** a short Data Protection Impact Assessment, a privacy notice
covering coaches, a retention period for point-by-point data, and a lawful-basis
decision (consent from the player/parent is simplest).

### 6.2 What a coach sees

**Player page**

* Upcoming matches (court, time, opponent, with LTA profile/record).
* Results history across every tournament on the platform, with scores.
* **Aggregate stats** over chosen matches or a date range: serve % (1st in,
  1st/2nd won), aces and double faults per service game, break points
  saved/converted, return points won, winners and unforced errors, net points,
  deciding sets, tiebreak record, average match length.
* **Trends**: each stat over the last N matches (line or bar charts), and against
  the field average at those events.
* **Serve map** (once the umpire app records placement): wide / body / T by side,
  and the win % for each.
* Opponent scouting: the same views for an upcoming opponent, limited to public
  data (results, and stats only if the opponent's own settings allow).

**Match page**

* Final score, set-by-set, duration.
* Stats side by side, per set and for the match.
* **Point-by-point log**: every point with server, serve number, outcome and
  score. Filter by break points, deuce games, tiebreaks.
* Momentum chart (points won over time; already drawn for commentary from
  `match_history`).
* Export as CSV/PDF.

**Live**

* A live board for any linked player's match in progress: score, server, serve
  number, live stats and the last few points, pushed over Socket.IO as the umpire
  scores (no refresh).
* Notifications (email or web push): "Match starting on Court 3", "Set won
  6-4", "Match finished".
* Live data is only as rich as the scoring. Umpire-scored courts give full
  point detail. TennisTicker-only courts give just the score (TennisTicker's feed
  has no aces or faults, as found earlier).

### 6.3 Data model additions

```
users                (organisers, coaches, platform admins; email, password hash, totp, status)
players              (stable identity: lta_profile_id / fip_id / padel_id, name, dob year, country)
player_aliases       (exists; extend to map feed names → players.id)
coach_links          (coach_id, player_id, status pending|approved|revoked, approved_by, approved_at)
consents             (player_id, guardian_email, scope, granted_at, revoked_at)
match_players        (matchid, tournament_id, side, player_id) - who played, for history
point_log            (matchid, n, set, game, server_player, serve_no, outcome, detail json, ts)
                     - the umpire app's event log as queryable rows (today it is JSON in manual_scores)
access_log           (user_id, player_id, what, at)
```

---

## 7. Design system

Goal: every page looks like one professional product. It should be calm,
consistent and easy to read courtside and in an office.

* **Started in Phase 0:** `static/css/ui.css` defines tokens (colours, type,
  spacing, radius) and components: top bar, page header, card, form field,
  buttons, table, badge, notice, segmented control and menu. The new scorer
  sign-in and Admin → Officials pages use it.
* **Theme (decided Dec 2026)**: white tennis theme on every page, operator pages
  included. White surfaces, court green `#1f6f43` as the accent, optic yellow
  `#d7e84a` for serve and highlights, dark green-black text. White also reads
  best courtside in daylight.
* **Typography**: Inter (self-hosted, no third-party font calls), tabular
  numbers for scores, a single type scale.
* **Content**: plain labels, no emoji in navigation, consistent verbs ("Add",
  "Save", "Sign out"), empty states that say what to do next.
* **Accessibility**: WCAG 2.2 AA contrast, visible focus, keyboard navigation,
  minimum 44 px touch targets (64 px on scoring buttons).
* **Apps**: the umpire app uses the same tokens (exported as a JSON token file
  shared by CSS and React Native), so the app and website look like one family.
* **Rollout order** (one page per change, each reviewed with screenshots):
  admin → config → players → schedule → results → dashboard/live matches →
  `/score` → commentary `/stats`. **Broadcast graphics** (Caspar/vMix overlays)
  are out of scope; they follow each event's broadcast style.

---

## 8. Security summary

* Tenant isolation enforced in the data layer, with tests.
* Email/password users: argon2/scrypt hashes, email verification, rate-limited
  sign-in, TOTP for organisers and platform admins, session cookies `Secure` +
  `HttpOnly` + `SameSite=Lax`, and CSRF tokens on all forms (needed once
  self-service accounts exist).
* Feed credentials encrypted at rest; secrets only in environment/SSM.
* All write endpoints authenticated. The remaining open ones from the earlier
  review (schedule staging, graphics actions, court next, imports) move behind
  organiser/admin sign-in during the multi-tournament work.
* Audit logs: scoring (Phase 0), coach data access, organiser setting changes.
* Backups: nightly Postgres dumps to S3 with a 30-day retention.

---

## 9. Delivery plan

| Phase | Scope | Size | Depends on |
|---|---|---|---|
| **U1–U4** | Umpire app phases 1–4 (engine, app MVP, officiating, polish) | ~5–6 weeks | Phase 0 ✔ |
| **D1** | Design system: light/dark tokens, restyle admin, config, players, schedule, results | ~1 week | — |
| **M1** | Multi-tournament foundation: `tournaments`, scoping, per-tournament runtimes, `/t/<slug>` URLs, default-tournament compatibility, isolation tests | ~2–3 weeks | — |
| **O1** | Organiser accounts (email, SES, TOTP, approval), tournament wizard (LTA link → preview → import), score source switch with encrypted TennisTicker credentials | ~2 weeks | M1 |
| **O2** | Organiser dashboard: today view, schedule overrides, results export, broadcast links, official invites | ~1.5 weeks | O1 |
| **C1** | Player identity (`players`, `match_players`), point log table, coach accounts, consent/linking flow, DPIA and privacy notice | ~2 weeks | M1 |
| **C2** | Coach player and match pages, aggregate stats and trends, live board, notifications, exports | ~2 weeks | C1, U2 (rich data needs the umpire app) |
| **D2** | Restyle dashboard, live matches, `/score`, commentary | ~1 week | D1 |

The umpire app (U) and the design system (D1) can run alongside M1.

---

## 10. Decisions needed

1. **Who can become an organiser**: approval by you (recommended) or open sign-up.
2. **Hosting**: all tournaments on one server (`scores.nkpa.co.uk/t/<slug>`,
   recommended), or a separate server per organiser.
3. **Charging**: whether organisers or coaches pay. This affects whether billing
   (Stripe) belongs in O1/C2.
4. **Coach consent model**: player/parent approval (recommended), or organiser
   verification only.
5. **LTA**: whether to ask the LTA about permission or an API for automated
   imports before opening sign-up.
6. **Theme for portals**: light by default (recommended), or dark everywhere.
