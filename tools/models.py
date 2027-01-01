#!/usr/bin/env python3
"""Platform model presets: map seat tier aliases to concrete host model ids.

  python tools/models.py list
  python tools/models.py list --platform kilo
  python tools/models.py detect
  python tools/models.py resolve haiku --platform claude --preset tiered
  python tools/models.py choose --platform muse --preset spark
  python tools/models.py apply <run> [--platform P] [--preset PRESET] [--model CIO] [--write]
  python tools/models.py log <run> [--write]      # <run>/models.json: model per agent, hierarchical

Persona frontmatter keeps abstract tiers (haiku|sonnet|opus). config/models.json maps them per
platform+preset. roster.models stays the abstract tiers (effective_n / family counts); spawn and
apply write roster.runtime_models with the concrete ids the host should use. inherit presets put
the CIO model on every seat.
"""
import argparse
import functools
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import jprint, main_guard  # noqa: E402
import run_trace  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "models.json")
TIERS = ("haiku", "sonnet", "opus")


@functools.lru_cache(maxsize=None)
def config(path=None):
    with open(path or CONFIG, encoding="utf-8") as fh:
        return json.load(fh)


def platforms():
    return config()["platforms"]


def platform_ids():
    return sorted(platforms())


def env_names():
    return config().get("env") or {"platform": "COMMITTEE_PLATFORM",
                                   "preset": "COMMITTEE_PRESET",
                                   "cio_model": "COMMITTEE_MODEL"}


def get_platform(name=None):
    """Platform dict, or ValueError. Default: env COMMITTEE_PLATFORM, else config default."""
    cfg = config()
    env = env_names()
    name = (name or os.environ.get(env["platform"]) or "").strip() or cfg["default_platform"]
    plats = platforms()
    if name not in plats:
        raise ValueError(f"unknown platform {name!r}; one of {', '.join(sorted(plats))}")
    return name, plats[name]


def get_preset(platform_name=None, preset_name=None):
    """(platform_id, preset_id, preset_dict)."""
    env = env_names()
    pid, plat = get_platform(platform_name)
    presets = plat["presets"]
    name = (preset_name or os.environ.get(env["preset"]) or "").strip() or plat["default_preset"]
    if name not in presets:
        raise ValueError(f"platform {pid}: unknown preset {name!r}; one of {', '.join(sorted(presets))}")
    return pid, name, presets[name]


def resolve_tier(tier, platform_name=None, preset_name=None, cio_model=None):
    """Concrete model id for an abstract tier under the chosen platform+preset."""
    tier = (tier or "").strip().lower()
    if tier == "inherit":
        pid, preset, spec = get_preset(platform_name, preset_name)
        return cio_model or _cio(spec, cio_model)
    if tier == "fable":
        # Claude-only alias; map via sonnet unless the host is Claude and the map has no fable.
        tier = "sonnet"
    if tier not in TIERS and tier not in config().get("tiers", TIERS):
        raise ValueError(f"tier {tier!r} is not one of {list(TIERS)}")
    pid, preset, spec = get_preset(platform_name, preset_name)
    if spec.get("inherit"):
        return _cio(spec, cio_model)
    m = (spec.get("map") or {}).get(tier)
    if not m:
        raise ValueError(f"platform {pid} preset {preset}: no map entry for tier {tier!r}")
    return m


def _cio(spec, cio_model=None):
    env = env_names()
    return (cio_model
            or (os.environ.get(env["cio_model"]) or "").strip()
            or spec.get("cio")
            or None)


def check_model(platform, model):
    """ValueError when `model` cannot belong to `platform` (config model_match), e.g. a DeepSeek id
    recorded as a Claude Code run because nobody passed --platform."""
    match = platforms()[platform].get("model_match")
    m = str(model or "").lower()
    if m and match and (m.startswith("openrouter/") or not any(x in m for x in match)):
        raise ValueError(f"model {model!r} is not a {platforms()[platform].get('label') or platform} model: "
                         f"pass --platform ({' | '.join(platform_ids())}), e.g. --platform kilo "
                         f"--preset session-model --model {model}")


def choose(platform_name=None, preset_name=None, cio_model=None):
    """Resolved choice block for a run: platform, preset, cio, inherit, tier map, launcher."""
    pid, preset, spec = get_preset(platform_name, preset_name)
    cio = _cio(spec, cio_model)
    check_model(pid, cio)
    tier_map = {}
    for t in TIERS:
        tier_map[t] = resolve_tier(t, pid, preset, cio)
    return {
        "platform": pid,
        "preset": preset,
        "label": platforms()[pid].get("label") or pid,
        "mode_default": platforms()[pid].get("mode_default") or "committee",
        "launcher": platforms()[pid].get("launcher"),
        "description": spec.get("description"),
        "inherit": bool(spec.get("inherit")),
        "requires_model": bool(spec.get("requires_model")),
        "cio": cio,
        "map": tier_map,
    }


def resolve_platform(name=None):
    """(platform id, how it was found): flag | env | detected | default. `default` means nothing
    identified the host, so the caller should say so rather than record a guess silently."""
    env = env_names()["platform"]
    if (name or "").strip():
        return name.strip(), "flag"
    if (os.environ.get(env) or "").strip():
        return os.environ[env].strip(), "env"
    for pid, plat in platforms().items():
        if any(os.environ.get(h) for h in plat.get("detect_hints") or []):
            return pid, "detected"
    return config()["default_platform"], "default"


def detect():
    """Best-effort host guess from env hints in config/models.json (never fails)."""
    hits = []
    for pid, plat in platforms().items():
        for hint in plat.get("detect_hints") or []:
            if os.environ.get(hint):
                hits.append({"platform": pid, "hint": hint, "via": "env"})
    env = env_names()
    if os.environ.get(env["platform"]):
        hits.insert(0, {"platform": os.environ[env["platform"]], "hint": env["platform"], "via": "env"})
    # Prefer an explicit COMMITTEE_PLATFORM; else first hit; else default.
    explicit = (os.environ.get(env["platform"]) or "").strip()
    guessed = explicit or (hits[0]["platform"] if hits else config()["default_platform"])
    try:
        choice = choose(guessed)
    except ValueError as e:
        choice = {"error": str(e), "platform": guessed}
    return {"guess": guessed, "hits": hits, "choice": choice,
            "note": "Detection is advisory. Confirm platform+preset with the user at intake."}


def resolve_seat_models(tier_by_seat, platform_name=None, preset_name=None, cio_model=None):
    """seat -> concrete model, from abstract tier map (roster.models)."""
    pid, preset, spec = get_preset(platform_name, preset_name)
    cio = _cio(spec, cio_model)
    out = {}
    for seat, tier in (tier_by_seat or {}).items():
        if spec.get("inherit"):
            out[seat] = cio
        else:
            out[seat] = resolve_tier(tier or "sonnet", pid, preset, cio)
    return out


def _manifest(run_dir):
    p = os.path.join(run_dir, "run_manifest.json")
    if not os.path.isfile(p):
        raise FileNotFoundError(f"no run_manifest.json under {run_dir}")
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def apply_run(run_dir, platform_name=None, preset_name=None, cio_model=None, write=False):
    """Attach platform/preset/runtime_models to a run. Optionally write the manifest."""
    man = _manifest(run_dir)
    pid = platform_name or man.get("platform")
    # a preset belongs to its platform: switching host drops the old one
    preset = preset_name or (man.get("preset") if pid == man.get("platform") else None)
    choice = choose(pid, preset, cio_model or man.get("model"))
    roster = man.get("roster") or {}
    tiers = roster.get("models") or {}
    runtime = resolve_seat_models(tiers, choice["platform"], choice["preset"], choice["cio"])
    # Baseline is not a roster seat; still record the cheap tier's concrete id.
    runtime_baseline = resolve_tier("haiku", choice["platform"], choice["preset"], choice["cio"])
    block = {
        "platform": choice["platform"],
        "preset": choice["preset"],
        "model": choice["cio"],
        "models_choice": {
            "label": choice["label"],
            "description": choice["description"],
            "inherit": choice["inherit"],
            "launcher": choice["launcher"],
            "map": choice["map"],
            "baseline": runtime_baseline,
        },
        "roster": {**roster, "runtime_models": runtime},
    }
    if write:
        man.update({k: block[k] for k in ("platform", "preset", "model", "models_choice")})
        man["roster"] = block["roster"]
        man["platform_source"] = "flag" if platform_name else man.get("platform_source")
        path = os.path.join(run_dir, "run_manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(man, fh, indent=2)
            fh.write("\n")
        block["written"] = path
        refresh(run_dir)
    return block


def _same_model(planned, used):
    """A tier alias ('opus') or an id with a provider prefix still names the model that ran."""
    a, b = (str(x).lower().split("openrouter/")[-1] for x in (planned, used))
    return a in b or b in a


def run_models(run_dir):
    """Hierarchy of which model each agent got: host > round > group > seat.

    `planned` is the concrete id from roster.runtime_models (else resolved from the seat's tier);
    `used` is the model the subagent actually ran on, read from trace.jsonl, with `used_source`
    naming the record: claude-trace | kilo-db | not-observed (the host keeps none we can read)."""
    man = _manifest(run_dir)
    roster = man.get("roster") or {}
    tiers, runtime = roster.get("models") or {}, dict(roster.get("runtime_models") or {})
    if man.get("platform"):
        missing = {s: t for s, t in tiers.items() if not runtime.get(s)}
        runtime.update(resolve_seat_models(missing, man["platform"], man.get("preset"), man.get("model")))
    used = run_trace.seat_models(run_dir)

    def entry(seat, tier=None, planned=None):
        model, source = used.get(seat, (None, "not-observed"))
        return {"tier": tier or tiers.get(seat), "planned": planned or runtime.get(seat),
                "used": model, "used_source": source}

    out = {"run": os.path.basename(os.path.normpath(run_dir)),
           "written_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "platform": man.get("platform"), "preset": man.get("preset"), "cio": man.get("model")}
    out["baseline"] = entry("baseline", "haiku", (man.get("models_choice") or {}).get("baseline"))
    # a seat listed under both voting and core is shown once, under its first group
    seen = set()

    def group(names):
        g = {}
        for s in names or []:
            if s not in seen:
                seen.add(s)
                g[s] = entry(s)
        return g

    out["round1"] = {"voting": group(roster.get("voting")), "overlays": group(roster.get("overlays"))}
    out["round2"] = {"redteam": group(roster.get("redteam"))}
    return out


def log_run(run_dir, write=False):
    """Model log for a run. On Kilo the subagent records are read from Kilo's own database first."""
    man = _manifest(run_dir)
    if write and not man.get("platform"):
        raise ValueError(f"{run_dir}: run_manifest.json has no platform, so planned models are unknown; "
                         "run `models.py apply <run> --platform P --preset PRESET --model ID --write` first")
    if write and man["platform"] == "kilo":
        run_trace.harvest_kilo(run_dir)
    block = run_models(run_dir)
    if write:
        path = os.path.join(run_dir, "models.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(block, fh, indent=2)
            fh.write("\n")
        block["written"] = path
    return block


def refresh(run_dir):
    """Rewrite <run>/models.json after a tool changed the run. Called by run_scaffold, roster,
    run_cost and decision_log, so the file never depends on someone remembering a last step.
    Skips a run that records no platform (before this log existed); a failure is printed, not
    raised: the caller's own job is done and verdicts.py lint blocks a missing or stale file."""
    try:
        if not _manifest(run_dir).get("platform"):
            return None
        return log_run(run_dir, write=True)["written"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"models.json not refreshed for {run_dir}: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def check_log(run_dir):
    """(errors, warnings) on <run>/models.json against the manifest; used by verdicts.py lint."""
    fix = f"run `tools/py tools/models.py log {run_dir} --write`"
    try:
        with open(os.path.join(run_dir, "models.json"), encoding="utf-8") as fh:
            log = json.load(fh)
    except FileNotFoundError:
        return [f"no models.json: {fix}"], []
    except (OSError, ValueError) as e:
        return [f"models.json unreadable ({e}): {fix}"], []
    try:
        seats = {"voting": log["round1"]["voting"], "overlays": log["round1"]["overlays"],
                 "redteam": log["round2"]["redteam"]}
        entries = {"baseline": log["baseline"], **{s: e for g in seats.values() for s, e in g.items()}}
        planned = {s: e["planned"] for s, e in entries.items()}
        used = {s: e["used"] for s, e in entries.items()}
    except (KeyError, TypeError, AttributeError):
        return [f"models.json is not in the tool's format (written by hand?): {fix}"], []
    man = _manifest(run_dir)
    roster = man.get("roster") or {}
    errs = [f"models.json {k} is null" for k in ("platform", "cio") if not log.get(k)]
    errs += [f"models.json {k} {log.get(k)!r} differs from run_manifest.json {man.get(m)!r}: {fix}"
             for k, m in (("platform", "platform"), ("cio", "model")) if log.get(k) and log[k] != man.get(m)]
    want = {s for g in ("voting", "overlays", "redteam") for s in roster.get(g) or []}
    diff = sorted(want ^ (set(entries) - {"baseline"}))
    if diff:
        errs.append(f"models.json seats differ from the roster ({', '.join(diff)}): {fix}")
    nulls = sorted(s for s, v in planned.items() if not v)
    if nulls:
        errs.append(f"models.json has no planned model for: {', '.join(nulls)}")
    warns = []
    unseen = sorted(s for s, v in used.items() if not v)
    if unseen:
        warns.append(f"models.json: model actually used not observed for: {', '.join(unseen)}")
    off = sorted(f"{s} (planned {planned[s]}, used {used[s]})" for s in entries
                 if planned[s] and used[s] and not _same_model(planned[s], used[s]))
    if off:
        warns.append("models.json: seats ran on another model than planned: " + "; ".join(off))
    if man.get("platform_source") == "default":
        warns.append("platform was assumed, not stated: pass --platform to run_scaffold.py")
    return errs, warns


def list_platforms(platform_name=None):
    """Human/machine listing of platforms and presets."""
    cfg = config()
    if platform_name:
        pid, plat = get_platform(platform_name)
        return {
            "default_platform": cfg["default_platform"],
            "platform": pid,
            "label": plat.get("label"),
            "default_preset": plat.get("default_preset"),
            "launcher": plat.get("launcher"),
            "mode_default": plat.get("mode_default"),
            "presets": {
                k: {"description": v.get("description"), "cio": v.get("cio"),
                    "inherit": bool(v.get("inherit")), "map": v.get("map")}
                for k, v in plat["presets"].items()
            },
        }
    rows = []
    for pid in sorted(platforms()):
        plat = platforms()[pid]
        rows.append({
            "platform": pid,
            "label": plat.get("label"),
            "default_preset": plat.get("default_preset"),
            "launcher": plat.get("launcher"),
            "presets": sorted(plat["presets"]),
        })
    return {"default_platform": cfg["default_platform"], "platforms": rows}


def main():
    ap = argparse.ArgumentParser(description="Committee platform / model presets (config/models.json).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="list platforms and presets")
    p_list.add_argument("--platform", default=None)

    sub.add_parser("detect", help="guess host from env hints")

    p_res = sub.add_parser("resolve", help="resolve one abstract tier to a concrete model id")
    p_res.add_argument("tier", help="haiku | sonnet | opus")
    p_res.add_argument("--platform", default=None)
    p_res.add_argument("--preset", default=None)
    p_res.add_argument("--model", default=None, help="CIO model override")

    p_ch = sub.add_parser("choose", help="full resolved choice for intake / scaffold")
    p_ch.add_argument("--platform", default=None)
    p_ch.add_argument("--preset", default=None)
    p_ch.add_argument("--model", default=None)

    p_ap = sub.add_parser("apply", help="attach platform+runtime_models to a run manifest")
    p_ap.add_argument("run_dir")
    p_ap.add_argument("--platform", default=None)
    p_ap.add_argument("--preset", default=None)
    p_ap.add_argument("--model", default=None)
    p_ap.add_argument("--write", action="store_true")

    p_lg = sub.add_parser("log", help="model per agent for a run (writes <run>/models.json)")
    p_lg.add_argument("run_dir")
    p_lg.add_argument("--write", action="store_true")

    a = ap.parse_args()
    if a.cmd == "list":
        jprint(list_platforms(a.platform))
    elif a.cmd == "detect":
        jprint(detect())
    elif a.cmd == "resolve":
        pid, preset, _ = get_preset(a.platform, a.preset)
        jprint({"platform": pid, "preset": preset, "tier": a.tier,
                "model": resolve_tier(a.tier, pid, preset, a.model)})
    elif a.cmd == "choose":
        jprint(choose(a.platform, a.preset, a.model))
    elif a.cmd == "log":
        jprint(log_run(a.run_dir, write=a.write))
    elif a.cmd == "apply":
        jprint(apply_run(a.run_dir, a.platform, a.preset, a.model, write=a.write))


if __name__ == "__main__":
    main_guard(main)
