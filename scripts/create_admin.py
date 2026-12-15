from __future__ import annotations

import getpass
import re
import uuid
from datetime import datetime, timezone

from pymongo.errors import DuplicateKeyError

from security import hash_password, valid_password
from storage import connect_database


def main() -> int:
    username = input("Administrator username: ").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,79}", username):
        print("Use 3-80 lowercase letters, numbers, dots, underscores or hyphens.")
        return 1

    password = getpass.getpass("Administrator password (12+ characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation or not valid_password(password):
        print("Passwords must match and be at least 12 characters.")
        return 1

    client, database, _ = connect_database()
    try:
        if database.users.count_documents({"role": "administrator"}) > 0:
            print("An administrator already exists. Create additional accounts in the admin page.")
            return 1
        display_name = input("Administrator display name: ").strip() or username
        database.users.insert_one({
            "_id": uuid.uuid4().hex,
            "username": username,
            "display_name": display_name[:120],
            "password_hash": hash_password(password),
            "role": "administrator",
            "disabled": False,
            "created_at": datetime.now(timezone.utc),
        })
    except DuplicateKeyError:
        print("That username already exists.")
        return 1
    finally:
        client.close()

    print("Administrator account created. Sign in at http://localhost:8000/login")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
