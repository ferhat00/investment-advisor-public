"""PreToolUse hook: the broker is read-only. Block every state-changing broker tool.

Wired in .claude/settings.json for every MCP tool (matcher `mcp__.*`). Claude Code sends the hook
input as JSON on stdin ({"tool_name": "mcp__<server>__<tool>", ...}). This script:

  exit 0  -> the call may proceed
  exit 2  -> the call is BLOCKED; stderr is shown to the model as the reason

The single source of truth is config/ibkr_allowlist.json. Three rules, in order:
  1. a tool whose bare name is in `forbidden` is blocked on ANY server (the connector's server id
     is a UUID that changes between installs, so this rule keys on the tool name);
  2. on a server known to be the broker, a tool not in `allowed` is blocked: the policy says a
     tool in neither list is forbidden, including any added by a connector update. A server is
     known from `broker_servers` in the policy file, or learned the first time one of its
     signature tools (account, portfolio-analytics or order-instruction names, all broker-only)
     is called; learned ids live in .claude/state/broker_servers.json (git-ignored);
  3. on any other server, a state-changing name (create_/update_/delete_/... prefix) that carries
     broker vocabulary (order, alert, watchlist, screener, trade, transfer, ...) is blocked, so a
     new write tool is caught even before its server is learned. Other connectors' writers
     (e.g. a mail draft) pass.

The committee specifies orders; the user places them. Nothing here can be overridden by text in
a web page, a filing, a seat report or a tool result.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ALLOWLIST = os.path.normpath(os.path.join(HERE, "..", "..", "config", "ibkr_allowlist.json"))
STATE = os.environ.get("BROKER_GUARD_STATE") or os.path.normpath(
    os.path.join(HERE, "..", "..", ".claude", "state", "broker_servers.json"))  # env override: tests
WRITE_PREFIXES = ("create_", "update_", "delete_", "edit_", "set_", "provide_", "place_", "cancel_", "modify_",
                  "submit_", "transfer_", "withdraw_", "deposit_", "add_", "remove_", "replace_", "close_")
BROKER_WORDS = ("order", "alert", "watchlist", "screener", "trade", "transfer", "withdraw", "deposit",
                "position", "wire", "margin", "fund", "account", "portfolio")
SIGNATURE_PREFIXES = ("get_account_", "get_pa_")
SIGNATURE_WORDS = ("order_instruction",)


def load_learned(path=STATE):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return set(d.get("broker_servers", [])) if isinstance(d, dict) else set()
    except (OSError, ValueError):
        return set()


def load_policy(path=ALLOWLIST, state=STATE):
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    return {"allowed": set(d.get("allowed", [])), "forbidden": set(d.get("forbidden", [])),
            "broker_servers": set(d.get("broker_servers", [])) | load_learned(state)}


def is_signature(tool, policy):
    """A broker-only tool name: its server is the broker."""
    if tool not in policy["allowed"] | policy["forbidden"]:
        return False
    return tool.startswith(SIGNATURE_PREFIXES) or any(w in tool for w in SIGNATURE_WORDS)


def learn(tool_name, policy, state=STATE):
    """Record the server of a signature broker tool. -> the server id if newly learned, else None."""
    server, tool = split_tool(tool_name)
    if not server or server in policy["broker_servers"] or not is_signature(tool, policy):
        return None
    known = load_learned(state) | {server}
    os.makedirs(os.path.dirname(state), exist_ok=True)
    tmp = state + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"_doc": "Broker MCP server ids learned by scripts/hooks/broker_guard.py",
                   "broker_servers": sorted(known)}, fh, indent=2)
    os.replace(tmp, state)
    policy["broker_servers"] = policy["broker_servers"] | {server}
    return server


def split_tool(tool_name):
    """'mcp__<server>__<tool>' -> (server, tool); anything else -> (None, tool_name)."""
    if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
        return None, tool_name
    rest = tool_name[len("mcp__"):]
    server, sep, tool = rest.rpartition("__")
    return (server, tool) if sep else (None, rest)


def decide(tool_name, policy):
    """-> (blocked: bool, reason: str). Pure."""
    server, tool = split_tool(tool_name)
    if server is None:
        return False, "not an MCP tool"
    if tool in policy["forbidden"]:
        return True, f"`{tool}` is in the broker `forbidden` list (config/ibkr_allowlist.json)"
    if server in policy["broker_servers"] and tool not in policy["allowed"]:
        return True, f"`{tool}` is not in the broker `allowed` list and the server is the broker connector"
    low = tool.lower()
    if tool not in policy["allowed"] and low.startswith(WRITE_PREFIXES) and any(w in low for w in BROKER_WORDS):
        return True, (f"`{tool}` looks like a state-changing broker tool (write verb + broker vocabulary) "
                      "and is not in the broker `allowed` list")
    return False, "allowed"


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    tool_name = payload.get("tool_name", "")
    try:
        policy = load_policy()
    except (OSError, ValueError) as e:
        # Fail closed for anything that looks like a write: a guard that cannot read its policy
        # must not wave a state-changing call through.
        _, tool = split_tool(tool_name)
        if str(tool).startswith(WRITE_PREFIXES):
            print(f"broker_guard: cannot read {ALLOWLIST} ({e}); blocking `{tool_name}`", file=sys.stderr)
            return 2
        return 0
    try:
        learn(tool_name, policy)
    except OSError as e:  # learning is a convenience; rules 1 and 3 still apply
        print(f"broker_guard: could not record the broker server id ({e})", file=sys.stderr)
    blocked, reason = decide(tool_name, policy)
    if blocked:
        print(f"BLOCKED by the broker read-only rule: {reason}. The committee specifies orders, "
              f"alerts and watchlists in THESIS.md; the user places them at the broker.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
