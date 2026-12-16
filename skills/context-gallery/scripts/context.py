#!/usr/bin/env python3
"""Claude Context: build a local context layer from your Claude sessions and open it, password-protected.

  context.py setup       Where a first run stands, and the one command for the next step (start here)
  context.py init        Create the workspace and its access key
  context.py backfill    Import existing Claude Code, Desktop Code and Cowork sessions (--dry-run to survey first)
  context.py import-export --export PATH   Add Desktop Chat history from an official Claude export
  context.py hook        Rolling capture: called by the plugin's hooks with the hook JSON on stdin
  context.py open        Catch up, render, start the server and sign you in with a single-use link
  context.py rebuild --new-password   Rotate the key, end every session, re-index and restart
  context.py aws doctor | deploy --yes | push | connect | auto-push on   The same stack in your own AWS account
  context.py aws open    Sign in to the AWS gallery with your AWS credentials (no password)
  context.py connect --apply   Register the local MCP with Claude Code; the key is read from the store each time
  context.py publish NAME [--yes]   Preview, then publish, a public snapshot of an experience (vocabulary, filmstrip)
  context.py unpublish NAME --yes   Take it down from the public site
  context.py export      A portable archive of the store, to move machines or accounts
  context.py aws destroy --yes [--delete-data]   Remove the AWS stacks (the data bucket is kept unless asked)
  context.py status | key | start | stop | serve
"""
import argparse
import getpass
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import context_secret as secret_store  # noqa: E402
import context_store as store  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent
DEFAULT_PORT = 47317


def workspace_path(args):
    raw = getattr(args, 'workspace', None) or os.environ.get('CLAUDE_CONTEXT_WORKSPACE') or Path.home() / 'claude-context-art'
    return Path(raw).expanduser().resolve()


def emit(value):
    print(json.dumps(value, indent=2, default=str))


def require_init(workspace):
    config_path = workspace / 'context.json'
    if not config_path.exists() or 'secret_backend' not in json.loads(config_path.read_text()):
        raise SystemExit(f'No context stack in {workspace}. Run: context.py init')
    return store.load_config(workspace)


def read_password(args, prompt='New password: '):
    if getattr(args, 'password_stdin', False):
        return secret_store.validate(sys.stdin.readline().rstrip('\n'))
    if getattr(args, 'choose_password', False):
        first = getpass.getpass(prompt)
        if getpass.getpass('Repeat it: ') != first:
            raise SystemExit('The passwords did not match')
        return secret_store.validate(first)
    return secret_store.generate()


def free_port(preferred=DEFAULT_PORT):
    """The default port if nothing listens on it, else any free loopback port (another workspace may hold the default)."""
    import socket
    for port in (preferred, 0):
        with socket.socket() as probe:
            try:
                probe.bind(('127.0.0.1', port))
                return probe.getsockname()[1]
            except OSError:
                continue
    raise SystemExit('No free port on 127.0.0.1')


def open_db(workspace):
    return store.connect(workspace / 'context.db')


# --- commands -----------------------------------------------------------------------------------------------------

def cmd_init(args):
    workspace = workspace_path(args)
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = store.load_config(workspace)
    if 'secret_backend' in config and not args.force:
        raise SystemExit(f'{workspace} already has a context stack. Use rebuild --new-password to change its key.')
    backend = args.backend or secret_store.default_backend()
    config.update({'secret_backend': backend, 'port': args.port if args.port is not None else config.get('port', DEFAULT_PORT),
                   'secret_name': args.secret_name or f'claude-context/{workspace.name}'})
    if backend == 'aws':
        config.update({'aws_profile': args.aws_profile, 'aws_region': args.aws_region or 'us-east-1'})
    key = read_password(args)
    secret_store.store(config, workspace, key)
    store.save_config(workspace, config)
    open_db(workspace).close()
    emit({'status': 'initialized', 'workspace': str(workspace), 'secret_backend': backend,
          'secret_name': config['secret_name'], 'key': None if (args.password_stdin or args.choose_password) else key,
          'note': 'This is the only time the key is shown here. `context.py key` reads it back from the secret store.'})


def cmd_backfill(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    if args.dry_run:
        return emit({'status': 'survey', 'would_read': store.survey(), 'exclude_projects': config['exclude_projects']})
    db = open_db(workspace)
    started = time.time()
    added = store.backfill(db, config)
    emit({'status': 'backfilled', 'new_messages': added, 'seconds': round(time.time() - started, 1), **store.stats(db)})


def cmd_import_export(args):
    workspace = workspace_path(args)
    require_init(workspace)
    export = store._load_module('claude_export', 'claude_export.py')
    files = [Path(p) for p in args.archive] if args.archive else export.export_files(args.export)
    files = [f for f in files if export.compatible(f)]
    if not files:
        raise SystemExit('No compatible Claude export ZIP found there')
    db = open_db(workspace)
    added = store.ingest_export(db, files)
    emit({'status': 'imported', 'archives': [str(f) for f in files], 'new_messages': added, **store.stats(db)})


def cmd_ingest(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    path = Path(args.transcript).expanduser().resolve()
    source = 'cowork' if 'local-agent-mode-sessions' in path.parts else 'code'
    db = open_db(workspace)
    added = store.ingest_transcript(db, path, source, config, store.desktop_titles())
    if added and args.render:
        render(workspace, db)
    if args.push:
        import context_aws
        if context_aws.load_state(workspace).get('auto_push'):
            context_aws.push(workspace, db)
    if not args.quiet:
        emit({'status': 'ingested', 'transcript': str(path), 'new_messages': added})


def cmd_hook(args):
    """Never blocks or fails the Claude session: hand off to a detached ingest and exit 0."""
    try:
        payload = json.loads(sys.stdin.read() or '{}')
        workspace = workspace_path(args)
        transcript = payload.get('transcript_path')
        if not (workspace / 'context.db').exists() or not isinstance(transcript, str):
            return
        log = open(workspace / '.capture.log', 'a')
        command = [sys.executable, str(Path(__file__).resolve()), 'ingest', '--quiet',
                   '--workspace', str(workspace), '--transcript', transcript]
        subprocess.Popen(command + (['--render', '--push'] if args.render else []),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    except Exception:  # noqa: BLE001 - capture must never interrupt the user's session
        pass


def render(workspace, db):
    counts = store.materialize(db, workspace)
    result = subprocess.run(['node', str(SCRIPTS / 'render-cli.mjs'), str(workspace)], capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit('Rendering failed: ' + result.stderr.strip())
    return {**counts, **json.loads(result.stdout)}


def server_state(workspace, config):
    try:
        state = json.loads((workspace / '.server.json').read_text())
        with urllib.request.urlopen(f"http://127.0.0.1:{state['port']}/__context_status", timeout=1) as response:
            if json.loads(response.read()).get('service') == 'claude-context':
                return state
    except (OSError, ValueError, KeyError):
        pass
    return None


def cmd_start(args, quiet=False):
    workspace = workspace_path(args)
    config = require_init(workspace)
    state = server_state(workspace, config)
    if not state:
        log = open(workspace / '.server.log', 'a')
        os.chmod(workspace / '.server.log', 0o600)
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'serve', '--workspace', str(workspace)],
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        for _ in range(100):
            time.sleep(0.1)
            state = server_state(workspace, config)
            if state or process.poll() is not None:
                break
        if not state:
            raise SystemExit('The server did not start. See ' + str(workspace / '.server.log'))
    url = f"http://127.0.0.1:{state['port']}/"
    if not quiet:
        emit({'status': 'running', 'url': url, 'pid': state['pid']})
    return url


def cmd_stop(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    state = server_state(workspace, config)
    if state:
        os.kill(state['pid'], signal.SIGTERM)
        for _ in range(50):
            if not server_state(workspace, config):
                break
            time.sleep(0.1)
    (workspace / '.server.json').unlink(missing_ok=True)
    if not getattr(args, 'quiet', False):
        emit({'status': 'stopped' if state else 'not_running'})


def cmd_serve(args):
    import context_server
    workspace = workspace_path(args)
    config = require_init(workspace)
    verifier = secret_store.Verifier(secret_store.load(config, workspace))
    open_db(workspace).close()
    server = context_server.make_server(workspace, workspace / 'context.db', verifier, args.port if args.port is not None else config.get('port', DEFAULT_PORT))
    state_path = workspace / '.server.json'
    state_path.write_text(json.dumps({'port': server.server_address[1], 'pid': os.getpid()}))
    state_path.chmod(0o600)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def sign_in_link(workspace, config, url):
    """Ask the running server for a single-use, 60-second sign-in link, authenticated with the stored key."""
    key = secret_store.load(config, workspace)
    request = urllib.request.Request(url + 'login/handoff', data=b'', method='POST',
                                     headers={'Authorization': 'Bearer ' + key})
    with urllib.request.urlopen(request, timeout=5) as response:
        return url + json.loads(response.read())['path'].lstrip('/')


def cmd_open(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    db = open_db(workspace)
    added = store.backfill(db, config)
    counts = render(workspace, db)
    url = cmd_start(args, quiet=True)
    link = None if args.no_browser and not args.print_link else sign_in_link(workspace, config, url)
    opened = False if args.no_browser else webbrowser.open(link)
    # The link is a credential for 60 seconds: printed only when asked for.
    emit({'status': 'ready', 'url': url, 'opened': opened, 'new_messages': added, **counts,
          **({'sign_in_link': link, 'expires_in_seconds': 60} if args.print_link else {})})


def cmd_rebuild(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    if not args.new_password:
        raise SystemExit('Pass --new-password to rotate the key')
    key = read_password(args)
    args.quiet = True
    cmd_stop(args)  # ends every browser session, which live only in the server's memory
    secret_store.store(config, workspace, key)
    import context_aws
    in_aws = context_aws.rotate_access_key(workspace, key)
    db = open_db(workspace)
    added = store.backfill(db, config)
    counts = render(workspace, db)
    url = cmd_start(args, quiet=True)
    emit({'status': 'rebuilt', 'url': url, 'new_messages': added, **counts,
          'key': None if (args.password_stdin or args.choose_password) else key,
          'aws_gallery_key_rotated': in_aws,
          'note': 'Old local browser sessions end. MCP clients registered with connect --apply pick up the new key. '
                  'The AWS gallery signs in through your AWS profile, so it is unaffected; '
                  'to sign every browser out of it, run: context.py aws revoke-sessions --yes'})


def cmd_status(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    state = server_state(workspace, config)
    emit({'workspace': str(workspace), 'secret_backend': config['secret_backend'], 'secret_name': config['secret_name'],
          'server': f"http://127.0.0.1:{state['port']}/" if state else None, **store.stats(open_db(workspace))})


def cmd_key(args):
    workspace = workspace_path(args)
    print(secret_store.load(require_init(workspace), workspace))


def mcp_entry(workspace, config):
    """Claude Code runs headersHelper before connecting, so the key stays in the secret store, not in its config."""
    helper = ' '.join(shlex.quote(part) for part in
                      [sys.executable, str(Path(__file__).resolve()), 'mcp-headers', '--workspace', str(workspace)])
    return {'type': 'http', 'url': f"http://127.0.0.1:{config.get('port', DEFAULT_PORT)}/mcp", 'headersHelper': helper}


def cmd_mcp_headers(args):
    workspace = workspace_path(args)
    print(json.dumps({'Authorization': 'Bearer ' + secret_store.load(require_init(workspace), workspace)}))


def cmd_connect(args):
    workspace = workspace_path(args)
    config = require_init(workspace)
    entry = mcp_entry(workspace, config)
    command = ['claude', 'mcp', 'add-json', '--scope', 'user', args.name, json.dumps(entry)]
    if args.apply:
        if not shutil.which('claude'):
            raise SystemExit('Claude Code is not on PATH. Add this server to your MCP client by hand: ' + json.dumps(entry))
        subprocess.run(['claude', 'mcp', 'remove', '--scope', 'user', args.name], capture_output=True)
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise SystemExit('claude mcp add-json failed: ' + result.stderr.strip())
    emit({'status': 'registered' if args.apply else 'not_applied', 'name': args.name, 'mcp_url': entry['url'],
          'claude_code': ' '.join(shlex.quote(part) for part in command),
          'note': 'The key is read from the secret store each time Claude Code connects; it is never written to its config. '
                  'The server must be running (context.py start).' + ('' if args.apply else ' Run with --apply to register it.')})


def cmd_publish(args):
    import context_publish as publishing
    workspace = workspace_path(args)
    config = require_init(workspace)
    if args.yes:
        return emit(publishing.publish(workspace, args.experience))
    db = open_db(workspace)
    store.backfill(db, config)
    render(workspace, db)
    report = publishing.preview(workspace, db, config, args.experience, args.min_sessions)
    url = cmd_start(args, quiet=True)
    emit({'status': 'preview', 'preview_url': f'{url}public/{args.experience}/index.html', **report,
          'next': f'Check the preview, then publish it: context.py publish {args.experience} --yes. '
                  'Add words to publish_deny_words in context.json to remove them.'})


def cmd_unpublish(args):
    import context_publish as publishing
    workspace = workspace_path(args)
    require_init(workspace)
    if not args.yes:
        raise SystemExit(f'Re-run with --yes to take {args.experience} down from the public site.')
    emit(publishing.unpublish(workspace, args.experience))


def cmd_setup(args):
    import context_setup as setup
    workspace = workspace_path(args)
    if args.survey:
        return emit({'would_read': store.survey(), 'stored': 'Your messages and Claude\'s replies (redacted), session titles, '
                     'projects, tool names and their targets, and web search result URLs',
                     'not_stored': 'Thinking, tool output, Bash commands and subagent transcripts',
                     'excluded_projects': store.DEFAULT_EXCLUDES, 'where': str(workspace),
                     'next': 'If that is fine: context.py setup --consent'})
    if args.consent:
        setup.record_consent(workspace, store.survey())
    if args.local:
        if not setup.load(workspace).get('consented_at'):
            raise SystemExit('Run context.py setup --survey and then context.py setup --consent first.')
        config = store.load_config(workspace)
        if 'secret_backend' not in config:
            workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            backend = secret_store.default_backend()
            config.update({'secret_backend': backend, 'port': config.get('port') or free_port(),
                           'secret_name': f'claude-context/{workspace.name}'})
            secret_store.store(config, workspace, secret_store.generate())  # nobody needs to see it: sign-in uses links
            store.save_config(workspace, config)
        args.no_browser, args.print_link = False, False
        cmd_open(args)
    db = open_db(workspace) if (workspace / 'context.db').exists() else None
    emit(setup.steps(workspace, db))


def cmd_export(args):
    import sqlite3
    import zipfile
    workspace = workspace_path(args)
    require_init(workspace)
    target = Path(args.output or Path.home() / f"claude-context-export-{time.strftime('%Y%m%d')}.zip").expanduser()
    with tempfile.TemporaryDirectory(dir=workspace) as folder:
        copy = Path(folder) / 'context.db'
        source = sqlite3.connect(workspace / 'context.db')
        destination = sqlite3.connect(copy)
        source.backup(destination)  # a consistent copy, even while capture is writing
        destination.close()
        source.close()
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, 'wb') as handle, zipfile.ZipFile(handle, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.write(copy, 'context.db')
            archive.write(workspace / 'context.json', 'context.json')  # settings only; the key stays in its store
            for name in ('aws.json', 'setup.json'):
                if (workspace / name).exists():
                    archive.write(workspace / name, name)
    emit({'status': 'exported', 'archive': str(target), 'bytes': target.stat().st_size,
          'note': 'Contains your session text. To restore: unzip into a new workspace, then context.py rebuild --new-password.'})


def cmd_aws(args):
    import context_aws as cloud
    workspace = workspace_path(args)
    config = require_init(workspace)
    state = cloud.load_state(workspace)
    profile = args.profile or state.get('profile')
    region = args.region or state.get('region') or 'us-east-1'
    if args.action == 'doctor':
        checks = cloud.doctor(profile, region)
        emit({'ready': all(c['ok'] for c in checks if c['check'] != 'aws context commands'), 'checks': checks})
    elif args.action == 'deploy':
        failing = [c for c in cloud.doctor(profile, region) if not c['ok'] and c['check'] != 'aws context commands']
        if failing:
            return emit({'status': 'not_ready', 'fix_first': failing})
        if not args.yes:
            raise SystemExit('Deploying creates billable AWS resources (S3, Lambda, AgentCore Gateway, Athena, CloudFront, '
                             'Secrets Manager). Re-run with --yes to confirm.')
        budget = {'email': args.budget_email, 'usd': args.budget_usd} if args.budget_email and args.budget_usd else None
        flag = lambda value: {'on': True, 'off': False}.get(value)
        state = cloud.deploy(workspace, config, profile, region, args.stack_name or state.get('prefix') or 'claude-context',
                             with_gallery=not args.no_gallery, budget=budget, password_fallback=flag(args.password_fallback),
                             public=flag(args.public), public_mcp=flag(args.public_mcp))
        emit({'status': 'deployed', **cloud.connect_instructions(state)})
    elif args.action == 'push':
        db = open_db(workspace)
        result = cloud.push(workspace, db)
        if result['status'] == 'pushed' and not args.no_render:
            result['render'] = cloud.render_now(workspace)
            result['gallery'] = cloud.load_state(workspace).get('gallery_url')
        emit(result)
    elif args.action == 'render':
        emit({'render': cloud.render_now(workspace), 'gallery': state.get('gallery_url')})
    elif args.action == 'connect':
        if not state.get('query_mcp_url'):
            raise SystemExit('No AWS stack yet. Run: context.py aws deploy --profile NAME --yes')
        emit(cloud.connect_instructions(state))
    elif args.action == 'open':
        if not state.get('gallery_url'):
            raise SystemExit('No AWS gallery yet. Run: context.py aws deploy --profile NAME --yes')
        link = cloud.sign_in_link(workspace)
        if args.qr:
            code = cloud.qr(link)
            if code is None:
                raise SystemExit('Install qrencode for --qr (brew install qrencode), or use --print-link.')
            print(code, file=sys.stderr)
            print('Scan within 60 seconds. The code works once.', file=sys.stderr)
            return emit({'status': 'qr_shown', 'expires_in_seconds': cloud.HANDOFF_SECONDS})
        opened = False if args.print_link else webbrowser.open(link)
        # The link is a credential for 60 seconds: printed only when asked for.
        emit({'status': 'opened' if opened else 'link', 'gallery': state['gallery_url'],
              **({'sign_in_link': link, 'expires_in_seconds': cloud.HANDOFF_SECONDS} if args.print_link or not opened else {})})
    elif args.action == 'revoke-sessions':
        if not args.yes:
            raise SystemExit('This signs every browser out of the AWS gallery and redeploys it with a new signing key. '
                             'Re-run with --yes to confirm.')
        state = cloud.revoke_sessions(workspace, config)
        emit({'status': 'revoked', 'gallery': state.get('gallery_url'), 'note': 'Sign in again with: context.py aws open'})
    elif args.action == 'destroy':
        if not args.yes:
            raise SystemExit('This deletes the AWS stacks: the gallery, MCP endpoints, public site and their logs. The data '
                             'bucket is kept unless you add --delete-data. Re-run with --yes to confirm.')
        emit(cloud.destroy(workspace, delete_data=args.delete_data))
    elif args.action == 'auto-push':
        state['auto_push'] = args.value == 'on'
        cloud.save_state(workspace, state)
        emit({'auto_push': state['auto_push']})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--workspace')
    commands = parser.add_subparsers(dest='command', required=True)

    def add(name, handler, *options):
        sub = commands.add_parser(name)
        sub.add_argument('--workspace')
        for option in options:
            option(sub)
        sub.set_defaults(handler=handler)
        return sub

    password = lambda sub: (sub.add_argument('--password-stdin', action='store_true'),
                            sub.add_argument('--choose-password', action='store_true'))
    init = add('init', cmd_init, password)
    init.add_argument('--backend', choices=['keychain', 'aws', 'file'])
    init.add_argument('--secret-name')
    init.add_argument('--aws-profile')
    init.add_argument('--aws-region')
    init.add_argument('--port', type=int)
    init.add_argument('--force', action='store_true')
    add('backfill', cmd_backfill).add_argument('--dry-run', action='store_true')
    export = add('import-export', cmd_import_export)
    export.add_argument('--export')
    export.add_argument('--archive', action='append')
    ingest = add('ingest', cmd_ingest)
    ingest.add_argument('--transcript', required=True)
    ingest.add_argument('--quiet', action='store_true')
    ingest.add_argument('--render', action='store_true')
    ingest.add_argument('--push', action='store_true')
    add('hook', cmd_hook).add_argument('--render', action='store_true')
    add('start', cmd_start)
    add('stop', cmd_stop)
    add('serve', cmd_serve).add_argument('--port', type=int)
    opener = add('open', cmd_open)
    opener.add_argument('--no-browser', action='store_true')
    opener.add_argument('--print-link', action='store_true', help='Print the single-use sign-in link (a credential for 60 s)')
    rebuild = add('rebuild', cmd_rebuild, password)
    rebuild.add_argument('--new-password', action='store_true')
    add('status', cmd_status)
    add('key', cmd_key)
    connect = add('connect', cmd_connect)
    connect.add_argument('--apply', action='store_true')
    connect.add_argument('--name', default='claude-context')
    add('mcp-headers', cmd_mcp_headers)
    setup = add('setup', cmd_setup)
    setup.add_argument('--survey', action='store_true', help='Show what would be read, without reading it')
    setup.add_argument('--consent', action='store_true', help='Record that you agree to it')
    setup.add_argument('--local', action='store_true', help='Build and open the local gallery (no password, no AWS)')
    add('export', cmd_export).add_argument('--output')
    publisher = add('publish', cmd_publish)
    publisher.add_argument('experience', choices=['vocabulary', 'filmstrip'])
    publisher.add_argument('--yes', action='store_true', help='Upload the preview you already built')
    publisher.add_argument('--min-sessions', type=int, default=3, help='Publish only words used in at least this many sessions')
    unpublisher = add('unpublish', cmd_unpublish)
    unpublisher.add_argument('experience', choices=['vocabulary', 'filmstrip'])
    unpublisher.add_argument('--yes', action='store_true')
    cloud = add('aws', cmd_aws)
    cloud.add_argument('action', choices=['doctor', 'deploy', 'push', 'render', 'connect', 'open', 'revoke-sessions', 'auto-push',
                                          'destroy'])
    cloud.add_argument('--delete-data', action='store_true', help='With destroy: also delete the data bucket and every version in it')
    cloud.add_argument('value', nargs='?', choices=['on', 'off'])
    cloud.add_argument('--profile')
    cloud.add_argument('--region')
    cloud.add_argument('--stack-name')
    cloud.add_argument('--yes', action='store_true')
    cloud.add_argument('--no-gallery', action='store_true')
    cloud.add_argument('--no-render', action='store_true')
    cloud.add_argument('--budget-email')
    cloud.add_argument('--budget-usd', type=float)
    cloud.add_argument('--password-fallback', choices=['on', 'off'], help='Also allow the local key as a gallery password')
    cloud.add_argument('--public', choices=['on', 'off'], help='A separate public site for experiences you publish')
    cloud.add_argument('--public-mcp', choices=['on', 'off'], help='A read-only, no-auth MCP over published snapshots (adds WAF)')
    cloud.add_argument('--qr', action='store_true')
    cloud.add_argument('--print-link', action='store_true', help='Print the single-use sign-in link (a credential for 60 s)')
    args = parser.parse_args()
    args.handler(args)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError) as error:  # includes context_aws.AwsError
        print(str(error), file=sys.stderr)
        sys.exit(1)
