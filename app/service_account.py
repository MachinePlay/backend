"""Create a service account, an account nobody signs in to, and print a new
API token for it: ``python -m app.service_account <login> [--name …]``.

Run again to mint another token. The handle may be a reserved one, which is
how the ``machineplay`` account exists.
"""

import argparse
import asyncio

from app import db
from app.auth.tokens import mint_token
from app.exceptions import InvalidError
from app.users.models import User
from app.users.service import HANDLE_RE, find_by_login


async def main(login: str, name: str | None, avatar_url: str) -> None:
    client = await db.connect()
    try:
        user = await find_by_login(login)
        if user is None:
            if not HANDLE_RE.fullmatch(login):
                raise InvalidError(f"invalid handle {login!r}")
            user = await User(login=login, name=name, avatar_url=avatar_url).insert()
            print(f"created service account {login}")
        elif user.github_id is not None:
            raise SystemExit(f"{login} is a GitHub account, not a service account")
        print(await mint_token(user))
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("login", type=str.lower)
    parser.add_argument("--name")
    parser.add_argument("--avatar-url", default="")
    args = parser.parse_args()
    asyncio.run(main(args.login, args.name, args.avatar_url))
