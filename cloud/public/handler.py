"""Read-only public MCP tools behind an AgentCore Gateway with no inbound auth (and a WAF rate limit).

They answer only from the snapshots the owner published to the public site bucket: the same files the public pages
are built from. This function cannot read the private data bucket, and it has no write, query or prompt tools.
"""
import json
import os
import time

BUCKET = os.environ.get('SITE_BUCKET', '')
CACHE_SECONDS = 60
_cache = {}


_s3 = None


def client():
    global _s3
    if _s3 is None:  # imported lazily, so the CDK app can read the tool schema without boto3
        import boto3
        _s3 = boto3.client('s3')
    return _s3


def read(key):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    s3 = client()
    try:
        value = json.loads(s3.get_object(Bucket=BUCKET, Key=key)['Body'].read())
    except s3.exceptions.NoSuchKey:
        value = None
    _cache[key] = (time.time() + CACHE_SECONDS, value)
    return value


def snapshot(experience):
    value = read(f'{experience}/snapshot.json')
    if value is None:
        raise LookupError(f'The {experience} experience is not published')
    return value


def bounded(args, name, default, low, high):
    value = args.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f'{name} must be a whole number')
    return max(low, min(high, value))


def list_experiences(_args):
    published = read('published.json') or {'experiences': []}
    return {'experiences': published['experiences']}


def top_words(args):
    data = snapshot('vocabulary')
    limit = bounded(args, 'limit', 25, 1, 100)
    return {'words': [{'word': w, 'uses': uses, 'sessions': sessions} for w, uses, sessions in data['words'][:limit]],
            'distinct_words': data['totals']['distinct_words']}


def word_usage(args):
    word = args.get('word')
    if not isinstance(word, str) or not 0 < len(word) <= 40:
        raise ValueError('word must be 1 to 40 characters')
    word = word.strip().lower()
    for rank, (w, uses, sessions) in enumerate(snapshot('vocabulary')['words'], 1):
        if w == word:
            return {'word': w, 'found': True, 'rank': rank, 'uses': uses, 'sessions': sessions}
    return {'word': word, 'found': False, 'note': 'Not among the published words. Rare and identifying words are never published.'}


def vocabulary_activity(_args):
    data = snapshot('vocabulary')
    return {'totals': data['totals'], 'by_kind': data['by_kind'], 'months': data['months']}


def search_pages(args):
    data = snapshot('filmstrip')
    limit = bounded(args, 'limit', 25, 1, 100)
    return {'pages': data['pages'][:limit], 'total': data['totals']['pages']}


NO_ARGS = {'type': 'object', 'properties': {}, 'required': []}
TOOLS = {
    'list_experiences': (list_experiences, 'List the experiences this person has published, with what each one shows.', NO_ARGS),
    'top_words': (top_words, 'The most used published words in this person\'s Claude sessions, with use and session counts.',
                  {'type': 'object', 'properties': {'limit': {'type': 'integer', 'description': '1 to 100, default 25'}}, 'required': []}),
    'word_usage': (word_usage, 'How often one word was used, if it is among the published words.',
                   {'type': 'object', 'properties': {'word': {'type': 'string', 'description': 'A single word'}}, 'required': ['word']}),
    'vocabulary_activity': (vocabulary_activity, 'Published word totals, by kind of session and by month.', NO_ARGS),
    'search_pages': (search_pages, 'Public web pages that came up in this person\'s web searches, newest first.',
                     {'type': 'object', 'properties': {'limit': {'type': 'integer', 'description': '1 to 100, default 25'}}, 'required': []}),
}


def gateway_tools():
    return [{'name': name, 'description': description, 'inputSchema': schema} for name, (_, description, schema) in TOOLS.items()]


def handler(event, context):
    custom = getattr(getattr(context, 'client_context', None), 'custom', None) or {}
    name = (custom.get('bedrockAgentCoreToolName') or '').split('___')[-1]
    if name not in TOOLS:
        raise ValueError('Unknown tool ' + name)
    return TOOLS[name][0](event if isinstance(event, dict) else {})
