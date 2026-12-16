"""Where the stack's access key lives. The key unlocks both the browser gallery and the MCP endpoint.

Backends: macOS Keychain (default on a Mac), AWS Secrets Manager (opt-in, needs AWS credentials), and a 0600 file
(tests and machines without either). Secrets go to child processes on stdin, never in argv.
"""
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MIN_LENGTH = 12
TAG = {'Key': 'project', 'Value': 'claude-context'}


def generate():
    return secrets.token_urlsafe(24)


def validate(key):
    if not isinstance(key, str) or len(key) < MIN_LENGTH or any(ch in key for ch in '\r\n\0'):
        raise ValueError(f'The password must be at least {MIN_LENGTH} characters on one line')
    return key


def default_backend():
    if os.environ.get('CLAUDE_CONTEXT_SECRET_BACKEND') in ('keychain', 'aws', 'file'):
        return os.environ['CLAUDE_CONTEXT_SECRET_BACKEND']
    return 'keychain' if sys.platform == 'darwin' and shutil.which('security') else 'file'


def _run(argv, stdin=None):
    result = subprocess.run(argv, input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f'{argv[0]} failed: ' + (result.stderr.strip().splitlines() or ['no output'])[-1])
    return result.stdout


def _aws(config, *args):
    argv = ['aws', *args, '--region', config.get('aws_region', 'us-east-1'), '--output', 'json']
    if config.get('aws_profile'):
        argv += ['--profile', config['aws_profile']]
    return argv


def store(config, workspace, key):
    backend, name = config['secret_backend'], config['secret_name']
    validate(key)
    if backend == 'file':
        path = Path(workspace) / '.access-key'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as handle:
            handle.write(key)
    elif backend == 'keychain':
        quoted = '"' + key.replace('\\', '\\\\').replace('"', '\\"') + '"'
        _run(['security', '-i'], f'add-generic-password -U -a claude-context -s "{name}" -w {quoted}\n')
    elif backend == 'aws':
        # The value is passed through a 0600 temporary file so it never appears in the process list.
        with tempfile.NamedTemporaryFile('w', delete=False, dir=workspace, prefix='.secret-') as handle:
            handle.write(key)
        try:
            os.chmod(handle.name, 0o600)
            value = 'file://' + handle.name
            try:
                _run(_aws(config, 'secretsmanager', 'describe-secret', '--secret-id', name))
                _run(_aws(config, 'secretsmanager', 'put-secret-value', '--secret-id', name, '--secret-string', value))
            except RuntimeError as error:
                if 'ResourceNotFound' not in str(error):
                    raise
                _run(_aws(config, 'secretsmanager', 'create-secret', '--name', name, '--secret-string', value,
                          '--description', 'Access key for a local Claude context stack', '--tags', json.dumps([TAG])))
        finally:
            os.unlink(handle.name)
    else:
        raise ValueError('Unknown secret backend ' + backend)


def load(config, workspace):
    backend, name = config['secret_backend'], config['secret_name']
    if backend == 'file':
        return (Path(workspace) / '.access-key').read_text()
    if backend == 'keychain':
        return _run(['security', 'find-generic-password', '-a', 'claude-context', '-s', name, '-w']).rstrip('\n')
    if backend == 'aws':
        return json.loads(_run(_aws(config, 'secretsmanager', 'get-secret-value', '--secret-id', name)))['SecretString']
    raise ValueError('Unknown secret backend ' + backend)


class Verifier:
    """Holds only a salted scrypt hash of the key. Accepted bearer digests are cached to keep MCP calls cheap."""

    def __init__(self, key):
        self._salt = secrets.token_bytes(16)
        self._hash = self._derive(key)
        self._accepted = set()

    def _derive(self, candidate):
        return hashlib.scrypt(candidate.encode(), salt=self._salt, n=2 ** 14, r=8, p=1)

    def check(self, candidate):
        if not isinstance(candidate, str) or not candidate:
            return False
        digest = hashlib.sha256(candidate.encode()).digest()
        if digest in self._accepted:
            return True
        if hmac.compare_digest(self._derive(candidate), self._hash):
            self._accepted.add(digest)
            return True
        return False
