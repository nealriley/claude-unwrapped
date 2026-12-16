"""Read-only queries over the context store, shared by the JSON API and the MCP tools. Every row cites its origin."""
import re

WORD = re.compile(r"[\w][\w'\-]*", re.U)
MAX_TEXT = 4000


def _fts(query):
    words = WORD.findall(query or '')
    return ' '.join('"' + word.replace('"', '""') + '"' for word in words[:12])


def _limit(value, default, ceiling):
    try:
        return max(1, min(int(value), ceiling))
    except (TypeError, ValueError):
        return default


def _offset(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _filters(args, alias='s'):
    where, params = [], []
    for field in ('source', 'project'):
        if args.get(field):
            where.append(f'{alias}.{field}=?'); params.append(args[field])
    if args.get('since'):
        where.append(f'{alias}.ended_at>=?'); params.append(args['since'])
    if args.get('until'):
        where.append(f'{alias}.started_at<=?'); params.append(args['until'])
    return where, params


def _citation(row):
    return {'session_id': row['session_id'], 'timestamp': row['ts'], 'source': row['source'],
            'source_path': row['source_path'], 'byte_offset': row['byte_offset']}


def search_sessions(db, args):
    """Full-text search over message text, best match per session first."""
    limit, offset = _limit(args.get('limit'), 10, 20), _offset(args.get('offset'))
    where, params = _filters(args)
    query = _fts(args.get('query'))
    if query:
        sql = f"""SELECT m.session_id, m.ts, m.role, m.source_path, m.byte_offset, s.source, s.title, s.project, s.kind,
                         snippet(messages_fts, 0, '[', ']', ' … ', 24) AS snippet, bm25(messages_fts) AS rank
                  FROM messages_fts JOIN messages m ON m.id=messages_fts.rowid JOIN sessions s ON s.id=m.session_id
                  WHERE messages_fts MATCH ? {''.join(' AND ' + w for w in where)}
                  ORDER BY rank LIMIT 400"""
        rows = db.execute(sql, [query, *params]).fetchall()
        seen, hits = set(), []
        for row in rows:
            if row['session_id'] not in seen:
                seen.add(row['session_id'])
                hits.append(row)
        page = hits[offset:offset + limit]
        results = [{'session_id': r['session_id'], 'title': r['title'], 'kind': r['kind'], 'project': r['project'],
                    'role': r['role'], 'snippet': r['snippet'], 'citation': _citation(r)} for r in page]
        more = offset + limit < len(hits)
    else:
        sql = f"""SELECT s.id AS session_id, s.title, s.kind, s.source, s.project, s.started_at, s.ended_at,
                         (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS messages
                  FROM sessions s {('WHERE ' + ' AND '.join(where)) if where else ''}
                  ORDER BY s.ended_at DESC LIMIT ? OFFSET ?"""
        rows = db.execute(sql, [*params, limit + 1, offset]).fetchall()
        results = [dict(r) for r in rows[:limit]]
        more = len(rows) > limit
    return {'results': results, 'next_offset': offset + limit if more else None}


def get_session(db, args):
    session = db.execute('SELECT * FROM sessions WHERE id=?', (args.get('session_id'),)).fetchone()
    if not session:
        raise LookupError('No session with that ID')
    limit, offset = _limit(args.get('limit'), 30, 100), _offset(args.get('offset'))
    rows = db.execute("""SELECT m.*, s.source FROM messages m JOIN sessions s ON s.id=m.session_id
                         WHERE m.session_id=? ORDER BY m.ts, m.id LIMIT ? OFFSET ?""",
                      (session['id'], limit + 1, offset)).fetchall()
    tools = db.execute("""SELECT name, COUNT(*) AS calls FROM tool_calls WHERE session_id=? GROUP BY name ORDER BY calls DESC""",
                       (session['id'],)).fetchall()
    files = db.execute("""SELECT target, COUNT(*) AS touches FROM tool_calls WHERE session_id=? AND target_kind='file'
                          GROUP BY target ORDER BY touches DESC LIMIT 25""", (session['id'],)).fetchall()
    return {
        'session': dict(session),
        'messages': [{'role': r['role'], 'timestamp': r['ts'],
                      'text': r['text'][:MAX_TEXT] + (' … [truncated]' if len(r['text']) > MAX_TEXT else ''),
                      'citation': _citation(r)} for r in rows[:limit]],
        'tools': [dict(r) for r in tools], 'files': [dict(r) for r in files],
        'next_offset': offset + limit if len(rows) > limit else None,
    }


def list_projects(db, args):
    where, params = _filters(args)
    rows = db.execute(f"""SELECT COALESCE(s.project, '(Desktop chat)') AS project, COUNT(*) AS sessions,
                                 MIN(s.started_at) AS first, MAX(s.ended_at) AS last, GROUP_CONCAT(DISTINCT s.source) AS sources
                          FROM sessions s {('WHERE ' + ' AND '.join(where)) if where else ''}
                          GROUP BY 1 ORDER BY last DESC""", params).fetchall()
    return {'projects': [dict(r) for r in rows]}


def project_timeline(db, args):
    project = args.get('project')
    if not project:
        raise ValueError('project is required')
    limit, offset = _limit(args.get('limit'), 25, 100), _offset(args.get('offset'))
    clause, params = ('s.project IS NULL', []) if project == '(Desktop chat)' else ('s.project=?', [project])
    rows = db.execute(f"""SELECT s.id AS session_id, s.title, s.kind, s.started_at, s.ended_at, s.model,
                                 (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS messages,
                                 (SELECT COUNT(*) FROM tool_calls t WHERE t.session_id=s.id) AS tool_calls,
                                 (SELECT COUNT(DISTINCT target) FROM tool_calls t WHERE t.session_id=s.id AND target_kind='file') AS files
                          FROM sessions s WHERE {clause} ORDER BY s.started_at LIMIT ? OFFSET ?""",
                      [*params, limit + 1, offset]).fetchall()
    return {'project': project, 'sessions': [dict(r) for r in rows[:limit]],
            'next_offset': offset + limit if len(rows) > limit else None}


def search_vocabulary(db, args):
    """How often a word or phrase appears in your messages and Claude's, with first and last use."""
    query = _fts(args.get('word'))
    if not query:
        raise ValueError('word is required')
    rows = db.execute("""SELECT m.role, COUNT(*) AS messages, COUNT(DISTINCT m.session_id) AS sessions,
                                MIN(m.ts) AS first, MAX(m.ts) AS last
                         FROM messages_fts JOIN messages m ON m.id=messages_fts.rowid
                         WHERE messages_fts MATCH ? GROUP BY m.role""", (query,)).fetchall()
    top = db.execute("""SELECT m.session_id, s.title, COUNT(*) AS messages FROM messages_fts
                        JOIN messages m ON m.id=messages_fts.rowid JOIN sessions s ON s.id=m.session_id
                        WHERE messages_fts MATCH ? GROUP BY m.session_id ORDER BY messages DESC LIMIT 10""", (query,)).fetchall()
    totals = {r['role']: r['n'] for r in db.execute('SELECT role, COUNT(*) AS n FROM messages GROUP BY role')}
    by_role = {r['role']: {**dict(r), 'of_messages': totals.get(r['role'], 0)} for r in rows}
    return {'word': args.get('word'), 'you': by_role.get('user'), 'claude': by_role.get('assistant'),
            'top_sessions': [dict(r) for r in top]}


def find_urls(db, args):
    limit, offset = _limit(args.get('limit'), 20, 50), _offset(args.get('offset'))
    where, params = [], []
    if args.get('query'):
        where.append('(u.url LIKE ? OR u.title LIKE ?)'); params += ['%' + args['query'] + '%'] * 2
    if args.get('kind') in ('search', 'fetch'):
        where.append('u.kind=?'); params.append(args['kind'])
    rows = db.execute(f"""SELECT u.url, MAX(u.title) AS title, GROUP_CONCAT(DISTINCT u.kind) AS kinds,
                                 MIN(u.observed) AS first_observed, COUNT(DISTINCT u.session_id) AS sessions,
                                 MIN(u.session_id) AS example_session_id
                          FROM urls u {('WHERE ' + ' AND '.join(where)) if where else ''}
                          GROUP BY u.url ORDER BY first_observed DESC LIMIT ? OFFSET ?""",
                      [*params, limit + 1, offset]).fetchall()
    return {'urls': [dict(r) for r in rows[:limit]], 'next_offset': offset + limit if len(rows) > limit else None}


TOOLS = {
    'search_sessions': (search_sessions, 'Search your Claude sessions (Code, Desktop Code, Cowork and exported chats). '
                        'Without a query, lists sessions newest first. Results cite session, timestamp and source file.', {
        'query': {'type': 'string', 'description': 'Words to find in message text'},
        'source': {'type': 'string', 'enum': ['code', 'desktop-code', 'cowork', 'export']},
        'project': {'type': 'string', 'description': 'Exact project folder, as list_projects gives it'},
        'since': {'type': 'string', 'description': 'ISO date or time'}, 'until': {'type': 'string'},
        'limit': {'type': 'integer', 'maximum': 20}, 'offset': {'type': 'integer'}}, []),
    'get_session': (get_session, 'Read one session: its messages in order, tools used and files touched.', {
        'session_id': {'type': 'string'}, 'limit': {'type': 'integer', 'maximum': 100}, 'offset': {'type': 'integer'}},
        ['session_id']),
    'list_projects': (list_projects, 'List the projects (working folders) you have used Claude in, with session counts and dates.', {
        'source': {'type': 'string', 'enum': ['code', 'desktop-code', 'cowork', 'export']},
        'since': {'type': 'string'}}, []),
    'project_timeline': (project_timeline, 'Sessions in one project in time order, with message, tool and file counts.', {
        'project': {'type': 'string'}, 'limit': {'type': 'integer', 'maximum': 100}, 'offset': {'type': 'integer'}},
        ['project']),
    'search_vocabulary': (search_vocabulary, 'How often you and Claude used a word or phrase, when first and last, and where most.', {
        'word': {'type': 'string'}}, ['word']),
    'find_urls': (find_urls, 'Web pages that appeared in your sessions through searches and fetches, newest first.', {
        'query': {'type': 'string', 'description': 'Text in the URL or title'},
        'kind': {'type': 'string', 'enum': ['search', 'fetch']},
        'limit': {'type': 'integer', 'maximum': 50}, 'offset': {'type': 'integer'}}, []),
}
