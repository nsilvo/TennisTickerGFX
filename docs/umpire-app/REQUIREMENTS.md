# Umpire App — Requirements for a Professional Chair-Umpire Setup

Status: draft for review, 12 Dec 2026.

This document lists what the umpire app needs so a chair umpire can run a match to the
standard of a Grand Slam show court. It covers four areas:

* the screen layout and tabs;
* player colours that follow the players;
* a picture of the court as the main way of scoring;
* doubles, with full control of who serves and who receives.

It builds on [DESIGN.md](DESIGN.md), which already defines the rules detail:
* §7: what the umpire records, fault types, lets, point endings, officiating events and timers;
* §8: rule sets;
* §9: security, sync and audit.

Those sections still apply and are referred to rather than repeated.

Priorities: **M** = must have for the first professional-grade release, **S** = should
have, **C** = could have later.

**Build status (12 Dec 2026):** build steps 1–3 (§12) are built in `umpire-app/`:
* the six tabs, with the score header and match clock on every tab;
* the tablet landscape side rail;
* player colours and initials, the ends animation and the change-ends banner;
* the court picture with server and receiver markers and the target box, plus the
  two-button alternative;
* break timers on the Score screen with all six adjust controls and haptic warnings;
* the match clock, with set times, suspensions, manual pause and start-time
  correction;
* Let;
* the Log tab.

**The server is the authority.** A phone whose score differs from the server's, with
nothing left to send, takes the server's score. A referee can reset a match from the app's
Match tab or the web scoring page. That throws away the match's scoring on the server and
records the reset in the audit log. Every phone holding a copy of the match wipes it (score,
events, notes, timers, colours) the next time it talks to the server, and any points it still
had queued are refused.

The chair position setting (§2.3) isn't needed: the picture is always drawn from the
chair, so only which player is at the umpire's left matters, and the app already
tracks that.

Timer adjustments, lets, colours and clock corrections are kept in a local log on the
device and shown on the Log tab. They aren't sent to the server yet: that needs a
server action for non-scoring events, which goes in the next deploy. Everything else
in §4.3, §5 onwards and §7 is still to build.

---

## 1. Principles

1. **One tap per point.** The fastest path, tapping the side that won, never needs
   more than one tap. Every extra detail is optional, and the next tap dismisses it.
2. **The screen matches what the umpire sees.** The court is drawn from the chair's
   point of view. Players, colours and ends move when the players move.
3. **Colour is never the only signal.** Every coloured element also carries the
   player's initials or name, so the app works for colour-blind officials and in
   direct sun.
4. **Nothing is lost.** Every tap is saved on the device before the screen changes,
   then synced (DESIGN §9.4–9.5). This applies to every new feature here.
5. **Same score everywhere.** Every new piece of match state goes into both scoring
   engines: Python on the server, TypeScript in the app. Both must keep passing the
   parity test after every action.

---

## 2. Screen layout and tabs

### 2.1 Tabs (M)

A tab bar along the bottom (phone), or a side rail (tablet landscape). The score
header (§2.2) stays visible on every tab.

| Tab | Purpose |
|---|---|
| **Score** | Main scoring: the court picture (§4), serve strip, point entry, undo, and the break timers at a change of ends or set break, which the umpire can adjust there (§9.1). Opens here by default. |
| **Officiating** | Code and time violations, medical, toilet/attire breaks, challenges, overrules, suspension, new balls, score correction (DESIGN §7.5). The penalty ladder state is shown per player. |
| **Timers** | Shot clock, changeover, set break, warm-up, MTO, toilet, suspension, plus match and set durations. The active timer also shows as a bar on the Score tab. |
| **Stats** | Live match statistics per player or team (aces, DFs, 1st serve %, points won on 1st/2nd serve, break points, winners, unforced errors, net points), per set and for the match. |
| **Log** | Point-by-point timeline with game and set separators. Tap an entry to see its detail. Corrections are made here, with a reason, and are audited. |
| **Match** | Players, format, rule set, officials, toss result, serving and receiving order, colours, ends, sync & audit status, and sign-off. |

* (M) Switching tabs never interrupts scoring: a running timer keeps running, and the
  next point can be entered straight after returning to Score.
* (S) A badge on a tab shows something needing attention: a timer expiring, a
  pending ball change, or an unsynced correction.
* (M) Every tab works offline.

### 2.2 Score header (M, always visible)

* Both players or teams, each with a **colour chip and initials**. The order is
  fixed, player 1 on top, as on TV score bugs. Ends are shown by the court picture,
  not by reordering the header.
* Set scores, games in the current set, points (or tiebreak points), and a
  **serving ball icon** next to the current server's name. In doubles that's the
  individual player, not just the team.
* 1st / 2nd serve state.
* **Total match time** (§9.2), always running and visible, with the current set's time
  beside it in smaller text.
* Flags: break point, set point, match point, golden or star point (padel), tiebreak,
  final-set tiebreak.
* The sync pill (Synced / Sending N / N saved on phone / offline).

### 2.3 Device layouts

* (M) **Tablet landscape** (iPad 11" and 13", Android 10–13" tablets). This is the
  primary professional layout. Court picture in the centre, serve strip below,
  Undo and the active timer on the right, tabs as a side rail.
* (M) **Phone portrait**: the current layout plus tabs. The court picture is drawn
  narrower, with the net across the middle.
* (S) **Phone landscape** for umpires who mount phones on the chair.
* (M) Choose the **chair position** at setup: the chair is on the left or right of
  the net post as the umpire sees it. The court picture is drawn from that
  viewpoint, so "left end" on screen is the umpire's left.
* (S) Left-handed layout: Undo and the serve strip swap sides.

### 2.4 Display modes

* (M) Light (daylight), high-contrast sunlight, and dark (indoor and night). The
  umpire switches with one tap from the header; the choice is remembered per
  device.
* (M) The screen stays awake during a match.
* (S) Guided Access (iOS) and screen pinning (Android) guidance, so the umpire
  can't leave the app by accident.

---

## 3. Player colours

### 3.1 Choosing colours (M)

* At match setup, each side is given a colour from a curated palette. Defaults:
  side 1 **blue**, side 2 **orange**. The palette is checked for:
  * contrast against the court surface colours (grass green, clay red, hard-court
    blue and green, padel blue);
  * clear separation for the common colour-vision deficiencies;
  * readability in all three display modes.
* The umpire can change either colour at setup, or later from the Match tab.
  The app won't let both sides have the same colour.
* (S) Optional matching to clothing: the umpire picks the closest palette colour
  to what each player is wearing, so "the player in red" on court is red on screen.
* (S) The tournament admin can set default colours per court or event. For example,
  a show court could use colours that match its TV graphics.
* **Doubles:** each team has one colour. The two partners are told apart by
  initials and by a lighter or darker shade of the team colour (§5.4).

### 3.2 Where the colour follows the player (M)

The colour belongs to the player, not to a screen position. When the players change
ends, their colour moves with them.

* Score header chips and name labels.
* The player's half of the court picture: a tint plus their initials (§4).
* Point buttons, if the umpire uses buttons instead of the court picture.
* Serve strip highlight while that player is serving.
* Stats tab columns, Log tab entries ("Game — Smith" in Smith's colour) and timers
  that belong to a player (MTO, toilet).
* Officiating tab: each player's violation ladder.

### 3.3 Ends (M)

* The court picture always shows which player is at which end.
* At a change of ends, the app shows a full-width "**Change ends**" banner. After
  the next tap (or 2 seconds), the two halves animate across so each player's
  colour and initials land at their new end. The point buttons swap with them.
* The change-of-ends banner starts the break timer on the Score screen (§9.1).
* The engine works out ends from games played and tiebreak points, as it does now.
  The umpire can still swap ends by hand, and the swap is logged.
* (S) A small "ends" icon in the header, showing the chair, the net and each
  player's colour, for umpires on phones.

### 3.4 Graphics output (S)

* `p1_colour` and `p2_colour` (hex) are added to the vMix and Caspar feeds, plus
  `server_name` for the individual server in doubles. Graphics can then use the same
  colours if production wants that.

---

## 4. Court picture (the main scoring surface)

### 4.1 Drawing (M)

* A top-down court drawn from the chair's viewpoint, with the net across the
  middle of the screen.
  * Tennis: singles or doubles lines as appropriate, service boxes, centre mark.
  * Padel: 10 × 20 m court, service lines, the glass and mesh walls drawn as
    borders.
* Each half is tinted in the colour of the player or team currently at that end.
  Their **initials** are shown large, and their surname small.
* **Player markers** show where each player stands for the next point:
  * the server, with a ball icon, behind the correct half of the baseline:
    deuce court on an even point count, ad court on odd;
  * the receiver, in the diagonally opposite service court;
  * in doubles, the server's partner at the net and the receiver's partner, each
    with their own initials.
* The **target service box** for the next serve is outlined.
* The court surface colour follows the tournament setting (grass, clay, hard,
  padel). The tint and contrast rules in §3.1 apply on every surface.

### 4.2 Scoring by tapping the court (M)

* **Tap anywhere in a half to give the point to the player at that end.** Each half
  is a target of at least half the court, so it's as fast as the current buttons.
* The **serve strip** sits under the court: **Fault**, **Let**, **Ace**, and
  **Double fault** (on the second serve). It stays as explicit buttons because these
  are the most frequent taps.
* After a point, the markers move to the next serving positions with a short
  animation of 150 ms or less. The animation never blocks the next tap.
* (M) A setting switches back to two big buttons (the current design) for umpires
  who prefer them. Colours, ends and the serve strip behave the same way.
* (M) Undo is always one tap away and reverses the last action, including a change
  of ends.

### 4.3 Detail by tapping where the ball went (S; off by default)

When detail mode is on:

* **Fault location.** After **Fault**, tap where the serve landed. Tapping the net
  band means `net`, beyond the service line means `long`, and outside the sideline
  means `wide`. The fault type is worked out from the tap. A small chip row offers the
  types that can't be shown by location: `foot`, `miss`, `partner`, `fixture` and
  `time` for tennis; `mesh`, `height` and `bounce` for padel.
* **Serve placement.** On an in-serve, tapping inside the box gives **Wide / Body /
  T**, worked out from where in the box.
* **Point ending.** After the point is given, a sheet offers the likely endings
  (DESIGN §7.4). In doubles it asks **who** hit the last shot. Tapping the court
  records where the winner or error landed.
* The next serve tap always dismisses the detail sheet, so detail never costs the
  umpire time.
* The recorded positions feed stats: serve placement split and error-location heat
  maps (§8).

### 4.4 Accuracy and safety

* (M) Taps are accepted only once the finger lifts, and only when the finger stayed
  within one half, so a slip doesn't award a point. Accidental taps within 300 ms
  of the previous point are ignored, and the time window can be configured.
* (M) Every point tap gives a haptic tick, and the awarded half flashes in its
  player's colour.

---

## 5. Doubles

### 5.1 Setup (M)

* Each side is a team of two named players, taken from the feed or schedule and
  editable. Each player gets their initials and an individual shade of the team
  colour.
* **Toss:** which team won, and their choice of serve, receive, end or defer. The
  other team then makes theirs.
* **Serving order for the set:** which team serves first, which player serves
  first for that team, and which player serves first for the other team. The app
  shows the resulting sequence, e.g. *A1 → B1 → A2 → B2*.
* **Receiving positions for the set:** for each team, which player receives in the
  deuce court and which in the ad court.
* At the start of every set, the app asks whether the serving and receiving order
  changes, as both teams are allowed to choose again. It defaults to keeping the
  current order.

### 5.2 During play (M)

* The engine works out the **individual server** for every game. Games alternate
  between the teams, and within each team the two players alternate. It also works
  out the **individual receiver** for every point, from the deuce/ad court and that
  team's receiving positions.
* Tiebreaks follow the same rotation. The first server serves one point, then each
  following server serves two.
* The header, court picture and Log always name the individual server and receiver.
* Stats are kept for each player: aces, DFs, serve points won, and (in detail mode)
  winners and errors by the player who hit them.

### 5.3 Corrections (M)

These follow the ITF Rules of Tennis (wrong server, wrong order of receiving), and
FIP for padel.

* **Wrong server:** the umpire taps "Wrong server". The app records it, keeps the
  points already played, and puts the correct partner in as server, as the rules
  require. If the game has already finished, the order changes from then on.
* **Wrong receiving order:** the current game continues as it is, and the correct
  order resumes from the next game in which that team receives.
* Every correction is an engine event in the audit log.

### 5.4 Padel (M)

* Padel is almost always doubles. It uses the same setup, the same rotation, and the
  golden or star point rules that are already in the engine. On a golden or star
  point, the app also asks **which receiver** takes it, since the receiving team
  chooses (DESIGN §7.7).

### 5.5 Engine changes required (M)

* New match state:
  * `players` per side, one or two each;
  * `serve_order` per set (team first, and the player order within each team);
  * `receive_order` per set (each team's deuce and ad receiver);
  * the current individual server and receiver, worked out from the above.
* New actions: `doubles_order` (set at the start of a set or corrected), and
  `wrong_server` / `wrong_receiver`.
* Both engines get the same change. `scripts/make_parity_vectors.py` generates
  doubles matches, including order changes between sets and corrections, and
  `npm test` must match the Python engine after every action.
* The `start` event and the server's `apply_manual_action` take the new fields,
  and old (singles) logs replay unchanged.

---

## 6. Choosing and changing the server (M)

* **Singles:** at setup, the toss decides who serves first; the umpire taps the
  player's name or their half of the court. Before the first point the server can
  be changed freely. After that, it can only be changed with "Change server
  (correction)", which needs a reason and is logged.
* **Doubles:** see §5. The umpire picks the individual first server for each team.
* Wrong-server handling (§5.3) applies to singles too: the points stand and the
  correct server serves from the next point.
* The server is shown in four places: the ball icon in the header, the server marker
  on the court picture, the serve strip tinted in the server's colour, and the Log.

---

## 7. Umpire calls and announcements (S)

These help the umpire read out calls in the standard form. Nothing is spoken by the
app unless spoken score is turned on (DESIGN §9.3).

* After each point, the call is shown large for 2 seconds or until the next tap:
  **"15–love"**, **"Deuce"**, **"Advantage Smith"**, **"Game Smith"**,
  **"Game and first set Smith, 6 games to 4"**, **"Smith leads 3 games to 2, first
  set"**.
* Tiebreak calls ("3–2 Smith") and final-set calls follow the rule set.
* Violation announcements, e.g. "Code violation, racquet abuse, warning, Smith"
  (already in DESIGN §7.7).
* **Pre-match script** on the Match tab: introduction, toss, warm-up time and "Time"
  prompts, taken from the event, players and rule set.

---

## 8. Statistics (Stats tab)

* (M) For each player or team, for each set and for the match: aces, double faults,
  1st serve %, points won on 1st serve and on 2nd serve, break points won/faced,
  service games won, return points won, total points won, and longest point streak.
* (S) With detail mode on: winners and unforced/forced errors (per player in
  doubles), net points won, serve placement split (Wide / Body / T), error-location
  heat maps, average rally length and point duration.
* (M) Every stat comes from the event log, so a correction or undo fixes it at once.
* (S) Stats go to the server for the commentary and players pages (DESIGN §10).

---

## 9. Officiating, timers and match flow

These are specified in DESIGN §7.5–7.7 and §8.

### 9.1 Break timers on the Score screen (M)

At every change of ends and set break, the timer appears on the main scoring screen
itself, so the umpire never has to switch tabs.

* **Starts automatically** when the game that triggers the break is entered:
  * changeover: 90 s, with no changeover after the first game of a set;
  * set break: 120 s;
  * tiebreak change of ends: no break, so no timer, just the banner.
  The durations come from the rule set.
* **Shown large over the court picture**, the size of the score. It shows the type
  (Changeover / Set break), the time remaining, and the players' colours at their
  new ends. The court stays visible under it.
* **The umpire can change it while it runs**, with one tap each:
  * **−10 s / +10 s** to nudge the time;
  * **Pause / Resume**;
  * **Restart** from the full duration;
  * **Set time**: type an exact remaining time;
  * **End now**, for example when players return early.
* **Warnings and the end:** a haptic and visual alert at 30 s and 15 s, configurable
  per rule set. At 0 the timer flashes and buzzes for "Time". The shot clock then
  starts automatically if the rule set says so.
* **Scoring is never blocked.** Tapping a point or a serve result ends the break
  timer, which is logged as ended early, and scores the tap as normal.
* **Every change is logged** with its time and amount (e.g. "Changeover +10 s", "Set
  break ended at 1:12"). It's visible in the Log tab and goes to the server, so
  breaks can be checked against the rules later.
* **Default changes for the rest of the match:** from the timer, the umpire can
  change the duration for all later breaks of that type. This is for events that
  run a different break time, or for heat rules. It's logged as a rule change.
* (S) **Other timers on the Score screen:** a medical time-out, toilet break or
  suspension started from the Officiating tab also shows on the Score screen, as a
  bar at the top, with the same controls.
* (S) **Graphics:** the timer's type and remaining time go to the graphics feed
  (`timer_kind`, `timer_remaining`), with any adjustment included.

### 9.2 Match time (M)

The total match time is always shown in the Score screen header (§2.2), on every tab.

* **When it starts:** the first serve of the match. This is the usual official
  match time, and the rule set can change it. The "Players on court" and warm-up
  times are recorded separately (DESIGN §7.1).
* **Format:** `1:47` (hours:minutes) in the header. Tapping it shows the detail.
* **Detail sheet:** time per set, the current set, time spent on changeovers and set
  breaks, suspension time, MTO time, and the start and finish clock times.
* **Suspensions:** during a suspension the match clock pauses and a suspension clock
  counts up. Whether rain or light delays count towards the match time is a
  rule-set setting; by default they don't. Both totals are kept either way.
* **Correction:** if the umpire started the match late in the app, they can set the
  real start time (e.g. "started at 14:32"). Every change is logged with a reason,
  and the umpire can pause or resume the clock by hand for an unusual stoppage.
* **Not affected by the device:** the clock is worked out from event times corrected
  by the server clock offset. An app restart, a phone lock or a time-zone change
  never resets or skips it.
* **Outputs:** match and set durations go to the server with the events. They appear
  in results ("Duration 2h 14m"), on the Stats tab, and in the graphics feed
  (`match_time`, `set_time`) for an on-screen match clock.

### 9.3 Other tabs

* (M) **Officiating tab:** one big button per event type. Each opens a short form
  (player, category, outcome), and the outcome comes from the rule set's ladder.
  Each player's current ladder position is visible.
* (M) **Timers tab:** every timer in one place: the shot clock, which starts
  automatically when the score is entered (a rule-set setting) and pauses with one
  tap; the break timers (§9.1); warm-up, MTO, toilet, suspension, match and set
  durations. Every timer has the same adjust controls as §9.1, and every timer
  ending gives a haptic buzz and a flash.
* (S) **Challenges** (electronic line review, where the event has it): count
  remaining per player per set; result upheld or overturned, which leads to a replay
  or a point award.
* (M) **New balls:** a reminder at the configured game counts, and the change is
  logged.
* (M) **Suspension:** the reason is recorded and the score frozen; on resuming, the
  app offers warm-up and court-change options.

---

## 10. Integration with the rest of the system

* (M) Every new field (colours, doubles order, individual server, detail data) goes
  through the existing signed event sync and audit chain. The server engine applies
  them identically.
### 10.1 Live score bug for vMix, Caspar and other graphics (M)

The umpire's score drives the on-air score bug directly. No operator re-keys anything.

**What already works (checked on production, 12 Dec 2026):**
* Each umpire action is applied on the server as it arrives. The umpire's score then
  replaces the TennisTicker score for that match in every feed.
* Caspar and the web overlays are pushed the change over Socket.IO straight away.
* `/api/v1/vmix` (and `?court=`) shows it on vMix's next poll: points, games, sets,
  server, serve number, status and live stats. The test match on Test Court 99
  showed 2–2, 40–40 with the right server while it was being umpired.
* The `start` event locks the match to the umpire, so the feed can't overwrite
  the umpire's score.

**Requirements:**

* (M) **Speed.** From the umpire's tap to the score on air, within 1 s when the
  device is online, measured end to end:
  * The app sends each action as soon as it's saved; it doesn't wait for a batch.
  * The server pushes each change to Caspar and the overlays at once.
  * The vMix data source's refresh is set to 1 s (documented in the setup guide).
* (S) **vMix push.** For changes faster than polling allows, the server can push to
  vMix's Web API directly (`SetText` on a named title input) each time the score
  changes. It's configured per court: vMix address, title input, and field mapping.
  Polling stays as the fallback.
* (M) **Undo and corrections go on air at once**, exactly like a point.
* (M) **Catching up after being offline.** When a device reconnects with a queue of
  points, the server applies the whole batch, then pushes **one** update with the
  current score. The bug jumps to the right score; it doesn't replay every point.
  The server currently pushes once per action, so this needs a change.
* (M) **Staleness is visible to the operator.** New columns:
  * `score_source`: `umpire` or `feed`;
  * `umpire_online`: true if the umpire device synced in the last 30 s;
  * `score_age_s`: seconds since the last umpire update.
  The operator can then see if a court's umpire has gone offline and the bug is
  frozen. (S) An option per court hides the bug automatically after N seconds of
  staleness.
* (M) **Stable rows.** Courts keep their row positions in `/api/v1/vmix`, which is
  sorted by court, so a vMix title bound to a row doesn't jump to another court when
  a match starts or ends.
* (S) **More fields for the bug:**
  * `p1_colour` and `p2_colour` (§3);
  * `server_name` and `receiver_name` (individual players in doubles);
  * `point_in_play` (Start of Point pressed);
  * `last_point` (ACE, DOUBLE FAULT, BREAK, …);
  * `call_text` (the umpire call, §7);
  * `match_time` and `set_time` (§9.2);
  * `shot_clock`, `timer_kind` and `timer_remaining` (§9.1);
  * `violation` (the latest, for a lower third);
  * break, set and match point flags, and golden or star point (DESIGN §10).
* (S) **Ready-made templates:** a vMix GT score-bug title and a Caspar HTML template,
  both bound to these columns, so a new event only needs the court name set.
* (C) **Other systems:** the same data as a generic JSON / WebSocket feed (it exists
  already), documented for other graphics engines such as Singular, Ross or
  Chyron.
* (S) **Referee desk view:** a web page showing every court's umpire device: score,
  sync state, battery, active timer, and any pending correction or violation.
* (C) A score-only display mode, for a second device on the chair, a courtside
  scoreboard, or the player benches.

---

## 11. Non-functional requirements

| Area | Requirement |
|---|---|
| Speed | Every tap shows on screen within 50 ms. The court animation never delays the next tap. |
| Offline | Everything in this document works with no network. Sync catches up afterwards. |
| Reliability | No action can be lost by an app kill, crash, battery death or server restart (already tested in `scripts/e2e.ts`; extend it to doubles and corrections). |
| Accuracy | Engine parity across thousands of generated singles and doubles matches. |
| Accessibility | Colour is never the only signal. Minimum 64 pt main targets. Font scaling respected. Contrast meets WCAG AA in all three modes. |
| Battery | A 4-hour match on a tablet at full brightness uses under 50% of the battery. Battery level is sent to the referee desk. |
| Security | As DESIGN §4: enrolled devices only, PIN plus biometrics, encrypted local database, signed sync. |
| Audit | Every correction, override and manual change has a reason, an official and a timestamp, and is in the hash-chained log. |

---

## 12. Suggested build order

1. **Tabs and tablet landscape layout.** Score, Officiating, Timers, Stats, Log and
   Match, with the always-visible header.
2. **Player colours, ends and break timers.** Palette, colour that follows the
   player, the change-of-ends animation, and the adjustable changeover and
   set-break timers on the Score screen (§9.1), and the match clock (§9.2).
3. **Court picture scoring.** Drawing, half-court taps, serve strip, server and
   receiver markers, and the option to switch back to buttons.
4. **Doubles.** Engine changes in both engines with parity tests, then setup,
   rotation, corrections and per-player stats.
5. **Timers and officiating tab.** Shot clock, changeover, violations with ladders.
6. **Detail mode.** Fault and serve placement by tapping the court, point endings,
   then the heat maps.
7. **Announcements, the extra graphics columns, vMix push and the referee desk
   view.** The basic live score bug works already; the one-update catch-up and the
   staleness columns (§10.1) are small server changes that can go in the next
   deploy.

Steps 1–3 can be built and tried on court without any server change. Step 4 needs a
server deploy, because the Python engine changes too.

---

## 13. Decisions needed

1. **Default colours.** Use a fixed blue/orange palette, match clothing, or follow
   per-court settings from admin?
2. **Main device.** Tablet-first (as at professional events), or phone-first with
   tablet support?
3. **Court picture vs buttons as the default** for new umpires.
4. **Detail mode.** Which events will actually record fault types, serve placement
   and winners/errors? It needs a trained umpire and adds stats, but slows untrained
   ones.
5. **Graphics.** Should TV graphics use the umpire app's player colours?
6. **Challenges.** Will any event have electronic line review, so the challenge
   counter is needed?
