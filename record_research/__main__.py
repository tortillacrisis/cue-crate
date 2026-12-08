"""Run independently of the web server: python -m record_research --help."""

import argparse
from pathlib import Path
import sys

from .core import DECISIONS, validate_collection
from .discogs import DiscogsClient, read_token
from .engine import new_state, render_report, search
from .workspace import (add_feedback, cue_crate_snapshot, export_handoff, init_workspace,
                        load_workspace, read_json, workspace_lock, write_json)


def parser():
    root = argparse.ArgumentParser(description="Portable, read-only record research. No web server required.")
    commands = root.add_subparsers(dest="command", required=True)
    for name in ("init", "validate", "snapshot", "search", "feedback", "report", "handoff"):
        command = commands.add_parser(name)
        command.add_argument("--workspace", type=Path, required=True)
        if name == "init":
            command.add_argument("--brief", type=Path)
        elif name == "snapshot":
            source = command.add_mutually_exclusive_group(required=True)
            source.add_argument("--collection-file", type=Path)
            source.add_argument("--cue-crate-root", type=Path)
            command.add_argument("--owner", help="Cue Crate profile ID or display name; required for its adapter")
        elif name == "search":
            command.add_argument("--seller", action="append", help="Repeat for multiple sellers; otherwise use the brief")
            command.add_argument("--resume", metavar="SESSION_ID")
            command.add_argument("--plan", action="store_true", help="Show query/call limits offline without reading a token")
            command.add_argument("--token-file", type=Path)
            command.add_argument("--cue-crate-owner", help="Optional credential-store profile ID; not a collection import")
        elif name == "feedback":
            command.add_argument("--target", required=True)
            command.add_argument("--decision", choices=sorted(DECISIONS), required=True)
            command.add_argument("--note", default="")
            command.add_argument("--release-id", type=int)
            command.add_argument("--listing-id", type=int)
        elif name == "report":
            command.add_argument("--session")
        elif name == "handoff":
            command.add_argument("--output", type=Path, required=True)
            command.add_argument("--context", type=Path, action="append", default=[],
                                 help="Explicitly include a private Markdown research note; repeat as needed")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        with workspace_lock(args.workspace):
            if args.command == "init":
                init_workspace(args.workspace, read_json(args.brief) if args.brief else None)
                print("Workspace created. Edit the fictional example before starting a live search.")
            elif args.command == "validate":
                brief, collection, feedback = load_workspace(args.workspace)
                print(f"Valid workspace: {len(brief['targets'])} targets, {len(collection['items'])} collection entries, {len(feedback)} feedback events.")
            elif args.command == "snapshot":
                load_workspace(args.workspace)
                if args.cue_crate_root and not args.owner:
                    raise ValueError("The Cue Crate adapter requires --owner")
                collection = cue_crate_snapshot(args.cue_crate_root, args.owner) if args.cue_crate_root else validate_collection(read_json(args.collection_file))
                write_json(args.workspace / "collection.json", collection)
                print(f"Saved {len(collection['items'])} local collection entries. Existing sessions remain historical; start a fresh hunt after a snapshot change.")
            elif args.command == "search":
                brief, collection, _ = load_workspace(args.workspace)
                if args.plan:
                    state = new_state(brief, collection, args.seller or brief["shopping"]["sellers"])
                    for job in state["jobs"]:
                        print(f"{job['seller']} / {job['target_id']}: {job['query']}")
                    print(f"At most {brief['limits']['pages_per_query']} pages/query; {brief['limits']['requests_per_run']} GETs/run; {brief['limits']['release_requests_per_run']} release GETs/run. Listing checks also consume the request budget.")
                    return 0
                # Validate targets/sellers before touching the credential store.
                if not args.resume:
                    new_state(brief, collection, args.seller or brief["shopping"]["sellers"])
                token = read_token(args.token_file, args.cue_crate_owner)
                client = DiscogsClient(token, brief["limits"]["requests_per_run"])
                state = search(args.workspace, client, args.seller, args.resume)
                print(f"{state['status']}: {state['session_id']}; {client.calls} GET requests this run.")
                print(args.workspace / "sessions" / state["session_id"] / "report.md")
                if state["status"] in {"paused", "partial"}:
                    print("Resume deliberately with --resume " + state["session_id"] + "; this permits another bounded run.")
                    return 2
            elif args.command == "feedback":
                add_feedback(args.workspace, args.target, args.decision, args.note, args.release_id, args.listing_id)
                print("Feedback saved locally. Run report to refresh classifications offline.")
            elif args.command == "report":
                print(render_report(args.workspace, args.session))
            elif args.command == "handoff":
                export_handoff(args.workspace, args.output, args.context)
                print("Private handoff created: " + str(args.output))
        return 0
    except (ValueError, OSError) as exc:
        print("Research error: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
