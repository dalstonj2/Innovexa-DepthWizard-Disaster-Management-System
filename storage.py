from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from gridfs import GridFSBucket
from pymongo import MongoClient

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")


def connect_database():
    uri = os.environ.get("MONGO_URI", "mongodb://localhost:27017")
    client = MongoClient(uri, serverSelectionTimeoutMS=5000)
    try:
        client.admin.command("ping")
        database = client[os.environ.get("MONGO_DATABASE", "depthwizard")]

        database.users.create_index("username", unique=True)
        database.roles.create_index("name_key", unique=True)
        database.incident_access.create_index(
            [("user_id", 1), ("incident_id", 1)], unique=True
        )
        database.incident_access.create_index([("incident_id", 1), ("user_id", 1)])
        database.incidents.create_index("created_at")
        database.jobs.create_index("scene", unique=True)
        database.jobs.create_index([("incident_id", 1), ("created_at", -1)])
        database.jobs.create_index([("owner_id", 1), ("created_at", -1)])

        bucket = GridFSBucket(database, bucket_name="files")
        database["files.files"].create_index("metadata.incident_id")
        database["files.files"].create_index("metadata.job_id")
        database["files.files"].create_index("metadata.owner_id")
        return client, database, bucket
    except Exception:
        client.close()
        raise
