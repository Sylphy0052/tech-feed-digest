"""PreToolUse hook inside the per-invocation Claude sandbox."""
import json
import os
import sys


def matches_query(data, term, domains=None):
    # Claude Code can add its own search mode to the confirmed query.
    return (isinstance(data, dict) and data.get("query") == term
            and data.keys() <= {"query", "mode", "allowed_domains"}
            and data.get("mode", "standard") == "standard"
            and data.get("allowed_domains") == domains)


def permit(event):
    # Claim the only attempt atomically, including when calls arrive in parallel.
    try:
        with open("/work/.search-used", "x"):
            pass
    except FileExistsError:
        return False
    expected = os.environ.get("DIGEST_SEARCH_TERM")
    domains = json.loads(os.environ.get("DIGEST_SEARCH_DOMAINS", "null"))
    return bool(expected and isinstance(event, dict)
                and event.get("tool_name") == "WebSearch"
                and matches_query(event.get("tool_input"), expected, domains))


if __name__ == "__main__":
    try:
        allowed = permit(json.load(sys.stdin))
    except (OSError, ValueError):
        allowed = False
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow" if allowed else "deny",
        "permissionDecisionReason": "Only one search with the exact confirmed query and site is permitted.",
    }}))
