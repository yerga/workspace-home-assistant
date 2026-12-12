"""Account-scoped, read-only storage inspector served through Supervisor ingress."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from heapq import nsmallest
from html import escape
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from unicodedata import normalize
from urllib.parse import parse_qs, urlencode, urlsplit

SUPERVISOR = "172.30.32.2"
BLOB = re.compile(r"[0-9a-f]{64}(?:\.part)?")
PAGE = 50
SEARCH_LIMIT = 160
STYLE = """
:root{color-scheme:light dark;font:15px/1.45 system-ui,sans-serif}body{margin:auto;max-width:78rem;padding:1.2rem}
header,nav{display:flex;align-items:center;gap:1rem;flex-wrap:wrap}h1{margin:.3rem 0}h2{margin:1.4rem 0 .3rem}
a{color:light-dark(#17644b,#93d9b8)}p{margin:.5rem 0}small,code{overflow-wrap:anywhere}
section{overflow-x:auto}table{width:100%;border-collapse:collapse;margin:.6rem 0;text-align:left}
td,th{padding:.48rem .6rem;border-bottom:1px solid #82828266;vertical-align:top}
td:first-child{min-width:13rem}time{white-space:nowrap}pre{white-space:pre-wrap;overflow-wrap:anywhere}
.pdf-storage{border:1px solid light-dark(#d6e0d9,#38453f);border-radius:.65rem;margin:.8rem 0}
.pdf-storage table{min-width:47rem;table-layout:fixed;margin:0}
.pdf-storage th{background:light-dark(#edf3ef,#26332e);font-size:.86rem;font-weight:650}
.pdf-storage td,.pdf-storage th{box-sizing:border-box;padding:.65rem .75rem;vertical-align:middle;border-color:light-dark(#e0e8e2,#38453f)}
.pdf-storage tr:last-child td{border-bottom:0}
.pdf-storage tbody tr:hover,.pdf-storage tbody tr:focus-within{background:light-dark(#f4f8f5,#232d28)}
.pdf-storage td:first-child{min-width:0}
.pdf-storage th:nth-child(2){width:47%}
.pdf-storage th:nth-child(3){width:6.4rem}
.pdf-storage th:nth-child(4){width:5.6rem}
.pdf-storage th:nth-child(5){width:10.2rem}
.pdf-storage td:nth-child(4),.pdf-storage th:nth-child(4){text-align:right}
.pdf-storage td:nth-child(n+4){white-space:nowrap;font-size:.84rem;font-variant-numeric:tabular-nums}
.pdf-title,.pdf-filename{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pdf-title{font-weight:550}
.pdf-title a{text-decoration-thickness:1px;text-underline-offset:.15em}
.pdf-filename{font-size:.8rem;color:light-dark(#4d6056,#b6c5bc)}
.pdf-state{display:inline-block;border-radius:1rem;padding:.13rem .45rem;font-size:.76rem;font-weight:600;white-space:nowrap}
.pdf-state.complete{background:light-dark(#e0efe5,#244537);color:light-dark(#245c3d,#b1e0c4)}
.pdf-state.uploading{background:light-dark(#fff0d2,#473921);color:light-dark(#70500e,#ffda95)}
.pdf-search{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap;margin:.8rem 0}
.pdf-search input,.pdf-search button{font:inherit;padding:.45rem .65rem;border:1px solid light-dark(#b9c8bf,#57655d);border-radius:.35rem}
.pdf-search input{flex:1 1 12rem;max-width:25rem;min-width:0;background:light-dark(#fff,#212b26);color:inherit}
.pdf-search button{cursor:pointer;background:light-dark(#edf3ef,#26332e);color:inherit}
.pdf-search button:hover{background:light-dark(#e0efe5,#244537)}
@media(max-width:60rem){.pdf-storage th:nth-child(2){width:32%}}
"""


def size(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:,} B" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def modified(info):
    return datetime.fromtimestamp(info.st_mtime, timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


def table(headers, rows, section=""):
    return (
        f"<section{section}><table><thead><tr>"
        + "".join(f'<th scope="col">{h}</th>' for h in headers)
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in rows
        )
        + "</tbody></table></section>"
    )


def blob_dir(root, account):
    files = root / "files"
    folder = files / account
    if files.is_symlink() or folder.is_symlink():
        raise FileNotFoundError
    return folder


def has_blob(folder, name):
    try:
        return stat.S_ISREG((folder / name).lstat().st_mode)
    except FileNotFoundError:
        return False


def pdf_link(name, label):
    return f'<a href="pdf/{name}">{label}</a>'


def paper_title(db, account, digest):
    row = db.execute(
        """SELECT coalesce(json_extract(body,'$.new.title'),json_extract(body,'$.new.name'),json_extract(body,'$.new.caption'),
        CASE WHEN json_valid(json_extract(body,'$.new.draft')) THEN json_extract(json_extract(body,'$.new.draft'),'$.title') END)
        FROM events WHERE account=? AND coalesce(json_extract(body,'$.new.pdf'),json_extract(body,'$.new.digest'))=? ORDER BY sequence DESC LIMIT 1""",
        (account, digest),
    ).fetchone()
    return str(row[0]) if row and row[0] else ""


def stored_files(db, folder, account, after, terms):
    if not folder.is_dir():
        return []
    with os.scandir(folder) as entries:
        files = (
            entry.name
            for entry in entries
            if entry.name > after
            and BLOB.fullmatch(entry.name)
            and entry.is_file(follow_symlinks=False)
        )
        if not terms:
            return [
                (name, paper_title(db, account, name[:64]))
                for name in nsmallest(PAGE + 1, files)
            ]

        def matching_titles():
            for name in files:
                title = paper_title(db, account, name[:64])
                folded = normalize("NFKC", title).casefold()
                if all(term in folded for term in terms):
                    yield name, title

        return nsmallest(PAGE + 1, matching_titles())


def inventory(db, root, account, params):
    folder = blob_dir(root, account)
    after = params.get("after", [""])[0]
    if after and not BLOB.fullmatch(after):
        raise ValueError
    query = params.get("q", [""])[0].strip()[:SEARCH_LIMIT]
    terms = normalize("NFKC", query).casefold().split()
    files = stored_files(db, folder, account, after, terms)
    rows = []
    for name, title in files[:PAGE]:
        try:
            info = (folder / name).lstat()
        except FileNotFoundError:  # A partial upload may have just completed.
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        digest = name[:64]
        partial = name.endswith(".part")
        label = escape(title) if title else ("Partial upload" if partial else "Open PDF")
        document = label if partial else pdf_link(digest, label)
        state = "uploading" if partial else "complete"
        rows.append(
            (
                f'<span class="pdf-title" title="{label}">{document}</span>',
                f'<code class="pdf-filename" title="{name}">{name}</code>',
                f'<span class="pdf-state {state}">{state.capitalize()}</span>',
                size(info.st_size),
                modified(info),
            )
        )
    identity = db.execute("SELECT id FROM server").fetchone()[0]
    db_rows = []
    for name in (
        "changes.sqlite3",
        "changes.sqlite3-wal",
        "changes.sqlite3-shm",
        "changes.sqlite3-journal",
    ):
        try:
            info = (root / name).lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            label = (
                '<a href="?view=journal">changes.sqlite3</a>'
                if name == "changes.sqlite3"
                else name
            )
            db_rows.append((label, size(info.st_size), modified(info)))
    result = (
        "<h2>Database files</h2><p>The shared database contains the sync journal. Open it to inspect your changes.</p>"
        + table(["File", "On disk", "Modified"], db_rows)
    )
    result += (
        f'<p><small>Server ID <code>{escape(identity)}</code></small></p>'
        f'<h2 id="pdf-storage">PDF storage</h2><p><small>/data/library/files/<code>{account}</code>/</small></p>'
        '<form class="pdf-search" role="search" method="get" action="./#pdf-storage">'
        f'<input type="search" name="q" aria-label="Search PDF titles" placeholder="Search PDF titles" maxlength="{SEARCH_LIMIT}" value="{escape(query)}">'
        '<button type="submit">Search</button>'
        + ('<a href="./#pdf-storage">Clear</a>' if terms else "")
        + "</form>"
    )
    result += (
        table(
            ["Document", "Stored filename (SHA-256)", "State", "On disk", "Modified"],
            rows,
            ' class="pdf-storage" aria-label="PDF files" tabindex="0"',
        )
        if rows
        else (
            "<p>No matching PDF titles on this page.</p>"
            if terms else "<p>No files on this page for your Home Assistant account.</p>"
        )
    )
    if len(files) > PAGE:
        page = {"after": files[PAGE - 1][0]}
        if terms:
            page["q"] = query
        result += f'<a href="?{escape(urlencode(page))}#pdf-storage">Next files →</a>'
    return result


def journal(db, root, account, params):
    before = int(params.get("before", [str(2**63 - 1)])[0])
    if not 0 < before <= 2**63 - 1:
        raise ValueError
    folder = blob_dir(root, account)
    records = db.execute(
        """SELECT sequence,json_extract(body,'$.table'),json_extract(body,'$.key'),
        json_type(body,'$.new'),coalesce(json_extract(body,'$.new.pdf'),json_extract(body,'$.new.digest')) FROM events
        WHERE account=? AND sequence<? ORDER BY sequence DESC LIMIT ?""",
        (account, before, PAGE + 1),
    ).fetchall()
    rows = []
    for seq, entity, key, kind, digest in records[:PAGE]:
        file = "—"
        if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
            file = (
                pdf_link(digest, "Open PDF")
                if has_blob(folder, digest)
                else "Missing on disk"
            )
        rows.append(
            (
                f'<a href="?event={seq}">{seq}</a>',
                escape(str(entity)),
                escape(str(key)),
                "Deletion" if kind in (None, "null") else "Saved",
                file,
            )
        )
    result = "<h2>Sync journal</h2><p>Newest changes for your account. Select a sequence to inspect the stored event.</p>"
    result += (
        table(["Sequence", "Record type", "Record key", "Change", "Attachment"], rows)
        if rows
        else "<p>No journal entries on this page.</p>"
    )
    if len(records) > PAGE:
        result += f'<a href="?view=journal&amp;before={records[PAGE - 1][0]}">Older changes →</a>'
    return result


def render(root, account, params):
    with closing(
        sqlite3.connect(
            (root / "changes.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=2
        )
    ) as db:
        if "event" in params:
            seq = int(params["event"][0])
            if not 0 < seq <= 2**63 - 1:
                raise ValueError
            row = db.execute(
                "SELECT body FROM events WHERE account=? AND sequence=?", (account, seq)
            ).fetchone()
            if not row:
                raise FileNotFoundError
            content = f"<h2>Journal event {seq}</h2><pre>{escape(row[0])}</pre>"
        elif params.get("view") == ["journal"]:
            content = journal(db, root, account, params)
        else:
            content = inventory(db, root, account, params)
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Refreader storage</title><style>{STYLE}</style>'
        '<header><h1>Refreader storage</h1><small>Read-only</small></header><nav aria-label="Storage"><a href="./">Stored files</a><a href="?view=journal">Sync journal</a></nav>'
        + content
        + "</html>"
    ).encode()


class Inspector(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        user = self.headers.get("X-Remote-User-Id", "")
        if self.client_address[0] != SUPERVISOR or not user or len(user) > 128:
            self.send_error(403)
            return
        account = sha256(user.encode()).hexdigest()
        route = urlsplit(self.path)
        try:
            match = re.fullmatch(r"/pdf/([0-9a-f]{64})", route.path)
            if match:
                digest = match[1]
                folder = blob_dir(self.server.root, account)
                with os.fdopen(
                    os.open(
                        folder / digest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    ),
                    "rb",
                ) as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        raise FileNotFoundError
                    self.headers_for("application/pdf", info.st_size, digest)
                    shutil.copyfileobj(stream, self.wfile, 256 * 1024)
            elif route.path == "/":
                params = parse_qs(route.query, max_num_fields=4)
                body = render(self.server.root, account, params)
                self.headers_for(
                    "text/html; charset=utf-8", len(body),
                    allow_search="event" not in params and params.get("view") != ["journal"],
                )
                self.wfile.write(body)
            else:
                self.send_error(404)
        except (FileNotFoundError, IsADirectoryError):
            self.send_error(404)
        except ValueError:
            self.send_error(400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, sqlite3.Error):
            self.send_error(503, "Storage temporarily unavailable")

    def headers_for(self, media, length, digest=None, *, allow_search=False):
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if digest:
            self.send_header("Content-Disposition", f'inline; filename="{digest}.pdf"')
        else:
            form_action = "'self'" if allow_search else "'none'"
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action {form_action}",
            )
        self.end_headers()
