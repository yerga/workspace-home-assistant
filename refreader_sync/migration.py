"""Import a decrypted cold Supervisor backup once, before creating a fresh sync store."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tarfile
import tempfile
import uuid

BLOB = re.compile(r"files/([a-f0-9]{64})/([a-f0-9]{64})(\.part)?")


def import_backup(archive, root):
    root = Path(root)
    if (root / ".imported-local-backup").is_file():
        return
    if root.exists():
        raise ValueError(
            "Migration requires an unused library directory. Existing data was preserved."
        )
    with tempfile.TemporaryDirectory(
        dir=root.parent, prefix=".refreader-import-"
    ) as work:
        staged = Path(work) / "library"
        staged.mkdir()
        with tarfile.open(archive, "r:*") as outer:
            members = [
                m
                for m in outer
                if m.name.removeprefix("./")
                in ("local_refreader_sync.tar.gz", "local_refreader_sync.tar")
            ]
            if len(members) != 1 or not members[0].isreg():
                raise ValueError(
                    "Choose a decrypted Home Assistant backup containing the local Refreader app."
                )
            with (
                outer.extractfile(members[0]) as stream,
                tarfile.open(fileobj=stream, mode="r|*") as app,
            ):
                for member in app:
                    name = member.name.removeprefix("./")
                    if not name.startswith("data/library/") or member.isdir():
                        continue
                    relative = name[len("data/library/") :]
                    blob = BLOB.fullmatch(relative)
                    if not member.isreg() or (
                        not blob and relative != "changes.sqlite3"
                    ):
                        raise ValueError(
                            "Unexpected library file. Use a fresh cold backup."
                        )
                    target = staged / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with app.extractfile(member) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output, 1024 * 1024)
                    if blob and not blob[3]:
                        with target.open("rb") as content:
                            if (
                                hashlib.file_digest(content, "sha256").hexdigest()
                                != blob[2]
                            ):
                                raise ValueError(
                                    "A PDF in the backup failed its checksum."
                                )
        with closing(
            sqlite3.connect(
                (staged / "changes.sqlite3").as_uri() + "?mode=ro", uri=True
            )
        ) as db:
            if db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
                raise ValueError("Invalid change database.")
            ids = db.execute("SELECT id FROM server").fetchall()
            if len(ids) != 1 or str(uuid.UUID(ids[0][0])) != ids[0][0]:
                raise ValueError("Missing sync server identity.")
            for account, digest in db.execute(
                "SELECT DISTINCT account,coalesce(json_extract(body,'$.new.pdf'),json_extract(body,'$.new.digest')) FROM events WHERE coalesce(json_extract(body,'$.new.pdf'),json_extract(body,'$.new.digest'))<>''"
            ):
                if (
                    not all(
                        isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v)
                        for v in (account, digest)
                    )
                    or not (staged / "files" / account / digest).is_file()
                ):
                    raise ValueError("A referenced PDF is missing from the backup.")
        (staged / ".imported-local-backup").touch()
        os.rename(staged, root)
