"""Workspace synchronization service. Per-user records and immutable assets."""
import argparse
import base64
import binascii
import zlib
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import shutil
import stat
import tempfile
import threading
from urllib.parse import urlsplit
from uuid import UUID, uuid4

MAX_BODY = 9 * 1024 * 1024
MAX_SNAPSHOT = 8 * 1024 * 1024
CHUNK = 256 * 1024
MAX_ASSET = 20 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
TASK_COLLECTIONS = {
    'projects': {'title', 'color', 'archived'},
    'sections': {'title', 'projectId'},
    'tasks': {'title', 'description', 'projectId', 'sectionId', 'parentId', 'date', 'time',
              'timeZone', 'priority', 'recurrence', 'completedAt', 'successorId', 'predecessorId'},
    'comments': {'taskId', 'text'},
}
TASK_METADATA = {
    'taskLinks': {'noteIds'},
    'projectLinks': {'noteFolderIds', 'timeProjectIds'},
    'taskFilters': {'title', 'query'},
    'workspaceViews': {'title', 'layout'},
}
RECORD_FIELDS = {'id', 'createdAt', 'updatedAt', 'deletedAt', 'order'}
NOTE_COLORS = ('gray', 'brown', 'orange', 'yellow', 'green', 'blue', 'purple', 'pink', 'red')
NOTE_BACKGROUND_BLOCKS = ('paragraph', 'heading', 'toggleHeadingTitle', 'codeBlock')
NOTE_COLUMN_BLOCKS = (
    'paragraph', 'heading', 'blockquote', 'codeBlock', 'horizontalRule',
    'bulletList', 'orderedList', 'taskList', 'toggleHeading', 'table',
    'image', 'attachment', 'noteBookmark', 'liveTaskView', 'livePageView', 'noteSubpage', 'noteColumns',
)
BROWSER_READS = {'/api/revisions': 'revisions', '/api/read': 'read', '/api/state': 'read', '/api/ping': 'ping', '/api/tasks/read': 'tasks_read'}
BROWSER_WRITES = {'/api/write': 'write', '/api/tasks/write': 'tasks_write'}
WEB_FILES = {
    '/index.html': 'text/html; charset=utf-8',
    '/app.js': 'text/javascript; charset=utf-8',
    '/note-rich-editor.js': 'text/javascript; charset=utf-8',
    '/style.css': 'text/css; charset=utf-8',
    '/logo.svg': 'image/svg+xml',
}


def raster_mime(extension, data):
    if extension == 'png' and data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if extension == 'jpg' and data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if extension == 'gif' and data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if extension == 'webp' and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def references_asset(notes, ident):
    nodes = [note['content'] for note in notes]
    while nodes:
        node = nodes.pop()
        if node['type'] in ('image', 'attachment') and node.get('attrs', {}).get('assetId') == ident:
            return True
        nodes.extend(node.get('content', []))
    return False


class ApiError(Exception):
    def __init__(self, status, error, message, **details):
        self.status = status
        self.payload = dict(error=error, message=message, **details)


def reject(message):
    raise ApiError(400, 'invalid_request', message)


def uuid(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            reject('Use canonical UUIDs')
    except (ValueError, AttributeError):
        reject('Use canonical UUIDs')
    return value


def user_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        reject('Invalid user identity')
    return value


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (ValueError, UnicodeError, RecursionError):
        reject('Invalid JSON value')


def integer(value, maximum=2**53-1):
    if type(value) is not int or not 0 <= value <= maximum:
        reject('Invalid nonnegative integer')
    return value


PERSONAL_FIELDS = {
    'people': {'people': {'name', 'emails', 'description', 'noteIds', 'taskIds', 'references'}},
    'time': {'timeProjects': {'title', 'color'}, 'timeEntries': {'title', 'projectId', 'start', 'end'}}
}


def personal_date(value, zoned=False):
    if not isinstance(value, str) or len(value) > 64:
        reject('Invalid timestamp')
    if zoned and not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})', value, re.IGNORECASE):
        reject('Time entries must include a date, time and UTC offset')
    try:
        parsed = datetime.fromisoformat(value.upper().replace('Z', '+00:00'))
    except ValueError:
        reject('Invalid timestamp')
    if zoned and parsed.utcoffset() is None:
        reject('Time entries must include a UTC offset')
    return parsed


def validate_personal(area, records):
    fields = PERSONAL_FIELDS[area]
    if not isinstance(records, dict) or records.keys() != fields.keys():
        reject('Invalid collections')
    data = canonical(records)
    if len(data) > MAX_SNAPSHOT:
        reject('Snapshot too large')
    ids, emails, project_ids = set(), set(), set()
    running = False
    for kind, keys in fields.items():
        rows = records[kind]
        if not isinstance(rows, list) or len(rows) > 20000:
            reject('Invalid record count')
        for row in rows:
            if not isinstance(row, dict) or row.keys() != keys | RECORD_FIELDS:
                reject('Invalid record fields')
            ident = uuid(row['id'])
            if ident in ids:
                reject('Duplicate identity')
            ids.add(ident)
            integer(row['order'])
            personal_date(row['createdAt'])
            personal_date(row['updatedAt'])
            if row['deletedAt'] is not None:
                personal_date(row['deletedAt'])
            if kind == 'people':
                validate_person(row, emails)
                continue
            title = row['title']
            if not isinstance(title, str) or not title.strip() or len(title.encode('utf-16-le')) > 2000:
                reject('Invalid title')
            if kind == 'timeProjects':
                if not isinstance(row['color'], str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', row['color']):
                    reject('Invalid color')
                project_ids.add(ident)
            else:
                if row['projectId'] is not None and uuid(row['projectId']) not in project_ids:
                    reject('Unknown time project')
                start = personal_date(row['start'], zoned=True)
                if row['end'] is not None:
                    if personal_date(row['end'], zoned=True) <= start:
                        reject('Time entry ends before it starts')
                elif row['deletedAt'] is None:
                    if running:
                        reject('Only one time entry can be running')
                    running = True
    return data


def validate_person(row, active_emails):
    for key, limit in [('name', 1000), ('description', 20000)]:
        if not isinstance(row[key], str) or len(row[key].encode('utf-16-le')) > limit * 2:
            reject('Invalid person details')
    emails = row['emails']
    if not isinstance(emails, list) or not 1 <= len(emails) <= 50:
        reject('Invalid email count')
    seen = set()
    email_pattern = r'[^\s@<>,;\x00-\x1f\x7f]+@[^\s@<>,;.\x00-\x1f\x7f]+(?:\.[^\s@<>,;.\x00-\x1f\x7f]+)+'
    for email in emails:
        if (not isinstance(email, str) or email != email.strip().lower() or len(email.encode()) > 254
                or not re.fullmatch(email_pattern, email) or email in seen):
            reject('Invalid or duplicate email address')
        if row['deletedAt'] is None:
            if email in active_emails:
                reject('Email belongs to two active people')
            active_emails.add(email)
        seen.add(email)
    for key, limit in [('noteIds', 100), ('taskIds', 500)]:
        links = row[key]
        if not isinstance(links, list) or len(links) > limit or len({uuid(v) for v in links}) != len(links):
            reject('Invalid person links')
    refs = row['references']
    if not isinstance(refs, list) or len(refs) > 2000:
        reject('Invalid correspondence or meeting references')
    required = {'id', 'kind', 'date', 'title'}
    optional = {'accountId', 'folderId', 'messageId', 'calendarId', 'eventId', 'scope'}
    seen = set()
    for ref in refs:
        if (not isinstance(ref, dict) or not required <= ref.keys() <= required | optional
                or ref['kind'] not in ('email','meeting') or not isinstance(ref['title'], str)
                or len(ref['title'].encode('utf-16-le')) > 4000 or not isinstance(ref['id'], str)
                or not ref['id'] or len(ref['id'].encode('utf-16-le')) > 4000 or ref['id'] in seen):
            reject('Invalid person reference')
        seen.add(ref['id'])
        if ref['date'] != '':
            personal_date(ref['date'])
        for key in optional & ref.keys():
            if (not isinstance(ref[key], str) or len(ref[key].encode('utf-16-le')) > 8000
                    or re.search(r'[\x00-\x1f]', ref[key])):
                reject('Invalid person reference identity')


def validate_portable_files(links):
    if not isinstance(links, list) or len(links) > 100:
        reject('Invalid portable file links')
    seen = set()
    for link in links:
        if not isinstance(link, dict) or set(link) - {'project', 'path', 'page'}:
            reject('Invalid file link fields')
        project, path = link.get('project'), link.get('path')
        if not isinstance(project, str) or not re.fullmatch('[0-9a-f]{64}', project):
            reject('Invalid anonymous project identifier')
        if (not isinstance(path, str) or len(path.encode('utf-16-le', errors='surrogatepass')) > 8192
                or re.search(r'[\\:\x00-\x1f\x7f-\x9f]', path)
                or (path and any(not part or part.startswith('.') for part in path.split('/')))
                or (project, path) in seen):
            reject('Invalid portable file path')
        if 'page' in link and (type(link['page']) is not int or not 1 <= link['page'] <= 2**53-1):
            reject('Invalid portable page')
        seen.add((project, path))

def validate_portable_layout(layout):
    def route_key(route):
        if (not isinstance(route, dict) or set(route) - {'module', 'view', 'noteId', 'notesFilter'}
                or route.get('module') not in ('overview', 'tasks', 'notes', 'calendar', 'email', 'files', 'tracking', 'settings')
                or route.get('notesFilter', 'all') not in ('all', 'unsorted', 'starred', 'trash')
                or any(not isinstance(value, str) or len(value) > 200 for value in route.values())):
            reject('Invalid portable route')
        if route['module'] == 'tasks':
            return 'tasks:' + route.get('view', 'today')
        if route['module'] == 'notes':
            return 'notes:' + (route.get('noteId') or route.get('notesFilter', 'all'))
        return route['module']

    if (not isinstance(layout, dict) or set(layout) - {'sidebarCollapsed', 'tabs', 'activeId', 'companion', 'split', 'calendar'}
            or type(layout.get('sidebarCollapsed')) is not bool or not isinstance(layout.get('tabs'), list)
            or not 1 <= len(layout['tabs']) <= 60 or not isinstance(layout.get('activeId'), str)
            or ('split' in layout and integer(layout['split'], 75) < 25)):
        reject('Invalid portable layout')
    keys = set()
    for tab in layout['tabs']:
        if not isinstance(tab, dict) or set(tab) != {'route', 'pinned'} or type(tab['pinned']) is not bool:
            reject('Invalid portable tab')
        keys.add(route_key(tab['route']))
    if len(keys) != len(layout['tabs']) or layout['activeId'] not in keys:
        reject('Invalid active tab')
    if 'companion' in layout:
        route_key(layout['companion'])
    if 'calendar' in layout:
        calendar = layout['calendar']
        if (not isinstance(calendar, dict) or set(calendar) - {'date', 'view', 'relative'}
                or type(calendar.get('relative', False)) is not bool or calendar.get('view') not in ('agenda', 'week', 'month')
                or not isinstance(calendar.get('date'), str) or len(calendar['date']) != 10):
            reject('Invalid calendar layout')
        try:
            datetime.strptime(calendar['date'], '%Y-%m-%d')
        except ValueError:
            reject('Invalid calendar date')


def validate_filter(query):
    if (not isinstance(query, dict) or set(query) != {'due', 'labels', 'priorities'}
            or query['due'] not in ('any', 'overdue', 'today', 'tomorrow', 'this-week', 'next-week', 'no-date')
            or not isinstance(query['priorities'], list)
            or any(integer(value, 4) < 1 for value in query['priorities'])
            or len(set(query['priorities'])) != len(query['priorities'])
            or not isinstance(query['labels'], list) or len(query['labels']) > 40
            or any(not isinstance(x, str) or not x or x != x.strip() or len(x) > 64 for x in query['labels'])
            or len(set(query['labels'])) != len(query['labels'])):
        reject('Invalid saved task filter')


def validate_tasks(records):
    if not isinstance(records, dict) or set(records) not in (set(TASK_COLLECTIONS), set(TASK_COLLECTIONS) | set(TASK_METADATA)):
        reject('Invalid Tasks collections')
    ids = set()
    if (any(not isinstance(rows, list) for rows in records.values())
            or sum(len(records[kind]) for kind in TASK_COLLECTIONS) > 20000
            or sum(len(records.get(kind, [])) for kind in TASK_METADATA) > 40000):
        reject('Tasks record limit exceeded')
    for collection, fields in (TASK_COLLECTIONS | TASK_METADATA).items():
        if collection not in records:
            continue
        link = collection in ('taskLinks', 'projectLinks')
        owner_ids = {row['id'] for row in records['tasks' if collection == 'taskLinks' else 'projects']} if link else set()
        seen = set() if link else ids
        required = fields | RECORD_FIELDS
        optional = {'parentId', 'pinned'} if collection == 'projects' else {'labels', 'estimateMinutes', 'plannedStart', 'plannedMinutes', 'portableFiles'} if collection == 'tasks' else set()
        for row in records[collection]:
            if not isinstance(row, dict) or not required <= row.keys() or row.keys() - required - optional:
                reject('Invalid Tasks record fields')
            ident = uuid(row['id'])
            if ident in seen:
                reject('Duplicate Tasks record')
            seen.add(ident)
            if link:
                if ident not in owner_ids or row['deletedAt'] is not None or row['order'] != 0:
                    reject('Invalid synchronized relationship')
                for key in fields:
                    links = row[key]
                    if not isinstance(links, list) or len(links) > 100 or len({uuid(value) for value in links}) != len(links):
                        reject('Invalid linked records')
            if collection in ('taskFilters', 'workspaceViews'):
                if not isinstance(row['title'], str) or not row['title'].strip() or len(row['title']) > 1000:
                    reject('Invalid view name')
                if collection == 'taskFilters':
                    if row['title'].strip() != row['title']:
                        reject('Invalid saved filter name')
                    validate_filter(row['query'])
                else:
                    validate_portable_layout(row['layout'])
            if type(row['order']) not in (int, float) or abs(row['order']) > 2**53-1:
                reject('Invalid Tasks ordering')
            for key in ('createdAt', 'updatedAt', 'deletedAt', 'completedAt'):
                if key not in row or (row[key] is None and key in ('deletedAt', 'completedAt')):
                    continue
                try:
                    if len(row[key]) > 35 or not datetime.fromisoformat(row[key]).tzinfo:
                        reject('Invalid Tasks timestamp')
                except (ValueError, TypeError):
                    reject('Invalid Tasks timestamp')
            for key in ('title', 'description', 'text', 'color', 'timeZone'):
                if key in row and (not isinstance(row[key], str) or len(row[key]) > 100000):
                    reject('Invalid Tasks text')
            for key in ('projectId', 'sectionId', 'parentId', 'taskId', 'successorId', 'predecessorId'):
                if key in row and (row[key] is not None or key == 'taskId' or collection == 'sections'):
                    uuid(row[key])
            if collection == 'projects' and type(row['archived']) is not bool:
                reject('Invalid project archive status')
            if 'pinned' in row and type(row['pinned']) is not bool:
                reject('Invalid project pin')
            if collection == 'tasks':
                validate_portable_files(row.get('portableFiles', []))
                labels = row.get('labels', [])
                if not isinstance(labels, list) or len(labels) > 40 or any(not isinstance(x, str) or not x.strip() or x != x.strip() or len(x) > 64 for x in labels) or len(set(labels)) != len(labels):
                    reject('Invalid task labels')
                estimate = row.get('estimateMinutes')
                if estimate is not None and integer(estimate, 1440) < 1:
                    reject('Invalid task estimate')
                start, duration = row.get('plannedStart'), row.get('plannedMinutes')
                if start is not None or duration is not None:
                    if not isinstance(start, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z', start):
                        reject('Invalid task block start')
                    personal_date(start, zoned=True)
                    if integer(duration, 1440) < 1:
                        reject('Invalid task block duration')
                if integer(row['priority'], 4) < 1:
                    reject('Invalid task priority')
                for key, pattern in (('date', r'\d{4}-\d{2}-\d{2}'), ('time', r'\d{2}:\d{2}')):
                    if row[key] is not None and (not isinstance(row[key], str) or not re.fullmatch(pattern, row[key])):
                        reject('Invalid task schedule')
                rule = row['recurrence']
                if rule is not None and (
                    not isinstance(rule, dict) or not {'mode', 'intervalDays'} <= rule.keys() or rule.keys() - {'mode', 'intervalDays', 'pattern', 'monthDay', 'intervalMonths', 'until'}
                    or rule.get('pattern') not in (None, 'weekdays', 'monthly')
                    or (rule.get('pattern') and rule.get('mode') != 'fixed')
                    or (rule.get('pattern') == 'monthly' and integer(rule.get('monthDay'), 31) < 1)
                    or ('intervalMonths' in rule and (rule.get('pattern') != 'monthly' or integer(rule['intervalMonths'], 120) < 1))
                    or ('until' in rule and (not isinstance(rule['until'], str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', rule['until'])))
                    or rule['mode'] not in ('fixed', 'completion') or integer(rule['intervalDays'], 3650) < 1
                    or row['date'] is None or row['parentId'] is not None
                ):
                    reject('Invalid task recurrence')
    active = {kind: {row['id']: row for row in rows if not row['deletedAt']} for kind, rows in records.items()}
    projects = active['projects']
    checked = set()
    for start in projects:
        path, current = set(), start
        while current is not None and current not in checked:
            if current not in projects or current in path:
                reject('Invalid project hierarchy')
            path.add(current)
            current = projects[current].get('parentId')
        checked.update(path)
    for section in active['sections'].values():
        if section['projectId'] not in active['projects']:
            reject('Section project is missing')
    for task in active['tasks'].values():
        project, section, parent = (task[key] for key in ('projectId', 'sectionId', 'parentId'))
        predecessor = active['tasks'].get(task['predecessorId'])
        if predecessor and predecessor['successorId'] != task['id']:
            reject('Competing recurring occurrences')
        if project is not None and project not in active['projects']:
            reject('Task project is missing')
        if section is not None and (section not in active['sections'] or active['sections'][section]['projectId'] != project):
            reject('Task section does not belong to its project')
        if parent is not None:
            owner = active['tasks'].get(parent)
            if not owner or owner['parentId'] is not None or (owner['projectId'], owner['sectionId']) != (project, section):
                reject('Invalid subtask parent')
    if any(row['taskId'] not in active['tasks'] for row in active['comments'].values()):
        reject('Comment task is missing')
    data = canonical(records)
    if len(data) > MAX_SNAPSHOT:
        reject('Tasks snapshot exceeds its size limit')
    return data


def asset_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f-]{36}\.(png|jpg|gif|webp|pdf|txt|md|csv|docx|xlsx|pptx|zip)', value):
        reject('Invalid owned asset ID')
    uuid(value.rsplit('.',1)[0])
    return value


def digest_value(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        reject('Invalid SHA-256')
    return value


def validate_snapshot(notes, assets):
    if not isinstance(notes, list) or len(notes) > 10000 or not isinstance(assets, list) or len(assets) > 5000:
        reject('Snapshot exceeds record limits')
    if len(canonical(dict(notes=notes, assets=assets))) > MAX_SNAPSHOT:
        raise ApiError(413, 'too_large', 'Notes snapshot exceeds 8 MiB')
    manifest = {}
    for item in assets:
        if not isinstance(item,dict) or set(item) != {'id','sha256','size'}:
            reject('Invalid asset manifest')
        ident = asset_id(item['id'])
        digest_value(item['sha256']); integer(item['size'], MAX_ASSET)
        if ident in manifest:
            reject('Duplicate asset ID')
        manifest[ident] = item
    by_id = {}
    required = {'id','revision','createdAt','updatedAt','deletedAt','order','title','parentId','content','pinned'}
    optional = {'kind','icon','portableFiles'}
    refs = set()
    for note in notes:
        if not isinstance(note,dict) or not required <= set(note) or set(note) - required - optional:
            reject('Invalid note shape')
        validate_portable_files(note.get('portableFiles', []))
        ident = uuid(note['id'])
        if ident in by_id:
            reject('Duplicate note ID')
        by_id[ident] = note
        integer(note['revision'])
        if type(note['order']) not in (int,float) or isinstance(note['order'],bool):
            reject('Invalid note order')
        for key in ('createdAt','updatedAt'):
            if not isinstance(note[key],str) or not 1 <= len(note[key]) <= 64:
                reject('Invalid note timestamp')
        if note['deletedAt'] is not None and (not isinstance(note['deletedAt'],str) or not 1 <= len(note['deletedAt']) <= 64):
            reject('Invalid deletion timestamp')
        if not isinstance(note['title'],str) or len(note['title']) > 1000 or type(note['pinned']) is not bool:
            reject('Invalid note title or pin')
        if note.get('kind','page') not in ('page','folder'):
            reject('Invalid note kind')
        if note['parentId'] is not None:
            uuid(note['parentId'])
        if 'icon' in note and (not isinstance(note['icon'],str) or len(note['icon']) > 100):
            reject('Invalid icon')
        doc = note['content']
        if not isinstance(doc,dict) or doc.get('type') != 'doc':
            reject('Invalid note document')
        stack=[(doc,0,None)]; count=0
        while stack:
            node,depth,parent_type=stack.pop(); count+=1
            if depth>100 or count>100000 or not isinstance(node,dict) or not isinstance(node.get('type'),str):
                reject('Invalid document node or nesting')
            if set(node)-{'type','attrs','content','text','marks'}:
                reject('Unknown document fields')
            if 'text' in node and not isinstance(node['text'],str):
                reject('Invalid document text')
            attrs=node.get('attrs',{})
            if not isinstance(attrs,dict): reject('Invalid node attributes')
            if node['type'] in ('image','attachment'):
                refs.add(asset_id(attrs.get('assetId')))
                if attrs.get('src') not in (None, ''):
                    reject('Owned assets must not include device or remote source URLs')
            children=node.get('content',[])
            if not isinstance(children,list): reject('Invalid document children')
            kind = node['type']
            block_background = attrs.get('noteBlockBackground')
            if block_background is not None and (kind not in NOTE_BACKGROUND_BLOCKS or block_background not in NOTE_COLORS):
                reject('Invalid note block background')
            if kind in ('tableCell', 'tableHeader'):
                if attrs.get('backgroundColor') not in (None, *NOTE_COLORS):
                    reject('Invalid table cell background')
                if attrs.get('textAlign') not in (None, 'left', 'center', 'right'):
                    reject('Invalid table cell alignment')
            if kind == 'noteColumns' and (
                len(children) not in (2, 3)
                or any(not isinstance(child, dict) or child.get('type') != 'noteColumn' for child in children)
            ):
                reject('A note layout needs two or three columns')
            if kind == 'noteColumn' and (
                parent_type != 'noteColumns' or not children
                or any(not isinstance(child, dict) or child.get('type') not in NOTE_COLUMN_BLOCKS for child in children)
            ):
                reject('Each note column needs block content')
            marks=node.get('marks',[])
            if not isinstance(marks,list) or len(marks)>100: reject('Invalid document marks')
            for mark in marks:
                if not isinstance(mark,dict) or not isinstance(mark.get('type'),str): reject('Invalid document mark')
                if mark['type']=='link':
                    href=mark.get('attrs',{}).get('href') if isinstance(mark.get('attrs',{}),dict) else None
                    if not isinstance(href,str) or re.search(r'[\x00-\x1f]',href):
                        reject('Invalid document link')
                    if not (re.match(r'^(https?://|mailto:|workspace:note/)',href,re.I)
                            or re.fullmatch(r'workspace://(?:task|note)/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',href,re.I)):
                        reject('Invalid document link')
            stack.extend((child,depth+1,kind) for child in children)
    if not refs <= set(manifest):
        reject('Every note asset must be included in the manifest')
    # Validate the parent graph in linear time, including very deep libraries.
    finished=set()
    for ident in by_id:
        chain=set(); parent=ident
        while parent is not None and parent not in finished:
            if parent in chain or parent not in by_id:
                reject('Invalid note hierarchy')
            chain.add(parent); parent=by_id[parent]['parentId']
        finished.update(chain)
    for note in notes:
        if note.get('kind')=='folder':
            if note['pinned'] or note['content'] != {'type':'doc','content':[{'type':'paragraph'}]}:
                reject('Folders cannot contain text or be pinned')
            if note['parentId'] and by_id[note['parentId']].get('kind') != 'folder':
                reject('Folders can only have folder parents')
        if note['deletedAt'] is None and note['parentId'] and by_id[note['parentId']]['deletedAt'] is not None:
            reject('Active notes cannot have deleted parents')
    return by_id, manifest


STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshots (user TEXT PRIMARY KEY, revision INTEGER NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS history (user TEXT NOT NULL, revision INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(user,revision));
CREATE TABLE IF NOT EXISTS mutations (user TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(user,id));
CREATE TABLE IF NOT EXISTS assets (user TEXT NOT NULL, id TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, offset INTEGER NOT NULL, complete INTEGER NOT NULL, PRIMARY KEY(user,id));
CREATE TABLE IF NOT EXISTS chunks (user TEXT NOT NULL, asset TEXT NOT NULL, offset INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(user,asset,offset));
CREATE TABLE IF NOT EXISTS task_snapshots (user TEXT PRIMARY KEY, revision INTEGER NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS task_history (user TEXT NOT NULL, revision INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(user,revision));
CREATE TABLE IF NOT EXISTS task_mutations (user TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(user,id));
"""

MIGRATION_MARKER = 'first_start_import_server_id'


def _schema_objects(db):
    # Include SQL definitions, indexes, and object types. Reject triggers,
    # views, virtual tables or altered constraints before inspecting any rows.
    return db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()


def _has_sidecars(path):
    return any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def import_database(data, source):
    """One-time, offline import. Never merge into or overwrite another store."""
    target = data / 'notes-sync.sqlite3'
    if os.path.lexists(target):
        # The marker is committed in the staged DB before publication, so a
        # restart after publishing needs neither the switch nor the source file.
        if target.is_file() and not target.is_symlink():
            with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                installed = db.execute(
                    "SELECT 1 FROM metadata a JOIN metadata b ON a.value=b.value "
                    "WHERE a.key=? AND b.key='server_id'", (MIGRATION_MARKER,)
                ).fetchone()
                if installed:
                    return False
        raise ValueError('Import requires a new installation. Existing Workspace data was kept.')
    if _has_sidecars(target):
        raise ValueError('Existing Workspace database sidecars were found. Import stopped.')
    if _has_sidecars(source):
        raise ValueError('Use an offline SQLite backup without WAL, SHM or journal sidecars.')
    # Keep staging on the same filesystem as the destination. Writes happen
    # only inside this private directory until an atomic, non-replacing link.
    with tempfile.TemporaryDirectory(prefix='.workspace-import-', dir=data) as temporary:
        staged = Path(temporary) / 'staged.sqlite3'
        fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as input_file, staged.open('xb') as output_file:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError('The migration source must be a regular SQLite file.')
            shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
            after = os.fstat(fd)
            if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
                    or _has_sidecars(source)):
                raise ValueError('The migration file changed during import. Export an offline backup.')
        with closing(sqlite3.connect(':memory:')) as expected, closing(sqlite3.connect(staged)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            expected.executescript(STORE_SCHEMA)
            if _schema_objects(db) != _schema_objects(expected):
                raise ValueError('The backup does not have the complete Workspace database schema.')
            row = db.execute("SELECT value FROM metadata WHERE key='server_id'").fetchone()
            if not row or not isinstance(row[0], str) or str(UUID(row[0])) != row[0]:
                raise ValueError('The Workspace backup has no valid server identity.')
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('The Workspace backup failed its SQLite integrity check.')
            if db.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                raise ValueError('Could not finalize the staged SQLite backup.')
            db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (MIGRATION_MARKER, row[0]))
            db.commit()
        with staged.open('rb') as complete:
            os.fsync(complete.fileno())
        os.link(staged, target)
        _sync_directory(data)
    return True


class Store:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(STORE_SCHEMA)
            db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)',('server_id',str(uuid4())))
            self.server_id=db.execute('SELECT value FROM metadata WHERE key=?',('server_id',)).fetchone()[0]

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def identity(self,user):
        return dict(protocol='workspace-notes-sync', version=1, user_id=user, server_id=self.server_id)

    def snapshot(self,db,user):
        row=db.execute('SELECT revision,data FROM snapshots WHERE user=?',(user,)).fetchone()
        content=json.loads(zlib.decompress(row['data'])) if row else dict(notes=[],assets=[])
        return dict(self.identity(user),portable_file_links=True,revision=row['revision'] if row else 0,**content)

    def execute(self, user, action, fields):
        user_id(user)
        if action in ('tasks_read', 'tasks_write', 'people_read', 'people_write', 'time_read', 'time_write'):
            return self.execute_tasks(user, action, fields)
        if action == 'revisions':
            if fields: reject('Unexpected fields')
            with self.connect() as db:
                row = db.execute('SELECT (SELECT revision FROM snapshots WHERE user=?), '
                                 '(SELECT revision FROM task_snapshots WHERE user=?)', (user,user)).fetchone()
                return dict(self.identity(user), notes=row[0] or 0, tasks=row[1] or 0)
        if action in ('ping','read'):
            if fields: reject('Unexpected fields')
            if action=='ping': return self.identity(user)
            with self.connect() as db:
                db.execute('BEGIN')
                return self.snapshot(db,user)
        if action == 'asset_put': return self.put_asset(user,fields)
        if action == 'asset_get': return self.get_asset(user,fields)
        if action != 'write': reject('Unknown action')
        if set(fields) != {'mutation_id','expected_revision','notes','assets'}:
            reject('Unexpected or missing snapshot fields')
        mutation=uuid(fields['mutation_id']); revision=integer(fields['expected_revision'])
        notes,manifest=validate_snapshot(fields['notes'],fields['assets'])
        digest=hashlib.sha256(canonical(fields)).hexdigest()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous=db.execute('SELECT digest,revision FROM mutations WHERE user=? AND id=?',(user,mutation)).fetchone()
            if previous:
                if previous['digest'] != digest:
                    raise ApiError(409,'mutation_reused','Mutation ID was used for different content')
                return dict(revision=previous['revision'],duplicate=True)
            current=self.snapshot(db,user)
            if current['revision'] != revision:
                raise ApiError(409,'conflict','Notes changed; read and merge before retrying',current=current)
            if not {n['id'] for n in current['notes']} <= set(notes):
                reject('Preserve removed notes as tombstones')
            if not {a['id'] for a in current['assets']} <= set(manifest):
                reject('Preserve prior assets for recovery')
            for ident,item in manifest.items():
                stored=db.execute('SELECT sha256,size,complete FROM assets WHERE user=? AND id=?',(user,ident)).fetchone()
                if not stored or not stored['complete'] or stored['sha256'] != item['sha256'] or stored['size'] != item['size']:
                    reject('Upload and verify every asset before publishing notes')
            if db.execute('SELECT count(*) FROM mutations WHERE user=?',(user,)).fetchone()[0] >= 1000000:
                raise ApiError(409,'limit_reached','Mutation history capacity reached; contact the server administrator')
            data=zlib.compress(canonical(dict(notes=fields['notes'],assets=fields['assets'])))
            old=db.execute('SELECT revision,data FROM snapshots WHERE user=?',(user,)).fetchone()
            if old:
                db.execute('INSERT INTO history VALUES (?,?,?)',(user,old['revision'],old['data']))
                db.execute('DELETE FROM history WHERE user=? AND revision NOT IN (SELECT revision FROM history WHERE user=? ORDER BY revision DESC LIMIT 30)',(user,user))
            db.execute('INSERT INTO snapshots VALUES (?,?,?) ON CONFLICT(user) DO UPDATE SET revision=excluded.revision,data=excluded.data',(user,revision+1,data))
            db.execute('INSERT INTO mutations VALUES (?,?,?,?)',(user,mutation,digest,revision+1))
            return dict(revision=revision+1,duplicate=False)

    def task_snapshot(self, db, user, area="tasks"):
        owner = user if area == "tasks" else area + ":" + user
        kinds = TASK_COLLECTIONS if area == "tasks" else PERSONAL_FIELDS[area]
        row = db.execute('SELECT revision,data FROM task_snapshots WHERE user=?', (owner,)).fetchone()
        records = json.loads(zlib.decompress(row['data'])) if row else {kind: [] for kind in kinds}
        return dict(self.identity(user), task_version=1, project_hierarchy=True, task_planning=True, task_time_blocks=True, task_metadata=True, portable_file_links=True,
                    revision=row['revision'] if row else 0, records=records)

    def execute_tasks(self, user, action, fields):
        area = action.split('_')[0]
        owner = user if area == 'tasks' else area + ':' + user
        if action.endswith('_read'):
            if fields:
                reject('Unexpected Tasks request fields')
            with self.connect() as db:
                return self.task_snapshot(db, user, area)
        if set(fields) != {'mutation_id', 'expected_revision', 'records'}:
            reject('Invalid Tasks write fields')
        mutation, revision = uuid(fields['mutation_id']), integer(fields['expected_revision'])
        records = fields['records']
        data = validate_tasks(records) if area == "tasks" else validate_personal(area, records)
        digest = hashlib.sha256(canonical(fields)).hexdigest()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT digest,revision FROM task_mutations WHERE user=? AND id=?', (owner, mutation)).fetchone()
            if previous:
                if previous['digest'] != digest:
                    raise ApiError(409, 'mutation_reused', 'Mutation ID was used for different content')
                return dict(revision=previous['revision'], duplicate=True)
            current = self.task_snapshot(db, user, area)
            if current['revision'] != revision:
                raise ApiError(409, 'conflict', 'Tasks changed; read and merge before retrying', current=current)
            # Old desktop clients POST the four original collections only.
            # Preserve the new metadata atomically after checking the original
            # mutation digest, so interrupted legacy writes remain idempotent.
            if area == 'tasks' and 'taskLinks' in current['records'] and 'taskLinks' not in records:
                records = {**records, **{key: current['records'][key] for key in TASK_METADATA}}
                data = validate_tasks(records)
            for kind in current['records']:
                if not {row['id'] for row in current['records'][kind]} <= {row['id'] for row in records[kind]}:
                    reject('Preserve prior Tasks records as tombstones')
            if db.execute('SELECT count(*) FROM task_mutations WHERE user=?', (owner,)).fetchone()[0] >= 1000000:
                raise ApiError(409, 'limit_reached', 'Tasks mutation history capacity reached')
            db.execute('INSERT INTO task_history SELECT user,revision,data FROM task_snapshots WHERE user=?', (owner,))
            db.execute('DELETE FROM task_history WHERE user=? AND revision NOT IN (SELECT revision FROM task_history WHERE user=? ORDER BY revision DESC LIMIT 30)', (owner, owner))
            db.execute('INSERT INTO task_snapshots VALUES (?,?,?) ON CONFLICT(user) DO UPDATE SET revision=excluded.revision,data=excluded.data', (owner, revision + 1, zlib.compress(data)))
            db.execute('INSERT INTO task_mutations VALUES (?,?,?,?)', (owner, mutation, digest, revision + 1))
            return dict(revision=revision + 1, duplicate=False)

    def put_asset(self,user,fields):
        if set(fields) != {'asset_id','sha256','size','offset','data'}: reject('Invalid asset upload fields')
        ident=asset_id(fields['asset_id']); digest=digest_value(fields['sha256'])
        size=integer(fields['size'],MAX_ASSET); offset=integer(fields['offset'],MAX_ASSET)
        if not isinstance(fields['data'],str) or len(fields['data'])>((CHUNK+2)//3)*4: reject('Asset chunk exceeds 256 KiB')
        try: data=base64.b64decode(fields['data'],validate=True)
        except (ValueError,binascii.Error): reject('Invalid asset chunk encoding')
        if len(data)>CHUNK or offset+len(data)>size or (not data and size!=0): reject('Invalid asset chunk length')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM assets WHERE user=? AND id=?',(user,ident)).fetchone()
            if row is None:
                if offset != 0: reject('Begin an asset upload at offset zero')
                total,count=db.execute('SELECT coalesce(sum(size),0),count(*) FROM assets WHERE user=?',(user,)).fetchone()
                if count>=5000 or total+size>MAX_TOTAL:
                    raise ApiError(409,'limit_reached','Asset storage quota reached')
                db.execute('INSERT INTO assets VALUES (?,?,?,?,0,0)',(user,ident,digest,size))
                expected=0
            else:
                if row['sha256'] != digest or row['size'] != size:
                    raise ApiError(409,'asset_conflict','Asset IDs are immutable')
                expected=row['offset']
                if offset<expected or row['complete']:
                    existing=db.execute('SELECT data FROM chunks WHERE user=? AND asset=? AND offset=?',(user,ident,offset)).fetchone()
                    if not existing or bytes(existing['data'])!=data:
                        raise ApiError(409,'asset_conflict','Retried chunk differs from stored bytes')
                    return dict(offset=expected,complete=bool(row['complete']))
            if offset!=expected: reject('Asset chunks must be uploaded in order')
            db.execute('INSERT INTO chunks VALUES (?,?,?,?)',(user,ident,offset,data))
            next_offset=offset+len(data); complete=next_offset==size
            if complete:
                hasher=hashlib.sha256()
                for chunk in db.execute('SELECT data FROM chunks WHERE user=? AND asset=? ORDER BY offset',(user,ident)):
                    hasher.update(chunk['data'])
                if hasher.hexdigest()!=digest: reject('Asset checksum does not match')
            db.execute('UPDATE assets SET offset=?,complete=? WHERE user=? AND id=?',(next_offset,int(complete),user,ident))
            return dict(offset=next_offset,complete=complete)

    def get_asset(self,user,fields):
        if set(fields) != {'asset_id','offset'}: reject('Invalid asset read fields')
        ident=asset_id(fields['asset_id']); offset=integer(fields['offset'],MAX_ASSET)
        with self.connect() as db:
            db.execute('BEGIN')
            row=db.execute('SELECT * FROM assets WHERE user=? AND id=? AND complete=1',(user,ident)).fetchone()
            if not row: raise ApiError(404,'not_found','Asset is not available')
            chunk=db.execute('SELECT data FROM chunks WHERE user=? AND asset=? AND offset=?',(user,ident,offset)).fetchone()
            if not chunk: reject('Use a returned next_offset to read the next chunk')
            data=bytes(chunk['data']); next_offset=offset+len(data)
            return dict(asset_id=ident,sha256=row['sha256'],size=row['size'],offset=offset,data=base64.b64encode(data).decode(),next_offset=next_offset,complete=next_offset==row['size'])

    @contextmanager
    def browser_asset(self, user, ident):
        asset_id(ident)
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT size FROM assets WHERE user=? AND id=? AND complete=1', (user, ident)).fetchone()
            if not row or not references_asset(self.snapshot(db, user)['notes'], ident):
                raise ApiError(404, 'not_found', 'Attachment is not available')
            prefix = b''.join(chunk['prefix'] for chunk in db.execute(
                'SELECT substr(data,1,12) AS prefix FROM chunks WHERE user=? AND asset=? AND offset<12 ORDER BY offset',
                (user, ident),
            ))
            chunks = db.execute('SELECT data FROM chunks WHERE user=? AND asset=? ORDER BY offset', (user, ident))
            mime = raster_mime(ident.rsplit('.', 1)[1], prefix)
            yield row['size'], mime, (chunk['data'] for chunk in chunks)


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass  # No identities, content, paths or credentials in access logs.

    def response_headers(self, status, length, mime, disposition=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header('Connection', 'close')
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(length))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'")
        if disposition:
            self.send_header('Content-Disposition', disposition)
        self.end_headers()

    def respond(self, status, body, mime='application/json; charset=utf-8'):
        encoded = json.dumps(body, ensure_ascii=False).encode() if not isinstance(body, bytes) else body
        self.response_headers(status, len(encoded), mime)
        self.wfile.write(encoded)

    def respond_asset(self, user, ident):
        with self.server.store.browser_asset(user, ident) as (size, mime, chunks):
            self.response_headers(200, size, mime or 'application/octet-stream', None if mime else 'attachment')
            for chunk in chunks:
                self.wfile.write(chunk)

    def body(self):
        if self.headers.get('Transfer-Encoding') or self.headers.get_content_type() != 'application/json':
            reject('Send a JSON request with Content-Length')
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1:
            reject('One Content-Length is required')
        try:
            length = int(lengths[0])
        except ValueError:
            reject('Invalid Content-Length')
        if not 0 < length <= MAX_BODY:
            raise ApiError(413, 'too_large', 'Request exceeds size limit')
        try:
            result = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            reject('Invalid JSON')
        if not isinstance(result, dict):
            reject('Expected a JSON object')
        return result

    def ingress_user(self):
        if self.server.local:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                raise ApiError(403, 'forbidden', 'Loopback only')
            # Reject foreign Host headers to prevent browser DNS rebinding.
            if self.headers.get('Host') not in {f'localhost:{self.server.server_port}', f'127.0.0.1:{self.server.server_port}'}:
                raise ApiError(403, 'forbidden', 'Invalid local host')
            return 'local-test'
        if self.client_address[0] != '172.30.32.2':
            raise ApiError(403, 'forbidden', 'Use Home Assistant ingress')
        return user_id(self.headers.get('X-Remote-User-Id'))

    def check_browser_request(self, method):
        # Ingress can rewrite Host and omit browser metadata. Browsers cannot
        # spoof this header, and cross-origin JSON writes also require a CORS
        # preflight, which the service never grants.
        fetch_site = self.headers.get('Sec-Fetch-Site')
        allowed = ('same-origin', 'none') if method == 'GET' else ('same-origin',)
        if fetch_site is not None and fetch_site not in allowed:
            raise ApiError(403, 'forbidden', 'Open Workspace within Home Assistant')

    def handle_request(self, method):
        try:
            path = urlsplit(self.path).path
            if path == '/bridge':
                if method != 'POST':
                    raise ApiError(405, 'method_not_allowed', 'Use POST')
                supplied = self.headers.get('Authorization', '')
                if not self.server.bridge_token or not hmac.compare_digest(supplied.encode('utf-8'), ('Bearer ' + self.server.bridge_token).encode('utf-8')):
                    raise ApiError(401, 'unauthorized', 'Bridge authentication required')
                fields = self.body()
                user, action = fields.pop('user_id', None), fields.pop('action', None)
                result = self.server.store.execute(user, action, fields)
            else:
                user = self.ingress_user()
                if path.startswith('/api/'):
                    self.check_browser_request(method)
                if method == 'GET' and path in BROWSER_READS:
                    result = self.server.store.execute(user, BROWSER_READS[path], {})
                elif method == 'POST' and path in BROWSER_WRITES:
                    if self.headers.get('X-Workspace-Notes') != '1':
                        raise ApiError(403, 'forbidden', 'Workspace request header required')
                    if (self.headers.get('X-Workspace-User') != user
                            or self.headers.get('X-Workspace-Server') != self.server.store.server_id):
                        raise ApiError(403, 'identity_changed', 'Reopen Workspace to confirm the Home Assistant account and server')
                    result = self.server.store.execute(user, BROWSER_WRITES[path], self.body())
                elif method == 'GET' and path.startswith('/api/asset/'):
                    self.respond_asset(user, path.removeprefix('/api/asset/'))
                    return
                else:
                    web_path = '/index.html' if path == '/' else path
                    if method != 'GET' or web_path not in WEB_FILES:
                        raise ApiError(404, 'not_found', 'Unknown endpoint')
                    file = Path(__file__).parent / 'web' / web_path[1:]
                    if not file.is_file():
                        raise ApiError(404, 'not_found', 'Unknown endpoint')
                    self.respond(200, file.read_bytes(), WEB_FILES[web_path])
                    return
            self.respond(200, result)
        except ApiError as error:
            self.close_connection = True
            self.respond(error.status, error.payload)
        except (TimeoutError, ConnectionError):
            self.close_connection = True
        except Exception:
            self.close_connection = True
            self.respond(500, dict(error='server_error', message='Workspace could not complete the request'))

    def do_GET(self):
        self.handle_request('GET')

    def do_POST(self):
        self.handle_request('POST')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--local', action='store_true')
    parser.add_argument('--port', type=int, default=8099)
    parser.add_argument('--data-dir', default='/data')
    args = parser.parse_args()
    os.umask(0o077)
    data = Path(args.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    options = {} if args.local else json.loads((data / 'options.json').read_text())
    token = options.get('bridge_token', '')
    if not args.local and not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
        raise SystemExit('Configure bridge_token with 32–128 URL-safe characters before starting')
    server = BoundedHTTPServer(('127.0.0.1' if args.local else '0.0.0.0', args.port), Handler)
    server.daemon_threads = True
    server.local = args.local
    server.bridge_token = token
    if options.get('import_existing_database') is True:
        try:
            if import_database(data.resolve(), Path('/config/workspace-migration.sqlite3')):
                print('Workspace database migration completed. Verify the library and turn off import_existing_database.', flush=True)
        except (ValueError, OSError, sqlite3.Error) as error:
            raise SystemExit(f'Workspace database migration stopped: {error}') from error
    server.store = Store(data / 'notes-sync.sqlite3')
    print('Workspace notes sync started', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
