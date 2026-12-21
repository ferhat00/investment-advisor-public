"""Tests for scripts/hooks/broker_guard.py (the PreToolUse hook that keeps the broker read-only)
and for its wiring in .claude/settings.json. Offline, no broker, no network.

  python tests/test_broker_guard.py
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "hooks"))
# the guard learns broker server ids into a state file: keep the tests' learning out of the repo
os.environ["BROKER_GUARD_STATE"] = os.path.join(tempfile.mkdtemp(), "broker_servers.json")
import broker_guard as bg  # noqa: E402

FAILS = 0


def check(name, cond, detail=""):
    global FAILS
    print(("ok    " if cond else "FAIL  ") + name + (f"  {detail}" if detail and not cond else ""))
    FAILS += 0 if cond else 1


def run_hook(tool_name):
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "hooks", "broker_guard.py")],
                       input=json.dumps({"tool_name": tool_name, "tool_input": {}}),
                       capture_output=True, text=True, encoding="utf-8")
    return r.returncode, r.stderr


def test_policy_and_decide():
    pol = bg.load_policy()
    check("policy: both lists non-empty and disjoint", pol["allowed"] and pol["forbidden"]
          and not (pol["allowed"] & pol["forbidden"]))
    for tool in sorted(pol["forbidden"]):
        blocked, why = bg.decide(f"mcp__any-server-id__{tool}", pol)
        check(f"forbidden tool is blocked: {tool}", blocked, why)
    for tool in sorted(pol["allowed"]):
        blocked, why = bg.decide(f"mcp__any-server-id__{tool}", pol)
        check(f"allowed tool passes: {tool}", not blocked, why)
    check("order entry is blocked whatever the server id",
          bg.decide("mcp__c0ffee-0000__create_order_instruction", pol)[0]
          and bg.decide("mcp__other__create_order_instruction", pol)[0])
    check("non-MCP tools are not the guard's business", not bg.decide("Bash", pol)[0] and not bg.decide("Edit", pol)[0])
    check("an unrelated server's writer is not blocked", not bg.decide("mcp__mail__create_draft", pol)[0])
    # a server named as the broker: anything outside `allowed` is blocked (new tools from an update)
    named = dict(pol, broker_servers={"broker-1"})
    check("named broker server: unknown tool blocked", bg.decide("mcp__broker-1__transfer_funds", named)[0])
    check("named broker server: allowed tool passes", not bg.decide("mcp__broker-1__get_account_positions", named)[0])
    check("split_tool keeps server ids that contain underscores",
          bg.split_tool("mcp__a__b__get_price_snapshot") == ("a__b", "get_price_snapshot"))


def test_learned_servers_and_write_vocabulary():
    tmp = tempfile.mkdtemp()
    state = os.path.join(tmp, "state", "broker_servers.json")
    pol = bg.load_policy(state=state)
    check("no learned servers at first", not pol["broker_servers"])
    check("a non-signature tool teaches nothing", bg.learn("mcp__mkt__get_price_history", pol, state) is None)
    check("a signature tool teaches its server", bg.learn("mcp__ibkr-uuid__get_account_positions", pol, state) == "ibkr-uuid")
    pol2 = bg.load_policy(state=state)
    check("the learned server persists", "ibkr-uuid" in pol2["broker_servers"])
    check("learned broker server: a new tool is blocked", bg.decide("mcp__ibkr-uuid__transfer_cash", pol2)[0])
    check("learned broker server: an unlisted read is blocked too (policy: neither list = forbidden)",
          bg.decide("mcp__ibkr-uuid__get_watchlists", pol2)[0])
    check("learned broker server: allowed reads pass",
          not bg.decide("mcp__ibkr-uuid__get_order_instructions", pol2)[0])
    check("another server with a common read name is not learned",
          "mkt" not in pol2["broker_servers"] and not bg.decide("mcp__mkt__get_chart", pol2)[0])
    check("unknown server: write verb + broker word is blocked",
          bg.decide("mcp__new-uuid__submit_order", pol)[0] and bg.decide("mcp__new-uuid__create_price_alert", pol)[0]
          and bg.decide("mcp__x__update_watchlist_items", pol)[0])
    check("unknown server: other writers pass", not bg.decide("mcp__mail__create_draft", pol)[0]
          and not bg.decide("mcp__drive__create_file", pol)[0])
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "hooks", "broker_guard.py")],
                       input=json.dumps({"tool_name": "mcp__zz__place_order", "tool_input": {}}),
                       capture_output=True, text=True, encoding="utf-8")
    check("CLI: a new order tool on an unknown server exits 2", r.returncode == 2, r.stderr)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)


def test_cli_exit_codes():
    rc, err = run_hook("mcp__x__create_order_instruction")
    check("CLI: forbidden -> exit 2 with a reason on stderr", rc == 2 and "read-only" in err, f"rc={rc} err={err!r}")
    rc, err = run_hook("mcp__x__get_account_positions")
    check("CLI: allowed -> exit 0, silent", rc == 0 and not err.strip(), f"rc={rc} err={err!r}")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "hooks", "broker_guard.py")],
                       input="not json", capture_output=True, text=True, encoding="utf-8")
    check("CLI: unreadable hook input does not crash", r.returncode == 0, r.stderr)


def test_settings_wiring():
    path = os.path.join(ROOT, ".claude", "settings.json")
    check(".claude/settings.json exists", os.path.isfile(path))
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    entries = cfg.get("hooks", {}).get("PreToolUse", [])
    mine = [h for e in entries if e.get("matcher", "").startswith("mcp__")
            for h in e.get("hooks", []) if "broker_guard.py" in h.get("command", "")]
    check("PreToolUse hook on MCP tools runs broker_guard.py", len(mine) == 1, str(entries))
    check("the hook fails closed", bool(mine) and mine[0].get("onFailure") == "block")


if __name__ == "__main__":
    test_policy_and_decide()
    test_learned_servers_and_write_vocabulary()
    test_cli_exit_codes()
    test_settings_wiring()
    print(f"{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)
