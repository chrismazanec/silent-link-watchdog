"""CLI entrypoint: `python -m app [--mock] [--host H] [--port N] [--hash-password]`."""

from __future__ import annotations

import argparse
import logging
import os


def main() -> None:
    parser = argparse.ArgumentParser(prog="silent-link-watchdog")
    parser.add_argument("--mock", action="store_true",
                        help="use synthetic balance data; disables auth (local testing)")
    parser.add_argument("--hash-password", action="store_true",
                        help="prompt for a password, print its AUTH_PASSWORD_HASH value, exit")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "info"))
    args = parser.parse_args()

    if args.hash_password:
        import getpass

        from .auth import hash_password

        plain = getpass.getpass("Password to hash: ")
        if not plain:
            parser.error("empty password")
        print(hash_password(plain))
        return

    if args.mock:
        os.environ["MOCK"] = "1"
        os.environ.setdefault("AUTH_DISABLED", "1")
        os.environ.setdefault("DB_PATH", "./data/mock.db")

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    import uvicorn

    from .config import load_settings

    settings = load_settings()
    host = args.host or settings.host
    port = args.port or settings.port
    # Pass the import string so uvicorn builds the app (with its lifespan).
    uvicorn.run("app.main:app", host=host, port=port, log_level=args.log_level)


if __name__ == "__main__":
    main()
