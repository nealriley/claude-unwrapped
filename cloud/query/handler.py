"""Read-only MCP tools behind AgentCore Gateway (IAM auth), answered by Athena over the raw NDJSON tables.

Rows are deduplicated by key in each query (latest push wins for sessions). User input only ever reaches Athena
as execution parameters, never as SQL text.
"""
import json
import os
import re
import time

import boto3

athena = boto3.client('athena')
WORD = re.compile(r"[\w][\w'\-]*", re.U)
MAX_TEXT = 4000

SESSIONS = """sessions AS (SELECT * FROM (SELECT s.*, row_number() OVER (PARTITION BY id ORDER BY pushed_at DESC) AS n
                                      FROM raw_sessions s) WHERE n = 1)"""
MESSAGES = """messages AS (SELECT * FROM (SELECT m.*, row_number() OVER (PARTITION BY uuid ORDER BY pushed_at) AS n
                                      FROM raw_messages m) WHERE n = 1)"""
TOOLS = """tool_calls AS (SELECT * FROM (SELECT t.*, row_number() OVER (PARTITION BY tool_use_id ORDER BY pushed_at) AS n
                                      FROM raw_tool_calls t) WHERE n = 1)"""


def literal(value):
    """Athena substitutes execution parameters as SQL literals, so strings are quoted and escaped here."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('Unsupported parameter')
    return str(value) if isinstance(value, int) else "'" + value.replace("'", "''") + "'"


def run(sql, params=()):
    started = athena.start_query_execution(
        QueryString=sql, WorkGroup=os.environ['WORKGROUP'],
        QueryExecutionContext={'Database': os.environ['DATABASE']},
        **({'ExecutionParameters': [literal(p) for p in params]} if params else {}))
    query_id = started['QueryExecutionId']
    delay = 0.2
    for _ in range(60):
        state = athena.get_query_execution(QueryExecutionId=query_id)['QueryExecution']['Status']
        if state['State'] == 'SUCCEEDED':
            break
        if state['State'] in ('FAILED', 'CANCELLED'):
            raise RuntimeError('Query failed: ' + state.get('StateChangeReason', 'unknown reason'))
        time.sleep(delay)
        delay = min(delay * 1.5, 1.0)
    else:
        athena.stop_query_execution(QueryExecutionId=query_id)
        raise TimeoutError('Query took too long')
    pages = athena.get_paginator('get_query_results').paginate(QueryExecutionId=query_id)
    rows, columns = [], None
    for page in pages:
        for row in page['ResultSet']['Rows']:
            values = [cell.get('VarCharValue') for cell in row['Data']]
            if columns is None:
                columns = values
            else:
                rows.append(dict(zip(columns, values)))
    return rows


def _limit(value, default, ceiling):
    return max(1, min(int(value), ceiling)) if isinstance(value, int) else default


def _offset(value):
    return max(0, value) if isinstance(value, int) else 0


def _words(text):
    return [w.lower() for w in WORD.findall(text or '')][:8]


def search_sessions(args):
    limit, offset = _limit(args.get('limit'), 10, 20), _offset(args.get('offset'))
    words = _words(args.get('query'))
    where, params = ['1=1'], []
    for field in ('source', 'project'):
        if isinstance(args.get(field), str):
            where.append(f's.{field} = ?'); params.append(args[field])
    if isinstance(args.get('since'), str):
        where.append('s.ended_at >= ?'); params.append(args['since'])
    if words:
        match = ' AND '.join(["strpos(lower(m.text), ?) > 0"] * len(words))
        sql = f"""WITH {SESSIONS}, {MESSAGES},
                  hits AS (SELECT m.session_id, m.ts, m.role, m.source_path, substr(m.text, 1, 300) AS snippet,
                                  row_number() OVER (PARTITION BY m.session_id ORDER BY m.ts DESC) AS k
                           FROM messages m WHERE {match})
                  SELECT h.session_id, s.title, s.kind, s.source, s.project, h.role, h.ts, h.source_path, h.snippet
                  FROM hits h JOIN sessions s ON s.id = h.session_id
                  WHERE h.k = 1 AND {' AND '.join(where)} ORDER BY h.ts DESC OFFSET {offset} LIMIT {limit + 1}"""
        rows = run(sql, [*words, *params])
        results = [{'session_id': r['session_id'], 'title': r['title'], 'kind': r['kind'], 'project': r['project'],
                    'role': r['role'], 'snippet': r['snippet'],
                    'citation': {'session_id': r['session_id'], 'timestamp': r['ts'], 'source': r['source'],
                                 'source_path': r['source_path']}} for r in rows[:limit]]
    else:
        sql = f"""WITH {SESSIONS} SELECT id AS session_id, title, kind, source, project, started_at, ended_at
                  FROM sessions s WHERE {' AND '.join(where)} ORDER BY ended_at DESC OFFSET {offset} LIMIT {limit + 1}"""
        rows = run(sql, params)
        results = rows[:limit]
    return {'results': results, 'next_offset': offset + limit if len(rows) > limit else None}


def get_session(args):
    session_id = args.get('session_id')
    if not isinstance(session_id, str):
        raise ValueError('session_id is required')
    limit, offset = _limit(args.get('limit'), 30, 100), _offset(args.get('offset'))
    session = run(f'WITH {SESSIONS} SELECT * FROM sessions WHERE id = ?', [session_id])
    if not session:
        raise LookupError('No session with that ID')
    messages = run(f"""WITH {MESSAGES} SELECT role, ts, text, source_path FROM messages WHERE session_id = ?
                       ORDER BY ts OFFSET {offset} LIMIT {limit + 1}""", [session_id])
    files = run(f"""WITH {TOOLS} SELECT target, count(*) AS touches FROM tool_calls
                    WHERE session_id = ? AND target_kind = 'file' GROUP BY target ORDER BY touches DESC LIMIT 25""", [session_id])
    tools = run(f"""WITH {TOOLS} SELECT name, count(*) AS calls FROM tool_calls WHERE session_id = ?
                    GROUP BY name ORDER BY calls DESC""", [session_id])
    info = {k: v for k, v in session[0].items() if k not in ('n', 'pushed_at')}
    return {'session': info, 'tools': tools, 'files': files,
            'messages': [{'role': m['role'], 'timestamp': m['ts'],
                          'text': m['text'][:MAX_TEXT] + (' … [truncated]' if len(m['text'] or '') > MAX_TEXT else ''),
                          'citation': {'session_id': session_id, 'timestamp': m['ts'], 'source': info.get('source'),
                                       'source_path': m['source_path']}} for m in messages[:limit]],
            'next_offset': offset + limit if len(messages) > limit else None}


def list_projects(args):
    where, params = ['1=1'], []
    if isinstance(args.get('source'), str):
        where.append('source = ?'); params.append(args['source'])
    if isinstance(args.get('since'), str):
        where.append('ended_at >= ?'); params.append(args['since'])
    return {'projects': run(f"""WITH {SESSIONS} SELECT coalesce(project, '(Desktop chat)') AS project, count(*) AS sessions,
                                min(started_at) AS first, max(ended_at) AS last, array_join(array_agg(DISTINCT source), ',') AS sources
                                FROM sessions WHERE {' AND '.join(where)} GROUP BY 1 ORDER BY last DESC""", params)}


def project_timeline(args):
    project = args.get('project')
    if not isinstance(project, str):
        raise ValueError('project is required')
    limit, offset = _limit(args.get('limit'), 25, 100), _offset(args.get('offset'))
    clause, params = ('s.project IS NULL', []) if project == '(Desktop chat)' else ('s.project = ?', [project])
    rows = run(f"""WITH {SESSIONS}, {MESSAGES}, {TOOLS},
                   mc AS (SELECT session_id, count(*) AS messages FROM messages GROUP BY 1),
                   tc AS (SELECT session_id, count(*) AS tool_calls,
                                 count(DISTINCT CASE WHEN target_kind = 'file' THEN target END) AS files FROM tool_calls GROUP BY 1)
                   SELECT s.id AS session_id, s.title, s.kind, s.started_at, s.ended_at, s.model,
                          coalesce(mc.messages, 0) AS messages, coalesce(tc.tool_calls, 0) AS tool_calls, coalesce(tc.files, 0) AS files
                   FROM sessions s LEFT JOIN mc ON mc.session_id = s.id LEFT JOIN tc ON tc.session_id = s.id
                   WHERE {clause} ORDER BY s.started_at OFFSET {offset} LIMIT {limit + 1}""", params)
    return {'project': project, 'sessions': rows[:limit], 'next_offset': offset + limit if len(rows) > limit else None}


def search_vocabulary(args):
    words = _words(args.get('word'))
    if not words:
        raise ValueError('word is required')
    pattern = '(?i)\\b' + '\\W+'.join(re.escape(w) for w in words) + '\\b'
    rows = run(f"""WITH {MESSAGES} SELECT role, count(*) AS messages, count(DISTINCT session_id) AS sessions,
                   min(ts) AS first, max(ts) AS last FROM messages WHERE regexp_like(text, ?) GROUP BY role""", [pattern])
    top = run(f"""WITH {SESSIONS}, {MESSAGES} SELECT m.session_id, s.title, count(*) AS messages FROM messages m
                  JOIN sessions s ON s.id = m.session_id WHERE regexp_like(m.text, ?)
                  GROUP BY m.session_id, s.title ORDER BY messages DESC LIMIT 10""", [pattern])
    by_role = {r['role']: r for r in rows}
    return {'word': args.get('word'), 'you': by_role.get('user'), 'claude': by_role.get('assistant'), 'top_sessions': top}


def find_urls(args):
    limit, offset = _limit(args.get('limit'), 20, 50), _offset(args.get('offset'))
    where, params = ['1=1'], []
    if isinstance(args.get('query'), str) and args['query']:
        where.append('(strpos(lower(url), ?) > 0 OR strpos(lower(coalesce(title, \'\')), ?) > 0)')
        params += [args['query'].lower()] * 2
    if args.get('kind') in ('search', 'fetch'):
        where.append('kind = ?'); params.append(args['kind'])
    rows = run(f"""SELECT url, max(title) AS title, array_join(array_agg(DISTINCT kind), ',') AS kinds,
                   min(observed) AS first_observed, count(DISTINCT session_id) AS sessions, min(session_id) AS example_session_id
                   FROM raw_urls WHERE {' AND '.join(where)} GROUP BY url ORDER BY first_observed DESC
                   OFFSET {offset} LIMIT {limit + 1}""", params)
    return {'urls': rows[:limit], 'next_offset': offset + limit if len(rows) > limit else None}


TOOLS_BY_NAME = {f.__name__: f for f in (search_sessions, get_session, list_projects, project_timeline, search_vocabulary, find_urls)}


def tool_name(context):
    custom = getattr(getattr(context, 'client_context', None), 'custom', None) or {}
    return (custom.get('bedrockAgentCoreToolName') or '').split('___')[-1]


def handler(event, context):
    name = tool_name(context)
    if name not in TOOLS_BY_NAME:
        raise ValueError('Unknown tool ' + name)
    return TOOLS_BY_NAME[name](event if isinstance(event, dict) else {})
