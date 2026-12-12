"""
Generate parity vectors: random matches played through the server's scoring engine
(manual_scoring.py), recording what the app's engine must reproduce after every event.

    python3 scripts/make_parity_vectors.py <path to repo root> <count> <out.json>
"""
import hashlib, json, random, sys

sys.path.insert(0, sys.argv[1])
import manual_scoring as ms  # noqa: E402


def state_hash(state):
    core = {k: state.get(k) for k in ("sets", "games", "points", "server", "serve", "winner", "status", "deuces")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


def apply(state, action, body, padel):
    """Same order and rules as server.apply_manual_action (no feed involved)."""
    side = int(body.get("side") or 0)
    if action == "start":
        if state is not None:
            return state
        rules = ms.rules_for_preset(body["preset"]) if body.get("preset") in ms.PRESETS else ms.default_rules(padel)
        rules = ms.set_rules(ms.new_state(rules), body.get("rules") or {})["rules"]
        state = ms.new_state(rules, server=side if side in (1, 2) else 1)
        if body.get("status") in ("warmup", "live"):
            state["status"] = body["status"]
        state["feed_lock"] = bool(body.get("lock"))
        state["preset"] = body.get("preset") if body.get("preset") in ms.PRESETS else ""
        if isinstance(body.get("doubles"), dict):
            ms.init_doubles(state, body["doubles"])
        return state
    {"point": lambda: ms.point(state, side, str(body.get("kind") or "normal")),
     "game": lambda: ms.award_game(state, side),
     "ace": lambda: ms.ace(state),
     "fault": lambda: ms.fault(state),
     "penalty": lambda: ms.penalty(state, side),
     "undo": lambda: ms.undo(state),
     "server": lambda: ms.set_server(state, side, body.get("player")),
     "doubles": lambda: ms.set_doubles(state, body.get("order"), body.get("recv")),
     "games": lambda: ms.adjust_games(state, side, 1 if int(body.get("delta") or 1) > 0 else -1),
     "rules": lambda: (ms.set_rules(state, ms.rules_for_preset(body["preset"]) if body.get("preset") in ms.PRESETS
                                    else body.get("rules") or {}),
                       state.__setitem__("preset", body.get("preset") if body.get("preset") in ms.PRESETS else "")),
     "status": lambda: ms.set_status(state, str(body.get("status") or "")),
     "end": lambda: ms.end_match(state, side, str(body.get("reason") or "")),
     "lock": lambda: state.__setitem__("feed_lock", bool(body.get("locked"))),
     "complete": lambda: ms.confirm_result(state)}[action]()
    return state


KINDS = ["normal"] * 6 + ["winner", "winner", "forced_error", "unforced_error", "unforced_error"]


def pair(rng):
    return [rng.choice([0, 1]), rng.choice([0, 1])]


def random_event(rng, state):
    r = rng.random()
    if state.get("dbl") and not state["winner"]:
        # New set: the teams may choose a new serving order / receiving positions
        if not any(state["points"]) and state["games"] == [0, 0] and rng.random() < 0.5:
            return "doubles", rng.choice([{"order": pair(rng)}, {"recv": pair(rng)}, {"order": pair(rng), "recv": pair(rng)}])
        if r < 0.01:
            return "server", {"side": rng.choice([1, 2]), "player": rng.choice([0, 1])}   # wrong-server fix
        if r < 0.015:
            return "doubles", {"recv": pair(rng)}
        if r < 0.017:
            return "doubles", {"order": [rng.choice([0, 1, 2]), 1]}                     # invalid: ignored
    if state["winner"]:
        return rng.choice([("complete", {}), ("undo", {}), ("point", {"side": 1})])
    if r < 0.55:
        return "point", {"side": rng.choice([1, 2]), "kind": rng.choice(KINDS)}
    if r < 0.70:
        return "fault", {}
    if r < 0.76:
        return "ace", {}
    if r < 0.83:
        return "undo", {}
    if r < 0.86:
        return "game", {"side": rng.choice([1, 2])}
    if r < 0.875:
        return "penalty", {"side": rng.choice([1, 2])}
    if r < 0.885:
        return "server", {"side": rng.choice([1, 2])}
    if r < 0.895:
        return "games", {"side": rng.choice([1, 2]), "delta": rng.choice([1, -1])}
    if r < 0.91:
        return "status", {"status": rng.choice(["suspended", "live", "warmup"])}
    if r < 0.915:
        return "rules", {"preset": rng.choice(list(ms.PRESETS))}
    if r < 0.918:
        return "rules", {"rules": {"deuce_mode": rng.choice(["golden", "star", "advantage"]), "best_of": rng.choice([1, 3, 5, "3", 7])}}
    if r < 0.921:
        return "end", {"side": rng.choice([1, 2]), "reason": rng.choice(["retired", "walkover", "default"])}
    return "point", {"side": rng.choice([1, 2])}


def main():
    root, count, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    rng = random.Random(20261212)
    matches = []
    for n in range(count):
        padel = rng.random() < 0.4
        presets = [k for k in ms.PRESETS if k.startswith("padel") == padel]
        start = {"preset": rng.choice(presets + [""]), "side": rng.choice([1, 2]), "status": rng.choice(["live", "warmup"]),
                 "lock": True}
        if padel or rng.random() < 0.35:
            start["doubles"] = {"order": pair(rng), "recv": pair(rng)}
        if rng.random() < 0.2:
            start["rules"] = {"star_deuces": rng.choice([2, 3]), "tiebreak_points": rng.choice([7, 10])}
        state = apply(None, "start", start, padel)
        events = [{"type": "start", "data": start, "hash": state_hash(state)}]
        if state.get("dbl"):
            events[0]["dbl"] = ms.doubles_view(state)
        for _ in range(rng.randint(40, 420)):
            action, body = random_event(rng, state)
            apply(state, action, body, padel)
            ev = {"type": action, "data": body, "hash": state_hash(state)}
            if state.get("dbl"):
                ev["dbl"] = ms.doubles_view(state)
            events.append(ev)
        g1, g2 = ms.point_labels(state)
        st = ms.stats(state)
        matches.append({"padel": padel, "events": events, "final": {
            "labels": [g1, g2], "flags": ms.point_flags(state), "change_ends": ms.change_of_ends(state),
            "winner": state["winner"], "rules": state["rules"], "stats": {"1": st[1], "2": st[2]},
            "deciding": ms.deciding_point(state),
            "players": {str(k): v for k, v in (ms.player_stats(state) or {}).items()} or None}})
    json.dump(matches, open(out, "w"))
    print(f"{count} matches, {sum(len(m['events']) for m in matches)} events -> {out}")


main()
