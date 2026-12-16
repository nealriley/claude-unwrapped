"""The local context layer: one SQLite store fed by Claude Code, Desktop Code, Cowork and export adapters.

Messages are append-only and keyed by their source UUID, so re-reading a transcript never duplicates or rewrites them.
Each transcript has a byte cursor, so rolling capture reads only what was appended since the last run.
"""
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
HOME = Path.home()
CODE_ROOT = HOME / '.claude' / 'projects'
DESKTOP_ROOT = HOME / 'Library' / 'Application Support' / 'Claude'
DEFAULT_EXCLUDES = ['/private/var/folders/*', '/var/folders/*', '/tmp/*', '/private/tmp/*']
KIND = {'code': 'Claude Code', 'desktop-code': 'Desktop Code', 'cowork': 'Cowork'}
FILE_TOOLS = {'Read', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit'}

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL, title TEXT, title_source TEXT,
  project TEXT, path TEXT, started_at TEXT, ended_at TEXT, model TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, uuid TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL, role TEXT NOT NULL,
  ts TEXT NOT NULL, text TEXT NOT NULL, source_path TEXT NOT NULL, byte_offset INTEGER, sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, ts);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(text, content='messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TABLE IF NOT EXISTS tool_calls (
  tool_use_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, message_uuid TEXT, name TEXT NOT NULL,
  target_kind TEXT, target TEXT, ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_session ON tool_calls(session_id);
CREATE TABLE IF NOT EXISTS urls (
  url TEXT NOT NULL, kind TEXT NOT NULL, session_id TEXT NOT NULL, title TEXT, observed TEXT NOT NULL,
  PRIMARY KEY (url, kind, session_id)
);
CREATE TABLE IF NOT EXISTS cursors (path TEXT PRIMARY KEY, identity TEXT NOT NULL, offset INTEGER NOT NULL, updated_at TEXT NOT NULL);
"""

# Common credential shapes. Redaction runs before anything is stored.
SECRETS = [
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----', re.S),
    re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    re.compile(r'\bsk-(?:ant-)?[A-Za-z0-9_\-]{20,}'),
    re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}'),
    re.compile(r'\bxox[abposr]-[A-Za-z0-9\-]{10,}'),
    re.compile(r'\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}'),
    re.compile(r'(?i)\b((?:aws_secret_access_key|password|passwd|secret|api[_-]?key|token)\s*[=:]\s*)["\']?[^\s"\'`]{8,}'),
]
NOISE = re.compile(r'<(system-reminder|local-command-stdout|local-command-stderr|local-command-caveat)>.*?</\1>', re.S)
TAGS = re.compile(r'</?(?:command-name|command-message|command-args)>')


def redact(text):
    for pattern in SECRETS:
        text = pattern.sub(lambda m: (m.group(1) if pattern.groups else '') + '[redacted]', text)
    return text


def clean(text):
    return redact(TAGS.sub(' ', NOISE.sub('', text))).strip()


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def connect(db_path):
    db = sqlite3.connect(db_path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute('PRAGMA busy_timeout=30000')
    db.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    os.chmod(db_path, 0o600)
    return db


def load_config(workspace):
    path = Path(workspace) / 'context.json'
    config = {'exclude_projects': DEFAULT_EXCLUDES}
    if path.exists():
        config.update(json.loads(path.read_text()))
    return config


def save_config(workspace, config):
    path = Path(workspace) / 'context.json'
    path.write_text(json.dumps(config, indent=2) + '\n')
    path.chmod(0o600)


def excluded(project, config):
    return bool(project) and any(fnmatch.fnmatch(project, pattern) for pattern in config.get('exclude_projects', []))


# --- Discovery ---------------------------------------------------------------------------------------------------

def desktop_titles(desktop_root=DESKTOP_ROOT):
    """Map Claude Code session IDs to Desktop titles and source. Only title, cwd and IDs are read from metadata."""
    found = {}
    for folder, source in [('claude-code-sessions', 'desktop-code'), ('local-agent-mode-sessions', 'cowork')]:
        for path in (desktop_root / folder).rglob('local_*.json'):
            try:
                meta = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            cli = meta.get('cliSessionId')
            if isinstance(cli, str):
                found[cli] = {'source': source, 'title': meta.get('title') if isinstance(meta.get('title'), str) else None}
    return found


def transcripts(code_root=CODE_ROOT, desktop_root=DESKTOP_ROOT):
    """Yield (path, source) for every main-session transcript. Subagent transcripts are skipped for now."""
    for path in sorted(code_root.glob('*/*.jsonl')):
        yield path, 'code'
    cowork = desktop_root / 'local-agent-mode-sessions'
    for path in sorted(cowork.rglob('*.jsonl')):
        if '.claude' in path.parts and 'projects' in path.parts and 'subagents' not in path.parts:
            yield path, 'cowork'


# --- Claude Code JSONL adapter -----------------------------------------------------------------------------------

def _identity(stat):
    return f'{stat.st_dev}:{stat.st_ino}'


def _text_blocks(content):
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [block.get('text', '') for block in content if isinstance(block, dict) and block.get('type') == 'text']
    return []


def _target(name, tool_input):
    if not isinstance(tool_input, dict):
        return None, None
    if name in FILE_TOOLS:
        value = tool_input.get('file_path') or tool_input.get('notebook_path')
        return ('file', value) if isinstance(value, str) else (None, None)
    if name == 'WebFetch' and isinstance(tool_input.get('url'), str):
        return 'url', tool_input['url']
    if name == 'WebSearch' and isinstance(tool_input.get('query'), str):
        return 'query', tool_input['query'][:300]
    if name in ('Skill', 'Agent', 'Task'):
        value = tool_input.get('skill') or tool_input.get('subagent_type')
        return ('name', value) if isinstance(value, str) else (None, None)
    return None, None


def ingest_transcript(db, path, source='code', config=None, titles=None):
    """Read new complete lines from one transcript. Returns the number of new messages."""
    config = config or {}
    path = Path(path)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return 0
    key = str(path)
    row = db.execute('SELECT identity, offset FROM cursors WHERE path=?', (key,)).fetchone()
    offset = row['offset'] if row and row['identity'] == _identity(stat) and row['offset'] <= stat.st_size else 0
    if offset == stat.st_size and row:
        return 0
    added = 0
    session = {'id': path.stem, 'project': None, 'title': None, 'title_source': None, 'model': None, 'first': None, 'last': None}
    with open(path, 'rb') as handle:
        handle.seek(offset)
        data = handle.read()
    end = data.rfind(b'\n') + 1
    position = offset
    for raw in data[:end].splitlines(keepends=True):
        line_offset, position = position, position + len(raw)
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get('type')
        if isinstance(entry.get('sessionId'), str):
            session['id'] = entry['sessionId']
        if kind == 'custom-title' and isinstance(entry.get('customTitle'), str):
            session['title'], session['title_source'] = entry['customTitle'], 'custom'
        elif kind == 'ai-title' and isinstance(entry.get('aiTitle'), str) and session['title_source'] != 'custom':
            session['title'], session['title_source'] = entry['aiTitle'], 'ai'
        if kind not in ('user', 'assistant') or entry.get('isSidechain') or entry.get('isMeta') or entry.get('isCompactSummary'):
            continue
        if isinstance(entry.get('cwd'), str) and not session['project']:
            session['project'] = entry['cwd']
        if excluded(entry.get('cwd'), config):
            continue
        timestamp = entry.get('timestamp')
        message = entry.get('message') if isinstance(entry.get('message'), dict) else {}
        if not isinstance(timestamp, str):
            continue
        session['first'] = min(filter(None, [session['first'], timestamp]))
        session['last'] = max(filter(None, [session['last'], timestamp]))
        if kind == 'assistant' and isinstance(message.get('model'), str):
            session['model'] = message['model']
        content = message.get('content')
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'tool_use' and isinstance(block.get('id'), str) and isinstance(block.get('name'), str):
                target_kind, target = _target(block['name'], block.get('input'))
                db.execute('INSERT OR IGNORE INTO tool_calls VALUES (?,?,?,?,?,?,?)',
                           (block['id'], session['id'], entry.get('uuid'), block['name'], target_kind,
                            redact(target) if target else None, timestamp))
                if target_kind == 'url':
                    db.execute('INSERT OR IGNORE INTO urls VALUES (?,?,?,?,?)', (redact(target), 'fetch', session['id'], None, timestamp))
        result = entry.get('toolUseResult')
        if kind == 'user' and isinstance(result, dict) and isinstance(result.get('results'), list):
            for item in result['results']:
                for hit in item.get('content', []) if isinstance(item, dict) else []:
                    if isinstance(hit, dict) and isinstance(hit.get('url'), str):
                        title = ' '.join(str(hit.get('title') or '').split())[:260]
                        db.execute('INSERT OR IGNORE INTO urls VALUES (?,?,?,?,?)',
                                   (hit['url'], 'search', session['id'], title, timestamp))
        text = clean('\n'.join(_text_blocks(content)))
        if text and isinstance(entry.get('uuid'), str):
            cursor = db.execute('INSERT OR IGNORE INTO messages (uuid, session_id, role, ts, text, source_path, byte_offset, sha256) VALUES (?,?,?,?,?,?,?,?)',
                                (entry['uuid'], session['id'], kind, timestamp, text, key, line_offset,
                                 hashlib.sha256(text.encode()).hexdigest()))
            added += cursor.rowcount
    meta = (titles or {}).get(session['id'], {})
    source = meta.get('source', source)
    if not session['title'] and meta.get('title'):
        session['title'], session['title_source'] = meta['title'], 'desktop'
    _upsert_session(db, session, source, KIND.get(source, 'Claude Code'), key)
    db.execute('INSERT OR REPLACE INTO cursors VALUES (?,?,?,?)', (key, _identity(stat), offset + end, now()))
    db.commit()
    return added


def _upsert_session(db, session, source, kind, path):
    if not session['first'] and not db.execute('SELECT 1 FROM sessions WHERE id=?', (session['id'],)).fetchone():
        return
    db.execute("""
      INSERT INTO sessions (id, source, kind, title, title_source, project, path, started_at, ended_at, model)
      VALUES (?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(id) DO UPDATE SET
        source=excluded.source, kind=excluded.kind,
        title=CASE WHEN excluded.title IS NOT NULL AND (sessions.title_source IS NOT 'custom' OR excluded.title_source='custom')
                   THEN excluded.title ELSE sessions.title END,
        title_source=CASE WHEN excluded.title IS NOT NULL AND (sessions.title_source IS NOT 'custom' OR excluded.title_source='custom')
                   THEN excluded.title_source ELSE sessions.title_source END,
        project=COALESCE(sessions.project, excluded.project), path=excluded.path,
        started_at=MIN(COALESCE(sessions.started_at, excluded.started_at), COALESCE(excluded.started_at, sessions.started_at)),
        ended_at=MAX(COALESCE(sessions.ended_at, excluded.ended_at), COALESCE(excluded.ended_at, sessions.ended_at)),
        model=COALESCE(excluded.model, sessions.model)
    """, (session['id'], source, kind, session['title'], session['title_source'], session['project'], path,
          session['first'], session['last'], session['model']))


# --- Claude export adapter ---------------------------------------------------------------------------------------

def _load_module(name, file):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ingest_export(db, files):
    """Import Desktop Chat and Design conversations from official export ZIPs."""
    export = _load_module('claude_export', 'claude_export.py')
    conversations, designs, _ = export.load_export(files)
    added = 0
    for kind, items, key in [('Claude', conversations, 'chat_messages'), ('Claude Design', designs, 'messages')]:
        for item in items:
            session = {'id': item['uuid'], 'project': None, 'model': None, 'first': None, 'last': None,
                       'title': (item.get('name') or item.get('title') or '').strip() or None, 'title_source': 'export'}
            for index, message in enumerate(item.get(key, [])):
                role = message.get('sender') or message.get('role')
                timestamp = message.get('created_at') or item.get('created_at')
                text = clean(export.message_text(message) or '')
                if role not in ('assistant', 'human', 'user') or not text or not timestamp:
                    continue
                session['first'] = min(filter(None, [session['first'], timestamp]))
                session['last'] = max(filter(None, [session['last'], timestamp]))
                uuid = message.get('uuid') or f"{item['uuid']}:{index}"
                cursor = db.execute('INSERT OR IGNORE INTO messages (uuid, session_id, role, ts, text, source_path, byte_offset, sha256) VALUES (?,?,?,?,?,?,?,?)',
                                    (uuid, item['uuid'], 'assistant' if role == 'assistant' else 'user', timestamp, text,
                                     'export:' + ','.join(Path(f).name for f in files), None, hashlib.sha256(text.encode()).hexdigest()))
                added += cursor.rowcount
            _upsert_session(db, session, 'export', kind, None)
    search = _load_module('search_sources', 'search-sources.py')
    for thread in conversations:
        for message in thread.get('chat_messages', []):
            for block in message.get('content') if isinstance(message.get('content'), list) else []:
                if isinstance(block, dict) and block.get('type') == 'tool_result' and block.get('name', '').lower().replace('_', '') == 'websearch':
                    for result in block.get('content', []):
                        if isinstance(result, dict) and isinstance(result.get('url'), str):
                            timestamp = message.get('created_at') or thread.get('created_at')
                            title = ' '.join(str(result.get('title') or '').split())[:260]
                            db.execute('INSERT OR IGNORE INTO urls VALUES (?,?,?,?,?)', (result['url'], 'search', thread['uuid'], title, timestamp))
    db.execute("INSERT OR REPLACE INTO meta VALUES ('export_imported_at', ?)", (now(),))
    db.commit()
    return added


# --- Backfill ----------------------------------------------------------------------------------------------------

def survey(code_root=CODE_ROOT, desktop_root=DESKTOP_ROOT):
    """What a backfill would read, without reading transcript contents."""
    counts = {}
    for path, source in transcripts(code_root, desktop_root):
        entry = counts.setdefault(source, {'transcripts': 0, 'bytes': 0})
        entry['transcripts'] += 1
        entry['bytes'] += path.stat().st_size
    return counts


def backfill(db, config, code_root=CODE_ROOT, desktop_root=DESKTOP_ROOT, progress=None):
    titles = desktop_titles(desktop_root)
    added = 0
    for path, source in transcripts(code_root, desktop_root):
        added += ingest_transcript(db, path, source, config, titles)
        if progress:
            progress(path)
    db.execute("INSERT OR REPLACE INTO meta VALUES ('backfilled_at', ?)", (now(),))
    db.commit()
    return added


# --- Gallery materialisation --------------------------------------------------------------------------------------

def gallery_sessions(db, source=None, project=None, since=None):
    where, params = ['1=1'], []
    if source:
        where.append('s.source=?'); params.append(source)
    if project:
        where.append('s.project=?'); params.append(project)
    if since:
        where.append('m.ts>=?'); params.append(since)
    rows = db.execute(f"""SELECT s.id, s.title, s.kind, m.role, m.ts, m.text FROM messages m JOIN sessions s ON s.id=m.session_id
                          WHERE {' AND '.join(where)} ORDER BY s.id, m.ts, m.id""", params)
    sessions = {}
    for row in rows:
        entry = sessions.setdefault(row['id'], {'id': row['id'], 'title': row['title'] or 'Untitled session',
                                                'kind': row['kind'], 'turns': []})
        entry['turns'].append([row['role'] == 'assistant', row['ts'], row['text']])
    for entry in sessions.values():
        entry['date'] = entry['turns'][0][1][:10]
    return sorted(sessions.values(), key=lambda entry: entry['turns'][-1][1], reverse=True)


def gallery_search_results(db):
    search = _load_module('search_sources', 'search-sources.py')
    pages = {}
    for row in db.execute("SELECT url, title, observed FROM urls WHERE kind='search' ORDER BY observed"):
        url = search.normalize(row['url'])
        if url and url not in pages:
            pages[url] = {'id': hashlib.sha256(url.encode()).hexdigest()[:16], 'url': url, 'title': row['title'] or '',
                          'host': url.split('/')[2], 'observed': row['observed']}
    return list(pages.values())


def materialize(db, workspace, **filters):
    """Write the gallery's data files from the store, replacing them atomically."""
    data = Path(workspace) / 'data'
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    sessions = gallery_sessions(db, **filters)
    values = {
        'sessions.json': sessions,
        'search-results.json': gallery_search_results(db),
        'manifest.json': {'version': 1, 'imported_at': now(), 'source': 'context-store', 'filters': filters,
                          'sessions': len(sessions), 'messages': sum(len(s['turns']) for s in sessions)},
    }
    for name, value in values.items():
        temporary = data / (name + '.part')
        temporary.write_text(json.dumps(value, ensure_ascii=True, separators=(',', ':')))
        temporary.chmod(0o600)
        temporary.replace(data / name)
    return {'sessions': len(sessions), 'data': str(data)}


def stats(db):
    one = lambda sql: db.execute(sql).fetchone()[0]
    return {
        'sessions': one('SELECT COUNT(*) FROM sessions'),
        'messages': one('SELECT COUNT(*) FROM messages'),
        'tool_calls': one('SELECT COUNT(*) FROM tool_calls'),
        'urls': one('SELECT COUNT(DISTINCT url) FROM urls'),
        'by_source': {row[0]: row[1] for row in db.execute('SELECT source, COUNT(*) FROM sessions GROUP BY source')},
        'first': one('SELECT MIN(started_at) FROM sessions'), 'last': one('SELECT MAX(ended_at) FROM sessions'),
        'backfilled_at': (db.execute("SELECT value FROM meta WHERE key='backfilled_at'").fetchone() or [None])[0],
    }
