"""Publish chosen experiences to the public plane: build an allowlisted snapshot here, preview it, then upload it.

`publish NAME` builds workspace/public/NAME and reports what it shows and removes; nothing leaves the machine.
`publish NAME --yes` uploads exactly that preview (its hashes are checked), rewrites the public index and
invalidates the CloudFront cache. `unpublish NAME --yes` deletes it from the public site.
"""
import hashlib
import html
import json
import re
import socket
import subprocess
from pathlib import Path

import context_aws as cloud
import context_store as store

SCRIPTS = Path(__file__).resolve().parent
EXPERIENCES = ('vocabulary', 'filmstrip')
FILES = ('index.html', 'snapshot.json')
TOKEN = re.compile(r'[^\W_][\w\'’\-]*', re.U)


GENERIC_FOLDERS = {'users', 'home', 'code', 'src', 'documents', 'desktop', 'downloads', 'projects', 'private', 'tmp', 'var',
                   'folders', 'library', 'worktrees', 'repos', 'git', 'work', 'dev', 'workspace', 'volumes', 'opt', 'local'}


def deny_words(db, config):
    """Words that identify the person or their machine: username, hostname, project folder names (whole, so
    "claude-unwrapped" is denied but "claude" is not), and any words listed under publish_deny_words in context.json."""
    words = {Path.home().name, socket.gethostname().split('.')[0]}
    for (project,) in db.execute('SELECT DISTINCT project FROM sessions WHERE project IS NOT NULL'):
        words.update(part for part in Path(project).parts if part.lower() not in GENERIC_FOLDERS and not part.startswith('.'))
    tokens = set()
    for word in words:
        tokens.update(match.lower() for match in TOKEN.findall(str(word)))
    tokens.update(str(word).lower() for word in config.get('publish_deny_words', []))
    return sorted(t for t in tokens if t)


def digest(folder):
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in FILES}


def preview(workspace, db, config, experience, min_sessions=3):
    if experience not in EXPERIENCES:
        raise ValueError(f'Choose one of: {", ".join(EXPERIENCES)}')
    if min_sessions < 2:
        raise ValueError('min-sessions must be at least 2')
    out = Path(workspace) / 'public' / experience
    rules = {'minSessions': min_sessions, 'deny': deny_words(db, config)}
    result = subprocess.run(['node', str(SCRIPTS / 'publish.mjs'), str(workspace), experience, str(out), json.dumps(rules)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError('Building the public snapshot failed: ' + result.stderr.strip()[-500:])
    report = {**json.loads(result.stdout), 'built_at': store.now(), 'files': digest(out), 'deny_words': len(rules['deny'])}
    path = out / 'report.json'
    path.write_text(json.dumps(report, indent=2))
    path.chmod(0o600)
    return report


def index_page(experiences, mcp_url=None):
    cards = ''.join(f'''<a class="card" href="/{html.escape(e['name'])}/index.html"><h2>{html.escape(e['title'])}</h2>
<ul>{''.join(f'<li>{html.escape(line)}</li>' for line in e['shows'])}</ul><small>Published {html.escape(e['published_at'][:10])}</small></a>'''
                    for e in experiences) or '<p>Nothing is published yet.</p>'
    mcp = (f'<h2>Ask an agent</h2><p>These experiences are also a read-only MCP server, no sign-in needed:</p>'
           f'<pre>claude mcp add --transport http claude-context-public {html.escape(mcp_url)}</pre>') if mcp_url else ''
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>Claude Context, published</title><style>
body{{margin:0 auto;max-width:56rem;padding:2.5rem 1.5rem;font:16px/1.55 system-ui,sans-serif;background:#16131a;color:#f3eee6}}
h1{{font-size:1.8rem;margin:0 0 .4rem}}.lede{{color:#a59cae;margin:0 0 2rem}}.grid{{display:grid;gap:1rem;grid-template-columns:repeat(auto-fit,minmax(16rem,1fr))}}
.card{{display:block;padding:1.2rem 1.3rem;border-radius:.8rem;background:#221d28;color:inherit;text-decoration:none;border:1px solid #3a3242}}
.card:hover{{border-color:#eeb85d}}.card h2{{margin:0 0 .5rem;font-size:1.15rem;color:#eeb85d}}ul{{margin:0 0 .6rem;padding-left:1.1rem;color:#d8d0e0}}
small{{color:#a59cae}}pre{{white-space:pre-wrap;word-break:break-all;background:#221d28;padding:1rem;border-radius:.5rem;color:#eeb85d}}
</style></head><body><h1>Claude Context</h1><p class="lede">Experiences built from one person's Claude sessions and published by them.
Each is a snapshot made on their computer: no message text, titles or projects leave it.</p>
<div class="grid">{cards}</div>{mcp}</body></html>'''


def _published(state):
    return state.setdefault('published', {})


def _site_entries(state):
    return [{'name': name, **entry} for name, entry in sorted(_published(state).items())]


def _write_index(workspace, state):
    entries = _site_entries(state)
    folder = Path(workspace) / 'public'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    (folder / 'index.html').write_text(index_page(entries, state.get('public_mcp_url')))
    (folder / 'published.json').write_text(json.dumps({'experiences': [
        {'name': e['name'], 'title': e['title'], 'url': state['public_url'] + e['name'] + '/index.html', 'shows': e['shows'],
         'published_at': e['published_at']} for e in entries]}))
    return folder


def _upload(state, local, key, content_type):
    cloud.aws(['s3', 'cp', str(local), f"s3://{state['public_bucket']}/{key}", '--content-type', content_type,
               '--cache-control', 'public, max-age=300'], state.get('profile'), state['region'])


def _invalidate(state):
    cloud.aws(['cloudfront', 'create-invalidation', '--distribution-id', state['public_distribution'], '--paths', '/*'],
              state.get('profile'), state['region'])


def _require_public(state):
    if not state.get('public_bucket'):
        raise cloud.AwsError('No public site yet. Deploy it with: context.py aws deploy --public on --yes')


def publish(workspace, experience):
    state = cloud.load_state(workspace)
    _require_public(state)
    folder = Path(workspace) / 'public' / experience
    try:
        report = json.loads((folder / 'report.json').read_text())
    except FileNotFoundError:
        raise ValueError(f'Preview it first: context.py publish {experience}') from None
    if digest(folder) != report['files']:
        raise ValueError(f'The preview changed after it was built. Preview it again: context.py publish {experience}')
    _upload(state, folder / 'index.html', f'{experience}/index.html', 'text/html; charset=utf-8')
    _upload(state, folder / 'snapshot.json', f'{experience}/snapshot.json', 'application/json')
    _published(state)[experience] = {'title': report['title'], 'shows': report['shows'], 'published_at': store.now(),
                                     'sha256': report['files']}
    index = _write_index(workspace, state)
    _upload(state, index / 'index.html', 'index.html', 'text/html; charset=utf-8')
    _upload(state, index / 'published.json', 'published.json', 'application/json')
    _invalidate(state)
    cloud.save_state(workspace, state)
    return {'status': 'published', 'url': state['public_url'] + experience + '/index.html', 'site': state['public_url']}


def unpublish(workspace, experience):
    state = cloud.load_state(workspace)
    _require_public(state)
    cloud.aws(['s3', 'rm', f"s3://{state['public_bucket']}/{experience}/", '--recursive'], state.get('profile'), state['region'])
    _published(state).pop(experience, None)
    index = _write_index(workspace, state)
    _upload(state, index / 'index.html', 'index.html', 'text/html; charset=utf-8')
    _upload(state, index / 'published.json', 'published.json', 'application/json')
    _invalidate(state)
    cloud.save_state(workspace, state)
    return {'status': 'unpublished', 'experience': experience, 'site': state['public_url']}
