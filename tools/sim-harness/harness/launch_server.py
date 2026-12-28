"""Start the sim repo's local server with a key the harness chose.

tools/sim/serve.py configures a production-like local server and takes the
gateway keys and SESSION_KEY from the repo's .env. The harness must not read
.env, and the driver needs the server's key to open the /test door, so this
launcher runs serve.configure() (which does the reading, as it does when you run
it yourself) and then replaces SESSION_KEY with a random one the harness made.

Runs under the REPO's python (it needs uvicorn and the server's dependencies),
never the harness's. The harness key arrives in the environment as
RFH_SESSION_KEY, never on the command line.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# The harness sets RFH_REPO to the sim repo checkout before it starts this script.
REPO = Path(os.environ.get("RFH_REPO", "")).expanduser()


def apply_session_key(llm, environ) -> None:
    """Make the harness's key the one in force, over whatever serve.configure loaded."""
    key = environ.pop("RFH_SESSION_KEY", "")
    if not key:
        raise SystemExit("RFH_SESSION_KEY is not set: refusing to start without a harness key")
    llm._FILE["SESSION_KEY"] = key
    environ["SESSION_KEY"] = key


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--build", default="")
    args = ap.parse_args(argv)

    if not os.environ.get("RFH_REPO"):
        sys.exit("launch_server: RFH_REPO is not set (the harness sets it to the sim repo checkout)")
    sys.path.insert(0, str(REPO))
    from tools.sim import serve

    args.data_dir.mkdir(parents=True, exist_ok=True)
    serve.configure(args.port, args.data_dir.resolve(), args.build)
    from server import llm

    apply_session_key(llm, os.environ)
    os.chdir(serve.REPO_ROOT)
    import uvicorn

    uvicorn.run("server.app:app", host="127.0.0.1", port=args.port,
                log_level="info", access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
