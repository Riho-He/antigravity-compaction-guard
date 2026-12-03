#!/usr/bin/env python3
"""JSON lifecycle entry point. Import the full handler only for an actionable call."""

import json
import os
import sys


def _configure_windows_stdio():
    if os.name == "nt":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8")
                except Exception:
                    pass


def main():
    _configure_windows_stdio()
    if "--self-check" in sys.argv[1:]:
        try:
            import guard

            return guard.run_self_check()
        except Exception:
            # Host hooks fail open. An explicit verification command must report failure.
            print(json.dumps({"ok": False, "checks": {"self_check_completed": False}}))
            return 1
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            print("{}")
            return 0
        args = sys.argv[1:]
        event = payload.get("hookEventName") or payload.get("hook_event_name") or ""
        if "--event" in args and args.index("--event") + 1 < len(args):
            event = args[args.index("--event") + 1]
        event = str(event).strip().lower().replace("_", "")
        if event == "preinvocation":
            import hook_cache

            if hook_cache.can_skip(payload):
                print("{}")
                return 0
        import guard

        print(json.dumps(guard.process_event(payload, event), ensure_ascii=False))
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
