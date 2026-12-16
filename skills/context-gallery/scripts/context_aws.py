"""The AWS side of a context stack, driven through the AWS CLI so any profile type works (SSO, IAM user, env).

Short-lived credentials come from `aws configure export-credentials`; this module never reads credential files.
"""
import datetime as dt
import hashlib
import hmac
import json
import re
import secrets
import shutil
import time
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

import context_secret
import context_store as store

CONTEXT_REGIONS = {'us-east-1', 'us-west-2', 'eu-west-1'}
MIN_CLI = (2, 43)
INFRA = Path(__file__).resolve().parents[3] / 'infra'
BATCH_BYTES = 900_000
BATCH_ROWS = {'messages': 500, 'tool_calls': 2000, 'urls': 2000, 'sessions': 500}


class AwsError(RuntimeError):
    pass


def aws(args, profile=None, region=None, stdin=None, check=True):
    argv = ['aws', *args, '--output', 'json']
    if profile:
        argv += ['--profile', profile]
    if region:
        argv += ['--region', region]
    result = subprocess.run(argv, input=stdin, capture_output=True, text=True)
    if check and result.returncode != 0:
        message = (result.stderr.strip().splitlines() or ['no output'])[-1]
        if 'Token has expired' in result.stderr or 'SSO' in result.stderr and 'expired' in result.stderr.lower():
            message += f"\nSign in again with: aws sso login{' --profile ' + profile if profile else ''}"
        raise AwsError(message)
    return json.loads(result.stdout) if result.stdout.strip().startswith(('{', '[')) else result.stdout


def credentials(profile):
    data = aws(['configure', 'export-credentials', '--format', 'process'], profile)
    return data['AccessKeyId'], data['SecretAccessKey'], data.get('SessionToken')


# --- SigV4 (AWS Signature Version 4) -----------------------------------------------------------------------------

def _hmac(key, message):
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def sign(method, url, body, region, service, access_key, secret_key, token=None, now=None, headers=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date, day = now.strftime('%Y%m%dT%H%M%SZ'), now.strftime('%Y%m%d')
    parts = urlsplit(url)
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    headers.update({'host': parts.netloc, 'x-amz-date': amz_date})
    if token:
        headers['x-amz-security-token'] = token
    payload_hash = hashlib.sha256(body).hexdigest()
    query = '&'.join(sorted(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, _, v in
                            (pair.partition('=') for pair in parts.query.split('&') if pair)))
    signed = ';'.join(sorted(headers))
    canonical = '\n'.join([method, quote(parts.path or '/', safe='/-_.~'), query,
                           ''.join(f'{k}:{" ".join(str(headers[k]).split())}\n' for k in sorted(headers)), signed, payload_hash])
    scope = f'{day}/{region}/{service}/aws4_request'
    to_sign = '\n'.join(['AWS4-HMAC-SHA256', amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(('AWS4' + secret_key).encode(), day), region), service), 'aws4_request')
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers['authorization'] = f'AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, Signature={signature}'
    return headers


class Mcp:
    """A minimal SigV4-signed MCP client for an AgentCore Gateway endpoint."""

    def __init__(self, url, region, profile):
        self.url, self.region, self.profile = url, region, profile
        self.creds = credentials(profile)
        self.session = None
        self.counter = 0
        self.call('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                 'clientInfo': {'name': 'claude-context', 'version': '0.2.0'}})
        self.call('notifications/initialized', None, notify=True)

    def call(self, method, params, notify=False):
        message = {'jsonrpc': '2.0', 'method': method, **({'params': params} if params is not None else {})}
        if not notify:
            self.counter += 1
            message['id'] = self.counter
        body = json.dumps(message).encode()
        headers = {'content-type': 'application/json', 'accept': 'application/json, text/event-stream'}
        if self.session:
            headers['mcp-session-id'] = self.session
        signed = sign('POST', self.url, body, self.region, 'bedrock-agentcore', *self.creds, headers=headers)
        request = urllib.request.Request(self.url, data=body, headers=signed, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                self.session = response.headers.get('mcp-session-id') or self.session
                raw = response.read().decode()
        except urllib.error.HTTPError as error:
            raise AwsError(f'{method} failed with HTTP {error.code}: {error.read().decode()[:300]}') from error
        if notify or not raw.strip():
            return None
        if raw.lstrip().startswith(('event:', 'data:')):  # a single SSE message
            raw = next(line[5:] for line in raw.splitlines() if line.startswith('data:'))
        reply = json.loads(raw)
        if 'error' in reply:
            raise AwsError(f"{method}: {reply['error'].get('message')}")
        return reply['result']

    def tool(self, name, arguments):
        result = self.call('tools/call', {'name': name, 'arguments': arguments})
        if result.get('isError'):
            raise AwsError(f'{name}: ' + ' '.join(c.get('text', '') for c in result.get('content', [])))
        return result


# --- State --------------------------------------------------------------------------------------------------------

def state_path(workspace):
    return Path(workspace) / 'aws.json'


def load_state(workspace):
    path = state_path(workspace)
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(workspace, state):
    path = state_path(workspace)
    path.write_text(json.dumps(state, indent=2) + '\n')
    path.chmod(0o600)


# --- Doctor -------------------------------------------------------------------------------------------------------

def doctor(profile, region):
    checks = []
    add = lambda name, ok, detail='': checks.append({'check': name, 'ok': ok, 'detail': detail})
    if not shutil.which('aws'):
        add('aws cli', False, 'Install AWS CLI v2: https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html')
        return checks
    version = subprocess.run(['aws', '--version'], capture_output=True, text=True).stdout
    found = tuple(int(n) for n in re.search(r'aws-cli/(\d+)\.(\d+)', version).groups())
    add('aws cli', True, version.split()[0])
    add('aws context commands', found >= MIN_CLI,
        '' if found >= MIN_CLI else f'Needed only for the AWS Context milestone: upgrade to {MIN_CLI[0]}.{MIN_CLI[1]}+')
    try:
        identity = aws(['sts', 'get-caller-identity'], profile, region)
        add('credentials', True, identity['Arn'].split(':')[-1] + ' in account ' + identity['Account'])
    except AwsError as error:
        add('credentials', False, str(error))
        return checks
    add('region', True, region + ('' if region in CONTEXT_REGIONS else ' (AWS Context is not offered here; storage, MCP and gallery work)'))
    bootstrap = aws(['cloudformation', 'describe-stacks', '--stack-name', 'CDKToolkit'], profile, region, check=False)
    add('cdk bootstrap', isinstance(bootstrap, dict),
        '' if isinstance(bootstrap, dict) else f"Run once: npx cdk bootstrap --profile {profile or 'default'} aws://ACCOUNT/{region}")
    for tool, hint in (('node', 'Node.js 20+'), ('uv', 'https://docs.astral.sh/uv/'), ('uvx', 'installed with uv; MCP clients use it')):
        add(tool, bool(shutil.which(tool)), '' if shutil.which(tool) else 'Install ' + hint)
    return checks


# --- Deploy -------------------------------------------------------------------------------------------------------

def put_secret(name, value, profile, region, workspace, description):
    """Create or update a Secrets Manager secret; the value travels through a 0600 temporary file, not argv."""
    with tempfile.NamedTemporaryFile('w', delete=False, dir=workspace, prefix='.secret-') as handle:
        handle.write(value)
    try:
        Path(handle.name).chmod(0o600)
        source = 'file://' + handle.name
        exists = aws(['secretsmanager', 'describe-secret', '--secret-id', name], profile, region, check=False)
        if isinstance(exists, dict):
            aws(['secretsmanager', 'put-secret-value', '--secret-id', name, '--secret-string', source], profile, region)
        else:
            aws(['secretsmanager', 'create-secret', '--name', name, '--secret-string', source, '--description', description,
                 '--tags', json.dumps([{'Key': 'project', 'Value': name.split('/')[0]}])], profile, region)
    finally:
        Path(handle.name).unlink()


def new_signing_key(workspace, state, prefix, profile, region):
    """A fresh CloudFront key pair. The private half goes straight to Secrets Manager; only the public half stays here."""
    with tempfile.TemporaryDirectory(dir=workspace) as folder:
        private = Path(folder) / 'signing.pem'
        subprocess.run(['openssl', 'genrsa', '-out', str(private), '2048'], check=True, capture_output=True)
        public = subprocess.run(['openssl', 'rsa', '-in', str(private), '-pubout'], check=True, capture_output=True, text=True).stdout
        put_secret(f'{prefix}/cloudfront-signing-key', private.read_text(), profile, region, workspace,
                   'Claude Context CloudFront cookie signing key')
    state['signing_public_key'] = public
    save_state(workspace, state)  # a failed deploy must not mint a new key pair on retry


def deploy(workspace, config, profile, region, prefix, with_gallery=True, budget=None, password_fallback=None,
           public=None, public_mcp=None):
    state = load_state(workspace)
    fallback = state.get('password_fallback', False) if password_fallback is None else password_fallback
    public = state.get('public', False) if public is None else public
    public_mcp = public and (state.get('public_mcp', False) if public_mcp is None else public_mcp)
    if fallback:
        put_secret(f'{prefix}/access-key', context_secret.load(config, workspace), profile, region, workspace,
                   'Claude Context gallery password (fallback sign-in)')
    on = lambda flag: 'on' if flag else 'off'
    context = ['-c', f'stackName={prefix}', '-c', f'region={region}', '-c', f'passwordFallback={on(fallback)}',
               '-c', f'public={on(public)}', '-c', f'publicMcp={on(public_mcp)}']
    if with_gallery:
        if not state.get('signing_public_key'):
            new_signing_key(workspace, state, prefix, profile, region)
        # The CDK CLI truncates -c values at the first newline, so the PEM travels as a file path.
        key_file = Path(workspace) / 'cloudfront-signing.pub'
        key_file.write_text(state['signing_public_key'])
        context += ['-c', f'signingPublicKeyFile={key_file}']
    if budget:
        context += ['-c', f"budgetEmail={budget['email']}", '-c', f"budgetUsd={budget['usd']}"]
    outputs = Path(workspace) / '.cdk-outputs.json'
    command = ['npx', 'cdk', 'deploy', '--all', '--require-approval', 'never', '--outputs-file', str(outputs), *context]
    if profile:
        command += ['--profile', profile]
    result = subprocess.run(command, cwd=INFRA)
    if result.returncode != 0:
        raise AwsError('cdk deploy failed; see the output above')
    values = {}
    for stack_outputs in json.loads(outputs.read_text()).values():
        values.update(stack_outputs)
    state.update({'profile': profile, 'region': region, 'prefix': prefix, 'deployed_at': store.now(),
                  'password_fallback': fallback, 'public': public, 'public_mcp': public_mcp,
                  'public_url': values.get('PublicUrl'), 'public_bucket': values.get('PublicBucket'),
                  'public_distribution': values.get('PublicDistribution'), 'public_mcp_url': values.get('PublicMcpUrl'),
                  'ingest_mcp_url': values.get('IngestMcpUrl'), 'query_mcp_url': values.get('QueryMcpUrl'),
                  'gallery_url': values.get('GalleryUrl'), 'render_function': values.get('RenderFunction'),
                  'handoff_table': values.get('HandoffTable')})
    save_state(workspace, state)
    return state


def rotate_access_key(workspace, key):
    state = load_state(workspace)
    if state.get('prefix') and state.get('password_fallback'):
        put_secret(f"{state['prefix']}/access-key", key, state.get('profile'), state['region'], workspace, 'Claude Context gallery key')
        return True
    return False


# --- Gallery sign-in -----------------------------------------------------------------------------------------------

HANDOFF_SECONDS = 60


def sign_in_link(workspace):
    """A single-use gallery link, valid for 60 seconds. Creating one is an IAM-authorised write to the handoff table,
    so whoever can run this with the stack's profile can sign in, and nobody else can."""
    state = load_state(workspace)
    if not state.get('handoff_table'):
        raise AwsError('This stack has no sign-in table yet. Redeploy it: context.py aws deploy --yes')
    token = secrets.token_urlsafe(32)
    item = {'id': {'S': hashlib.sha256(token.encode()).hexdigest()}, 'expires': {'N': str(int(time.time()) + HANDOFF_SECONDS)}}
    aws(['dynamodb', 'put-item', '--table-name', state['handoff_table'], '--item', json.dumps(item),
         '--condition-expression', 'attribute_not_exists(id)'], state.get('profile'), state['region'])
    return state['gallery_url'] + 'login/handoff?t=' + token


def qr(text):
    """Render a QR code in the terminal with qrencode, if it is installed."""
    if not shutil.which('qrencode'):
        return None
    return subprocess.run(['qrencode', '-t', 'ansiutf8', '-m', '1', text], capture_output=True, text=True, check=True).stdout


def revoke_sessions(workspace, config):
    """Sign out every browser: a new CloudFront key pair invalidates every cookie signed with the old one."""
    state = load_state(workspace)
    if not state.get('signing_public_key'):
        raise AwsError('No AWS gallery to revoke')
    new_signing_key(workspace, state, state['prefix'], state.get('profile'), state['region'])
    return deploy(workspace, config, state.get('profile'), state['region'], state['prefix'])


# --- Push ---------------------------------------------------------------------------------------------------------

def _batches(rows, kind):
    batch, size = [], 0
    for row in rows:
        length = len(json.dumps(row))
        if batch and (len(batch) >= BATCH_ROWS[kind] or size + length > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += length
    if batch:
        yield batch


def pending(db):
    marks = {row['key']: int(row['value']) for row in db.execute("SELECT key, value FROM meta WHERE key LIKE 'aws_pushed_%'")}
    work = {}
    for kind, sql in (
        ('messages', 'SELECT id AS mark, uuid, session_id, role, ts, text, sha256, source_path FROM messages WHERE id>? ORDER BY id'),
        ('tool_calls', 'SELECT rowid AS mark, tool_use_id, session_id, name, target_kind, target, ts FROM tool_calls WHERE rowid>? ORDER BY rowid'),
        ('urls', 'SELECT rowid AS mark, url, kind, session_id, title, observed FROM urls WHERE rowid>? ORDER BY rowid'),
    ):
        work[kind] = [dict(row) for row in db.execute(sql, (marks.get(f'aws_pushed_{kind}', 0),))]
    touched = {row['session_id'] for rows in work.values() for row in rows}
    work['sessions'] = [dict(row) for row in db.execute(
        f"SELECT id, source, kind, title, project, started_at, ended_at, model FROM sessions WHERE id IN ({','.join('?' * len(touched))})",
        sorted(touched))] if touched else []
    return work


def push(workspace, db, limit=None):
    state = load_state(workspace)
    if not state.get('ingest_mcp_url'):
        raise AwsError('No AWS stack yet. Run: context.py aws deploy --profile NAME')
    work = pending(db)
    if not any(work.values()):
        return {'status': 'up_to_date'}
    client = Mcp(state['ingest_mcp_url'], state['region'], state.get('profile'))
    sent = {kind: 0 for kind in work}
    # Sessions first, so every message's session exists in the cloud before the message does.
    for kind in ('sessions', 'messages', 'tool_calls', 'urls'):
        for batch in _batches(work[kind], kind):
            rows = [{k: v for k, v in row.items() if k != 'mark'} for row in batch]
            client.tool('context___ingest_batch', {kind: rows})
            sent[kind] += len(rows)
            if kind != 'sessions':
                db.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', (f'aws_pushed_{kind}', str(batch[-1]['mark'])))
                db.commit()
            if limit and sum(sent.values()) >= limit:
                return {'status': 'partial', 'sent': sent}
    state['pushed_at'] = store.now()
    save_state(workspace, state)
    return {'status': 'pushed', 'sent': sent}


def render_now(workspace):
    state = load_state(workspace)
    if not state.get('render_function'):
        return None
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / 'result.json'
        meta = aws(['lambda', 'invoke', '--function-name', state['render_function'], '--cli-read-timeout', '330', str(out)],
                   state.get('profile'), state['region'])
        result = json.loads(out.read_text() or 'null')
    if meta.get('FunctionError'):
        raise AwsError('Render failed: ' + json.dumps(result)[:500])
    return result


STACK_ORDER = ('Public', 'Budget', 'Gallery', 'Service', 'Storage')  # dependents first


def _empty_bucket(bucket, profile, region):
    """Delete every object version and delete marker, so a versioned bucket can be removed."""
    while True:
        page = aws(['s3api', 'list-object-versions', '--bucket', bucket, '--max-items', '1000'], profile, region, check=False)
        if not isinstance(page, dict):
            return
        doomed = [{'Key': v['Key'], 'VersionId': v['VersionId']} for v in page.get('Versions', []) + page.get('DeleteMarkers', [])]
        if not doomed:
            return
        aws(['s3api', 'delete-objects', '--bucket', bucket, '--delete', json.dumps({'Objects': doomed, 'Quiet': True})], profile, region)


def destroy(workspace, delete_data=False):
    state = load_state(workspace)
    if not state.get('prefix'):
        raise AwsError('No AWS stack recorded in this workspace')
    profile, region, prefix = state.get('profile'), state['region'], state['prefix']
    name = ''.join(part.title() for part in prefix.split('-'))
    data_bucket = None
    removed = []
    for suffix in STACK_ORDER:
        stack = name + suffix
        found = aws(['cloudformation', 'describe-stacks', '--stack-name', stack], profile, region, check=False)
        if not isinstance(found, dict):
            continue
        outputs = {o['OutputKey']: o['OutputValue'] for o in found['Stacks'][0].get('Outputs', [])}
        data_bucket = outputs.get('DataBucket', data_bucket)
        aws(['cloudformation', 'delete-stack', '--stack-name', stack], profile, region)
        aws(['cloudformation', 'wait', 'stack-delete-complete', '--stack-name', stack], profile, region)
        removed.append(stack)
    for secret in ('access-key', 'cloudfront-signing-key'):
        aws(['secretsmanager', 'delete-secret', '--secret-id', f'{prefix}/{secret}', '--recovery-window-in-days', '7'],
            profile, region, check=False)
    if delete_data and data_bucket:
        _empty_bucket(data_bucket, profile, region)
        aws(['s3api', 'delete-bucket', '--bucket', data_bucket], profile, region)
    kept = {k: state[k] for k in ('profile', 'region') if k in state}
    save_state(workspace, kept)
    return {'status': 'destroyed', 'stacks': removed, 'data_bucket': None if delete_data else data_bucket,
            'note': 'Secrets are scheduled for deletion in 7 days. ' +
                    ('The data bucket and its contents were deleted.' if delete_data else
                     'The data bucket was kept; a later deploy with the same stack name will not reuse it automatically.')}


def connect_instructions(state):
    profile = state.get('profile') or 'default'
    proxy = lambda url: ['uvx', 'mcp-proxy-for-aws@latest', url, '--service', 'bedrock-agentcore', '--region', state['region'],
                         '--profile', profile]
    return {
        'gallery': state.get('gallery_url'),
        'gallery_sign_in': 'Run `context.py aws open` (add --qr for a phone). It uses your AWS profile; there is no password'
                           + (' (a password fallback is also on)' if state.get('password_fallback') else '') + '.',
        'connect_page': (state.get('gallery_url') or '') + 'connect.html' if state.get('gallery_url') else None,
        'claude_code_query': 'claude mcp add --scope user claude-context -- ' + ' '.join(proxy(state['query_mcp_url'])),
        'claude_code_ingest': 'claude mcp add --scope user claude-context-ingest -- ' + ' '.join(proxy(state['ingest_mcp_url'])),
        'claude_desktop': {'mcpServers': {'claude-context': {'command': 'uvx', 'args': proxy(state['query_mcp_url'])[1:]}}},
        'auth': f'IAM through your AWS CLI profile "{profile}". If it uses IAM Identity Center: aws sso login --profile {profile}',
    }
