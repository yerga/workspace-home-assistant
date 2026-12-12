"""Private Home Assistant app. The bridge supplies the authenticated user's identity."""
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CHUNK = 192 * 1024
RESEARCH = {"supplements","figure_clips","literature_alerts","alert_hits","notebook_entries"}
TABLES = RESEARCH | {"saved_items", "question_watches", "papers", "folders", "membership", "tags", "comments", "reader_annotations",
          "reading_positions", "reading_history", "reader_layout", "capture_sources", "doi_hints", "review_drafts"}


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.root / "changes.sqlite3", check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS server(id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS events(sequence INTEGER PRIMARY KEY, account TEXT, mutation TEXT,
                body TEXT, UNIQUE(account,mutation));
            CREATE INDEX IF NOT EXISTS account_pdf ON events(account,json_extract(body,'$.new.pdf'),sequence DESC) WHERE json_extract(body,'$.new.pdf') IS NOT NULL;
            CREATE INDEX IF NOT EXISTS stored_digest ON events(account,coalesce(json_extract(body,'$.new.pdf'),json_extract(body,'$.new.digest')),sequence DESC);
            CREATE INDEX IF NOT EXISTS feed_sequence ON events(account,CASE WHEN json_extract(body,'$.table') IN ('supplements','figure_clips','literature_alerts','alert_hits','notebook_entries') THEN 2 WHEN json_extract(body,'$.table') IN ('saved_items','question_watches') THEN 1 ELSE 0 END,sequence);
            CREATE TABLE IF NOT EXISTS deleted_papers(account TEXT, id TEXT, PRIMARY KEY(account,id));
            CREATE TABLE IF NOT EXISTS retired_files(account TEXT, digest TEXT, PRIMARY KEY(account,digest));
            CREATE TABLE IF NOT EXISTS redacted_events(sequence INTEGER PRIMARY KEY, original_hash TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS account_entity_key ON events(account,json_extract(body,'$.table'),json_extract(body,'$.key'),sequence);
            CREATE INDEX IF NOT EXISTS account_new_paper ON events(account,json_extract(body,'$.new.paper')) WHERE json_extract(body,'$.new.paper') IS NOT NULL;
            CREATE INDEX IF NOT EXISTS account_old_paper ON events(account,json_extract(body,'$.old.paper')) WHERE json_extract(body,'$.old.paper') IS NOT NULL;
            CREATE INDEX IF NOT EXISTS account_sequence ON events(account,sequence);
            CREATE INDEX IF NOT EXISTS account_stream_sequence ON events(account,(json_extract(body,'$.table') IN ('saved_items','question_watches')),sequence);
        """)
        with self.db:
            self.db.execute("INSERT INTO server SELECT ? WHERE NOT EXISTS(SELECT 1 FROM server)", (str(uuid.uuid4()),))

    def request(self, user, op, payload):
        account = hashlib.sha256(user.encode()).hexdigest()
        with self.lock:
            with self.db:
                result = self.run_request(account, op, payload)
            if op in {"hello", "push"}:
                self.finish_purges(account)
            return result

    def retire(self, account, *rows):
        for row in rows:
            digest = (row or {}).get("pdf") or (row or {}).get("digest","")
            if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
                self.db.execute("INSERT OR IGNORE INTO retired_files VALUES(?,?)", (account,digest))

    def finish_purges(self, account):
        folder = self.root / "files" / account
        pending = self.db.execute("SELECT digest FROM retired_files WHERE account=?", (account,)).fetchall()
        with self.db:
            for (digest,) in pending:
                referenced = self.db.execute("""
                    SELECT 1 FROM events e WHERE e.account=? AND coalesce(json_extract(e.body,'$.new.pdf'),json_extract(e.body,'$.new.digest'))=?
                      AND NOT EXISTS (SELECT 1 FROM events later
                        WHERE later.account=e.account AND json_extract(later.body,'$.table')=json_extract(e.body,'$.table')
                          AND json_extract(later.body,'$.key')=json_extract(e.body,'$.key') AND later.sequence>e.sequence)
                    LIMIT 1
                """, (account,digest)).fetchone()
                if not referenced:
                    histories = self.db.execute("""
                        SELECT sequence,body FROM events WHERE account=? AND
                            (coalesce(json_extract(body,'$.new.pdf'),json_extract(body,'$.new.digest'))=? OR coalesce(json_extract(body,'$.old.pdf'),json_extract(body,'$.old.digest'))=?)
                    """, (account,digest,digest)).fetchall()
                    for sequence, body in histories:
                        event = json.loads(body)
                        for field in ("old", "new"):
                            if (event.get(field) or {}).get("digest") == digest:
                                event[field] = None
                            if (event.get(field) or {}).get("pdf") == digest:
                                event[field]["pdf"] = ""
                        self.replace_event(sequence, body, event)
                    (folder / digest).unlink(missing_ok=True)
                    (folder / (digest + ".part")).unlink(missing_ok=True)
                self.db.execute("DELETE FROM retired_files WHERE account=? AND digest=?", (account,digest))

    def redact(self, account, table, key):
        packed = json.dumps(key, separators=(",", ":"), ensure_ascii=False)
        if table == "papers":
            rows = self.db.execute("""
                SELECT sequence,body FROM events WHERE account=? AND (
                  (json_extract(body,'$.table')='papers' AND json_extract(body,'$.key')=?)
                  OR json_extract(body,'$.new.paper')=? OR json_extract(body,'$.old.paper')=? OR json_extract(body,'$.new.related')=?)
            """, (account,packed,key[0],key[0],key[0])).fetchall()
        else:
            rows = self.db.execute("""
                SELECT sequence,body FROM events WHERE account=? AND json_extract(body,'$.table')=?
                  AND json_extract(body,'$.key')=?
            """, (account,table,packed)).fetchall()
        for sequence, body in rows:
            event = json.loads(body)
            old, row = event.get("old"), event.get("new")
            self.retire(account, old, row)
            event["old"] = None
            # A child can have moved to the retained reference during a merge.
            if table != "papers" or event["table"] == "papers" or (row or {}).get("paper") == key[0] or (row or {}).get("related")==key[0]:
                event["new"] = None
            self.replace_event(sequence, body, event)

    def replace_event(self, sequence, original, event):
        self.db.execute("INSERT OR IGNORE INTO redacted_events VALUES(?,?)",
                        (sequence,hashlib.sha256(original.encode()).hexdigest()))
        self.db.execute("UPDATE events SET body=? WHERE sequence=?",
                        (json.dumps(event,sort_keys=True,separators=(",", ":")),sequence))

    def push_event(self, account, folder, event):
        mutation = str(uuid.UUID(event["mutation"]))
        table, key = event["table"], event["key"]
        if table not in TABLES or not isinstance(key,list) or not key or not all(isinstance(k,str) for k in key):
            raise ValueError("Invalid entity")
        row = event.get("new")
        body = json.dumps(event, sort_keys=True, separators=(",", ":"))
        existing = self.db.execute("""
            SELECT body,original_hash FROM events LEFT JOIN redacted_events USING(sequence)
            WHERE account=? AND mutation=?
        """, (account,mutation)).fetchone()
        if existing:
            if existing[0] != body and existing[1] != hashlib.sha256(body.encode()).hexdigest():
                raise ValueError("Mutation identifier reused")
            return
        owner = key[0] if table == "papers" else (row or {}).get("paper")
        if table == "saved_items" and (row or {}).get("status") == "imported":
            owner = row.get("library_id")
        related = (row or {}).get("related") if table == "notebook_entries" else None
        if row is not None and (owner or related) and self.db.execute(
            "SELECT 1 FROM deleted_papers WHERE account=? AND id IN (?,?)", (account,owner,related)
        ).fetchone():
            self.retire(account, row)
            return
        if table in {"supplements","figure_clips"} and row:
            digest = row.get("digest","")
            if not re.fullmatch("[0-9a-f]{64}", digest) or not (folder / digest).is_file():
                raise ValueError("Upload the supporting PDF first")
        if table in {"supplements","figure_clips"} and not row:
            self.retire(account,event.get("old"))
        if table in {"papers","saved_items"} and row and row.get("pdf"):
            digest = row["pdf"]
            if not re.fullmatch("[0-9a-f]{64}", digest) or not (folder / digest).is_file():
                raise ValueError("Upload the PDF first")
        self.db.execute("INSERT INTO events(account,mutation,body) VALUES(?,?,?)", (account,mutation,body))
        if table == "saved_items" and (event.get("old") or {}).get("pdf") != (row or {}).get("pdf"):
            self.retire(account, event.get("old"))
        if row is None and table in {"papers", "saved_items"}:
            if table == "papers":
                self.db.execute("INSERT OR IGNORE INTO deleted_papers VALUES(?,?)", (account,key[0]))
            self.redact(account, table, key)

    def run_request(self, account, op, payload):
        last = self.db.execute("SELECT COALESCE(MAX(sequence),0) FROM events WHERE account=?", (account,)).fetchone()[0]
        identity = self.db.execute("SELECT id FROM server").fetchone()[0]
        if op == "hello":
            return {"server": identity, "account": account, "tail": last, "discovery": True, "trash": True, "research": True}
        if payload.get("server") != identity:
            raise ValueError("Server identity changed")
        root = self.root / "files" / account
        root.mkdir(parents=True, exist_ok=True)
        if op in {"upload", "download", "stat"}:
            digest = payload["digest"]
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Invalid digest")
            path = root / digest
            partial = root / (digest + ".part")
            if op == "stat":
                file = path if path.exists() else partial
                return {"complete": path.exists(), "offset": file.stat().st_size if file.exists() else 0}
            offset = payload["offset"]
            if type(offset) is not int or offset < 0:
                raise ValueError("Invalid offset")
            if op == "download":
                with path.open("rb") as stream:
                    stream.seek(offset)
                    return {"data": base64.b64encode(stream.read(CHUNK)).decode()}
            if path.exists():
                return {"offset": path.stat().st_size}
            data = base64.b64decode(payload["data"], validate=True)
            if len(data) > CHUNK or offset != (partial.stat().st_size if partial.exists() else 0):
                raise ValueError("Unexpected upload offset")
            with partial.open("ab") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            if payload.get("final"):
                with partial.open("rb") as source:
                    actual = hashlib.file_digest(source, "sha256").hexdigest()
                if actual != digest:
                    partial.unlink()
                    raise ValueError("Attachment digest mismatch")
                partial.replace(path)
            return {"offset": offset + len(data)}
        if op == "push":
            events = payload["events"]
            if not 0 < len(events) <= 100:
                raise ValueError("Invalid batch size")
            for event in events:
                self.push_event(account, root, event)
            return {"accepted": len(events)}
        if op == "pull":
            after = payload["after"]
            if type(after) is not int or not 0 <= after <= last:
                raise ValueError("Backup predates local cursor")
            events = []
            size = 0
            stream = payload.get("stream")
            feed = 2 if stream == "research" else int(stream == "discovery")
            for seq, body in self.db.execute("""SELECT sequence,body FROM events WHERE account=? AND CASE
                WHEN json_extract(body,'$.table') IN ('supplements','figure_clips','literature_alerts','alert_hits','notebook_entries') THEN 2
                WHEN json_extract(body,'$.table') IN ('saved_items','question_watches') THEN 1 ELSE 0 END=?
                AND sequence>? ORDER BY sequence LIMIT 100""", (account,feed,after)):
                if events and size + len(body) > 2_000_000:
                    break
                events.append([seq,json.loads(body)])
                size += len(body)
            return {"events": events}
        raise ValueError("Unknown operation")


def serve():
    from inspector import Inspector
    from migration import import_backup

    options = json.loads(Path("/data/options.json").read_text())
    token = options["bridge_token"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise SystemExit("Set a private bridge token of 32 to 128 letters, digits, underscores or hyphens.")
    if options.get("import_local_backup"):
        import_backup("/config/refreader-local-backup.tar", Path("/data/library"))
    store = Store("/data/library")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/sync" or not hmac.compare_digest(self.headers.get("Authorization",""), "Bearer " + token):
                self.send_error(403)
                return
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 12_000_000:
                    raise ValueError("Request is too large")
                req = json.loads(self.rfile.read(length))
                result = store.request(req["user"],req["op"],req["payload"])
                status = 200
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                result, status = {"error":"Sync request rejected. Check the server identity, attachment and cursor."},400
            data=json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("", 8099), Inspector) as ingress, ThreadingHTTPServer(("", 8731), Handler) as sync:
        ingress.root = store.root
        threading.Thread(target=ingress.serve_forever, daemon=True).start()
        sync.serve_forever()


if __name__ == "__main__":
    serve()
