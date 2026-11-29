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
TABLES = {"saved_items", "question_watches", "papers", "folders", "membership", "tags", "comments", "reader_annotations",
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
            CREATE INDEX IF NOT EXISTS account_sequence ON events(account,sequence);
            CREATE INDEX IF NOT EXISTS account_stream_sequence ON events(account,(json_extract(body,'$.table') IN ('saved_items','question_watches')),sequence);
        """)
        with self.db:
            self.db.execute("INSERT INTO server SELECT ? WHERE NOT EXISTS(SELECT 1 FROM server)", (str(uuid.uuid4()),))

    def request(self, user, op, payload):
        account = hashlib.sha256(user.encode()).hexdigest()
        with self.lock, self.db:
            last = self.db.execute("SELECT COALESCE(MAX(sequence),0) FROM events WHERE account=?", (account,)).fetchone()[0]
            identity = self.db.execute("SELECT id FROM server").fetchone()[0]
            if op == "hello":
                return {"server": identity, "account": account, "tail": last, "discovery": True}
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
                    mutation = str(uuid.UUID(event["mutation"]))
                    if event["table"] not in TABLES or not isinstance(event["key"], list):
                        raise ValueError("Invalid entity")
                    row = event.get("new")
                    if event["table"] in {"papers","saved_items"} and row and row.get("pdf"):
                        digest = row["pdf"]
                        if not re.fullmatch("[0-9a-f]{64}", digest) or not (root / digest).is_file():
                            raise ValueError("Upload the PDF first")
                    body = json.dumps(event, sort_keys=True, separators=(",", ":"))
                    existing = self.db.execute("SELECT body FROM events WHERE account=? AND mutation=?", (account, mutation)).fetchone()
                    if existing and existing[0] != body:
                        raise ValueError("Mutation identifier reused")
                    if not existing:
                        self.db.execute("INSERT INTO events(account,mutation,body) VALUES(?,?,?)", (account, mutation, body))
                return {"accepted": len(events)}
            if op == "pull":
                after = payload["after"]
                if type(after) is not int or not 0 <= after <= last:
                    raise ValueError("Backup predates local cursor")
                events = []
                size = 0
                discovery_only = payload.get("stream") == "discovery"
                for seq, body in self.db.execute("SELECT sequence,body FROM events WHERE account=? AND (json_extract(body,'$.table') IN ('saved_items','question_watches'))=? AND sequence>? ORDER BY sequence LIMIT 100", (account,discovery_only,after)):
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
