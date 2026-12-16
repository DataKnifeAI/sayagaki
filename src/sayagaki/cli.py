"""Command line for Sayagaki."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sayagaki", description="The written appraisal.")
    sub = parser.add_subparsers(dest="command", required=True)

    review = sub.add_parser("review", help="Review the current diff")
    review.add_argument("--base", help="Base branch or ref")
    review.add_argument("--json", action="store_true", help="Print JSON")
    review.add_argument("--verify", action="store_true", help="Run make verify first")
    review.add_argument("--gates-only", action="store_true", help="Skip model calls")
    review.add_argument("--again", action="store_true", help="Allow a round past the limit")
    review.add_argument("--full", action="store_true", help="Ignore the incremental checkpoint")
    review.add_argument("--repo", default=".", help="Repository path")

    status = sub.add_parser("status", help="Show stored review rounds")
    status.add_argument("--repo", default=".", help="Repository path")

    serve = sub.add_parser("serve", help="Host the review API for cluster runners")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)

    sub.add_parser(
        "github-install",
        help="Install the trusted publisher checkout and verify GitHub review helpers",
    )
    sub.add_parser(
        "github-check-config",
        help="Require SAYAGAKI_URL and SAYAGAKI_API_TOKEN for review jobs",
    )
    github_review_cmd = sub.add_parser(
        "github-review", help="Send the checked-out diff to the hosted reviewer"
    )
    github_review_cmd.add_argument(
        "--replay",
        action="store_true",
        help="Return the stored appraisal for this head without a new model round",
    )
    sub.add_parser("github-publish", help="Submit the hosted appraisal as a GitHub review")
    sub.add_parser(
        "github-command",
        help="Handle @sayagaki resolve/approve comments on a pull request",
    )
    sub.add_parser("mcp", help="Serve pre-GitHub review tools over MCP stdio")

    token_cmd = sub.add_parser("token", help="Mint, list, or revoke hashed caller tokens")
    token_sub = token_cmd.add_subparsers(dest="token_command", required=True)
    create_token = token_sub.add_parser("create", help="Mint a caller token (plaintext once)")
    create_token.add_argument("--name", required=True)
    create_token.add_argument("--role", choices=["review", "admin"], default="review")
    create_token.add_argument("--channel", default="mcp")
    create_token.add_argument("--ttl-days", type=int, default=90)
    token_sub.add_parser("list", help="List token metadata (no secrets)")
    revoke_token = token_sub.add_parser("revoke", help="Revoke a caller token")
    revoke_token.add_argument("id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "serve":
        from sayagaki.server import serve

        return serve(args.host, args.port)
    if args.command == "github-install":
        from sayagaki.github_ci import github_install

        return github_install()
    if args.command == "github-check-config":
        from sayagaki.github_ci import github_check_config

        return github_check_config()
    if args.command == "github-review":
        from sayagaki.github_ci import github_review

        return github_review(replay=bool(args.replay))
    if args.command == "github-publish":
        from sayagaki.github_ci import github_publish

        return github_publish()
    if args.command == "github-command":
        from sayagaki.github_ci import github_command

        return github_command()
    if args.command == "mcp":
        from sayagaki.mcp import serve_mcp

        return serve_mcp()
    if args.command == "token":
        return _token_command(args)
    from sayagaki.config import load_settings
    from sayagaki.diff import GitError, collect_diff, find_repo
    from sayagaki.gates import has_verify_target
    from sayagaki.llm import HttpChatClient
    from sayagaki.report import render_json, render_markdown
    from sayagaki.review import RoundLimit, run_review
    from sayagaki.spend import SpendLimit
    from sayagaki.store import coverage_checkpoint, load_state

    try:
        repo = find_repo(Path(args.repo).resolve())
    except GitError as exc:
        print(f"sayagaki: {exc}", file=sys.stderr)
        return 3

    settings = load_settings(repo)
    if args.command == "status":
        state = load_state(settings.state_path)
        reviews = state.get("reviews") or {}
        if not reviews:
            print("No appraisals stored yet.")
            return 0
        for key, item in reviews.items():
            findings = item.get("findings") or []
            head = str(item.get("last_head") or "")[:12]
            print(f"{key}: rounds={item.get('rounds', 0)} open={len(findings)} head={head}")
        return 0

    # A normal review uses the repo verify gate when one exists.
    # --gates-only runs that gate only when --verify is also passed.
    verify = bool(args.verify or (has_verify_target(repo) and not args.gates_only))
    previous_head = None
    if not args.full:
        state = load_state(settings.state_path)
        # The key needs the branch and base, which collect_diff also resolves.
        # A first pass without since still gives those values.
        preview = collect_diff(repo, base=args.base, max_chars=settings.max_diff_chars)
        key = f"{preview.branch}|{preview.base_ref}"
        previous = (state.get("reviews") or {}).get(key) or {}
        previous_head = coverage_checkpoint(previous if isinstance(previous, dict) else {})
    try:
        diff = collect_diff(
            repo,
            base=args.base,
            since=None if args.full else previous_head,
            max_chars=settings.max_diff_chars,
        )
    except GitError as exc:
        print(f"sayagaki: {exc}", file=sys.stderr)
        return 3

    client = None
    if not args.gates_only:
        if not settings.api_key:
            print(
                "sayagaki: no OPENROUTER_API_KEY or OPENAI_API_KEY. Use --gates-only or set a key.",
                file=sys.stderr,
            )
            return 3
        client = HttpChatClient(settings)

    try:
        appraisal = run_review(
            settings,
            diff,
            client,
            verify=verify,
            gates_only=args.gates_only,
            again=args.again,
        )
    except (RoundLimit, SpendLimit) as exc:
        print(f"sayagaki: {exc}", file=sys.stderr)
        return 3
    except RuntimeError as exc:
        print(f"sayagaki: {exc}", file=sys.stderr)
        return 4

    text = render_json(appraisal) if args.json else render_markdown(appraisal)
    sys.stdout.write(text)
    if appraisal.verdict == "request_changes":
        return 2
    if appraisal.verdict == "error":
        return 4
    return 0


def _token_command(args: argparse.Namespace) -> int:
    from sayagaki.tokens import create_token, list_tokens, revoke_token

    raw = os.environ.get("SAYAGAKI_STATE_DIR", "").strip()
    if not raw:
        print("sayagaki: SAYAGAKI_STATE_DIR is required to manage caller tokens", file=sys.stderr)
        return 3
    root = Path(raw).expanduser()
    if args.token_command == "create":
        try:
            record, plaintext = create_token(
                root,
                name=args.name,
                role=args.role,
                channel=args.channel,
                ttl_days=args.ttl_days,
            )
        except ValueError as exc:
            print(f"sayagaki: {exc}", file=sys.stderr)
            return 3
        body = dict(record)
        body["token"] = plaintext
        sys.stdout.write(json.dumps(body, indent=2) + "\n")
        return 0
    if args.token_command == "list":
        sys.stdout.write(json.dumps(list_tokens(root), indent=2) + "\n")
        return 0
    if not revoke_token(root, args.id):
        print("sayagaki: token not found", file=sys.stderr)
        return 3
    sys.stdout.write(json.dumps({"id": args.id, "revoked": True}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
