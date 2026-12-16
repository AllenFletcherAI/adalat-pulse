"""Create, list, and revoke Adalat-Pulse operator tokens.

Usage (from the project root):
    .\\.venv\\Scripts\\python.exe -m scripts.manage_operators create --name "Delhi Tech 1" --states DL
    .\\.venv\\Scripts\\python.exe -m scripts.manage_operators create --name "Ops Lead" --admin
    .\\.venv\\Scripts\\python.exe -m scripts.manage_operators list
    .\\.venv\\Scripts\\python.exe -m scripts.manage_operators revoke --id 3

The plain token is printed once at creation. Only its SHA-256 hash is stored.
"""

import argparse
import sys

from src.auth import ALL_STATES, generate_token, hash_token
from src.database import init_db, insert_operator, list_operators, revoke_operator
from src.models import StateCode

VALID_STATES = {s.value for s in StateCode}


def parse_states(raw: str) -> str:
    states = sorted({s.strip().upper() for s in raw.split(",") if s.strip()})
    unknown = [s for s in states if s not in VALID_STATES]
    if not states or unknown:
        raise SystemExit(f"Invalid states {unknown or raw!r}. Use codes from: {', '.join(sorted(VALID_STATES))}")
    return ",".join(states)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Manage Adalat-Pulse operator tokens.")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="Create an operator and print its token once.")
    create.add_argument("--name", required=True)
    group = create.add_mutually_exclusive_group(required=True)
    group.add_argument("--states", help="Comma-separated state codes, e.g. DL,RJ")
    group.add_argument("--admin", action="store_true", help="Admin: all states plus Airtable bulk sync.")

    sub.add_parser("list", help="List operators (no tokens).")

    revoke = sub.add_parser("revoke", help="Revoke an operator token.")
    revoke.add_argument("--id", type=int, required=True)

    args = parser.parse_args(argv)
    init_db()

    if args.command == "create":
        role = "admin" if args.admin else "operator"
        states = ALL_STATES if args.admin else parse_states(args.states)
        token = generate_token()
        operator_id = insert_operator(args.name.strip(), role, states, hash_token(token))
        print(f"Created operator #{operator_id} ({role}, states={states}).")
        print("Token (shown once, store it safely):")
        print(token)
    elif args.command == "list":
        for op in list_operators():
            status = "revoked" if op["revoked"] else "active"
            print(f"#{op['id']:<4} {op['role']:<9} {status:<8} states={op['states']:<20} {op['name']}")
    elif args.command == "revoke":
        if not revoke_operator(args.id):
            print(f"No active operator #{args.id}.")
            return 1
        print(f"Revoked operator #{args.id}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
