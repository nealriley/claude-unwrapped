"""MCP tool `ingest_batch` behind AgentCore Gateway (IAM auth): validate a batch and write it to S3 as NDJSON.

Each kind is written to raw/<kind>/<sha256 of its lines>.json, so a resent batch overwrites itself with identical
bytes and readers deduplicate rows by key. Nothing here interprets message text.
"""
import hashlib
import json
import os
from datetime import datetime, timezone

import boto3

LIMITS = {'sessions': 500, 'messages': 2000, 'tool_calls': 5000, 'urls': 5000}
FIELDS = {
    'sessions': {'id': str, 'source': str, 'kind': str, 'title': (str, type(None)), 'project': (str, type(None)),
                 'started_at': (str, type(None)), 'ended_at': (str, type(None)), 'model': (str, type(None))},
    'messages': {'uuid': str, 'session_id': str, 'role': str, 'ts': str, 'text': str, 'sha256': str,
                 'source_path': (str, type(None))},
    'tool_calls': {'tool_use_id': str, 'session_id': str, 'name': str, 'target_kind': (str, type(None)),
                   'target': (str, type(None)), 'ts': str},
    'urls': {'url': str, 'kind': str, 'session_id': str, 'title': (str, type(None)), 'observed': str},
}
MAX_FIELD = 200_000
s3 = boto3.client('s3')


def clean_rows(kind, rows):
    if not isinstance(rows, list) or len(rows) > LIMITS[kind]:
        raise ValueError(f'{kind} must be a list of at most {LIMITS[kind]} rows')
    cleaned = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f'Each {kind} row must be an object')
        entry = {}
        for field, expected in FIELDS[kind].items():
            value = row.get(field)
            if not isinstance(value, expected):
                raise ValueError(f'{kind}.{field} has the wrong type')
            if isinstance(value, str) and len(value) > MAX_FIELD:
                raise ValueError(f'{kind}.{field} is too long')
            entry[field] = value
        if kind == 'messages' and entry['role'] not in ('user', 'assistant'):
            raise ValueError('messages.role must be user or assistant')
        cleaned.append(entry)
    return cleaned


def handler(event, context):
    stack = os.environ['STACK_NAME']
    pushed_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    written = {}
    for kind in FIELDS:
        rows = clean_rows(kind, event.get(kind) or [])
        if not rows:
            continue
        body = ''.join(json.dumps({**row, 'pushed_at': pushed_at}, ensure_ascii=False, sort_keys=True) + '\n' for row in rows)
        digest = hashlib.sha256(''.join(json.dumps(r, sort_keys=True) for r in rows).encode()).hexdigest()
        s3.put_object(Bucket=os.environ['DATA_BUCKET'], Key=f'raw/{kind}/{digest}.json', Body=body.encode(),
                      ContentType='application/x-ndjson', Metadata={'stack': stack})
        written[kind] = len(rows)
    return {'status': 'stored', 'written': written, 'pushed_at': pushed_at}
