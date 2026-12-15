#!/usr/bin/env python3
"""Generate a punchcard API token.

Usage:
    scripts/new_token.py <name> [--tokens-dir DIR]

Writes a fresh url-safe token to <tokens-dir>/<name> (filename = name,
content = token string) and prints the token to stdout. Revoke by
deleting the file.

Default tokens dir resolution:
    1. --tokens-dir if given
    2. <repo>/punchcard/data/tokens   (host checkout layout)
    3. /app/data/tokens               (container layout)
"""

import argparse
import secrets
import sys
from pathlib import Path


def default_tokens_dir() -> Path:
    here = Path(__file__).resolve().parent
    candidate = here.parent / 'punchcard' / 'data'
    if candidate.is_dir():
        return candidate / 'tokens'
    candidate = Path('/app/data')
    if candidate.is_dir():
        return candidate / 'tokens'
    sys.exit('error: could not locate data dir; pass --tokens-dir')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name', help='human-readable token name (used as filename)')
    parser.add_argument('--tokens-dir', type=Path, default=None,
                        help='tokens directory (default: auto-detected)')
    args = parser.parse_args()

    if '/' in args.name or args.name in ('', '.', '..'):
        sys.exit(f'error: invalid token name {args.name!r}')

    tokens_dir = args.tokens_dir or default_tokens_dir()
    tokens_dir.mkdir(parents=True, exist_ok=True)

    token_path = tokens_dir / args.name
    if token_path.exists():
        sys.exit(f'error: {token_path} already exists; delete it to replace')

    token = secrets.token_urlsafe(32)
    token_path.write_text(token + '\n')
    print(token)


if __name__ == '__main__':
    main()