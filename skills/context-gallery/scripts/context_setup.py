"""First run, from scratch, in steps that can be resumed: `context.py setup` reports where things stand and the one
command for the next step. Every step reads the real state (files, the store, Claude Code's config, aws.json) rather
than a progress flag, so a step done by hand counts, and re-running any step is safe.

Only consent is recorded (setup.json), because it is a decision rather than a state of the machine.
"""
import json
import shutil
import subprocess
import time
from pathlib import Path

import context_aws as cloud
import context_store as store

PLUGIN = 'agent-unwrapped'


def load(workspace):
    path = Path(workspace) / 'setup.json'
    return json.loads(path.read_text()) if path.exists() else {}


def record_consent(workspace, survey):
    Path(workspace).mkdir(parents=True, exist_ok=True, mode=0o700)
    path = Path(workspace) / 'setup.json'
    path.write_text(json.dumps({**load(workspace), 'consented_at': store.now(), 'survey': survey}, indent=2))
    path.chmod(0o600)


def plugin_installed():
    try:
        data = json.loads((Path.home() / '.claude/plugins/installed_plugins.json').read_text())
    except (OSError, ValueError):
        return False
    return any(name.split('@')[0] == PLUGIN for name in (data.get('plugins') or {}))


def mcp_registered(name='claude-context'):
    if not shutil.which('claude'):
        return False
    return subprocess.run(['claude', 'mcp', 'get', name], capture_output=True, text=True).returncode == 0


def steps(workspace, db=None):
    workspace = Path(workspace)
    config = json.loads((workspace / 'context.json').read_text()) if (workspace / 'context.json').exists() else {}
    stats = store.stats(db) if db is not None else {'sessions': 0}
    aws_state = cloud.load_state(workspace)
    capture_log = workspace / '.capture.log'
    recent_capture = capture_log.exists() and time.time() - capture_log.stat().st_mtime < 7 * 86400
    rows = [
        ('consent', bool(load(workspace).get('consented_at')) or 'secret_backend' in config,
         'See what would be read, then agree to it', 'context.py setup --survey, then context.py setup --consent'),
        ('local', 'secret_backend' in config and stats['sessions'] > 0 and (workspace / 'experiences/index.html').exists(),
         f"{stats['sessions']} sessions in the local store", 'context.py setup --local'),
        ('capture', plugin_installed(),
         'Seen in the last 7 days' if recent_capture else 'New sessions are captured when the plugin is installed',
         'claude plugin install agent-unwrapped@claude-unwrapped'),
        ('connect', mcp_registered(), 'Claude Code can query your context over MCP', 'context.py connect --apply'),
        ('desktop-chat', stats.get('by_source', {}).get('export', 0) > 0,
         'Optional: Desktop Chat history arrives only through an export', 'context.py import-export --export ~/Downloads'),
        ('aws', bool(aws_state.get('query_mcp_url')),
         'Optional: your own AWS stack, signed in with your AWS profile', 'context.py aws doctor --profile NAME'),
        ('auto-push', bool(aws_state.get('auto_push')), 'Optional: push new sessions to AWS after each one',
         'context.py aws auto-push on'),
        ('public', bool(aws_state.get('published')), 'Optional: publish an experience for anyone to see',
         'context.py aws deploy --public on --yes, then context.py publish vocabulary'),
    ]
    result = [{'step': name, 'done': done, 'detail': detail, **({} if done else {'command': command})}
              for name, done, detail, command in rows]
    pending = [row for row in result if not row['done']]
    return {'steps': result, 'next': pending[0] if pending else None}
