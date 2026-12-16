"""Context layer tests on synthetic transcripts. Run: python3 -m unittest discover -s tests -p 'context_test.py'"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/context-gallery/scripts'
sys.path.insert(0, str(SCRIPTS))
import context_queries as queries  # noqa: E402
import context_secret as secret_store  # noqa: E402
import context_server  # noqa: E402
import context_store as store  # noqa: E402


def line(**entry):
    return json.dumps(entry) + '\n'


def code_transcript(folder, session='s-1', cwd='/work/alpha', start=0):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'{session}.jsonl'
    stamp = lambda n: f'2026-12-01T10:00:{n:02d}Z'
    rows = [
        line(type='custom-title', customTitle='Alpha planning', sessionId=session),
        line(type='user', uuid=f'{session}-u1', sessionId=session, cwd=cwd, timestamp=stamp(start + 1),
             message={'role': 'user', 'content': 'Plan the orbit <system-reminder>ignore me</system-reminder> layout'}),
        line(type='assistant', uuid=f'{session}-a1', sessionId=session, cwd=cwd, timestamp=stamp(start + 2),
             message={'role': 'assistant', 'model': 'claude-test', 'content': [
                 {'type': 'thinking', 'thinking': 'private'},
                 {'type': 'text', 'text': 'The orbit uses key AKIAABCDEFGHIJKLMNOP and token=supersecretvalue1'},
                 {'type': 'tool_use', 'id': f'{session}-t1', 'name': 'Read', 'input': {'file_path': '/work/alpha/a.py'}},
                 {'type': 'tool_use', 'id': f'{session}-t2', 'name': 'WebSearch', 'input': {'query': 'orbit'}},
                 {'type': 'tool_use', 'id': f'{session}-t3', 'name': 'Bash', 'input': {'command': 'echo secret'}}]}),
        line(type='user', uuid=f'{session}-u2', sessionId=session, cwd=cwd, timestamp=stamp(start + 3),
             toolUseResult={'query': 'orbit', 'results': [{'tool_use_id': f'{session}-t2', 'content': [
                 {'title': 'Orbit', 'url': 'https://en.wikipedia.org/wiki/Orbit'}]}, 'summary text']},
             message={'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': f'{session}-t2', 'content': 'x'}]}),
        line(type='user', uuid=f'{session}-meta', isMeta=True, sessionId=session, cwd=cwd, timestamp=stamp(start + 4),
             message={'role': 'user', 'content': 'meta message'}),
        line(type='assistant', uuid=f'{session}-side', isSidechain=True, sessionId=session, cwd=cwd, timestamp=stamp(start + 5),
             message={'role': 'assistant', 'content': [{'type': 'text', 'text': 'subagent text'}]}),
    ]
    path.write_text(''.join(rows))
    return path


def export_zip(path):
    rows = [{'uuid': 'chat-1', 'name': 'Desktop chat', 'created_at': '2026-11-01T09:00:00Z', 'chat_messages': [
        {'uuid': 'm1', 'sender': 'human', 'created_at': '2026-11-01T09:00:01Z', 'text': 'hello orbit', 'content': []},
        {'uuid': 'm2', 'sender': 'assistant', 'created_at': '2026-11-01T09:00:02Z', 'content': [
            {'type': 'text', 'text': 'hello sky'},
            {'type': 'tool_result', 'name': 'web_search', 'content': [{'url': 'https://en.wikipedia.org/wiki/Sky', 'title': 'Sky'}]}]}]}]
    with ZipFile(path, 'w') as archive:
        archive.writestr('conversations.json', json.dumps(rows))
    return path


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='context test '))
        self.code = self.root / 'claude/projects'
        self.desktop = self.root / 'desktop'
        self.db = store.connect(self.root / 'context.db')
        self.config = store.load_config(self.root)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.root)

    def test_ingest_extracts_text_tools_and_urls_with_redaction(self):
        path = code_transcript(self.code / '-work-alpha')
        self.assertEqual(store.ingest_transcript(self.db, path, 'code', self.config), 2)
        texts = [r['text'] for r in self.db.execute('SELECT text FROM messages ORDER BY ts')]
        self.assertEqual(texts[0], 'Plan the orbit  layout')
        self.assertNotIn('AKIA', texts[1])
        self.assertNotIn('supersecretvalue1', texts[1])
        self.assertNotIn('private', ' '.join(texts))
        self.assertNotIn('subagent text', ' '.join(texts))
        tools = {r['name']: (r['target_kind'], r['target']) for r in self.db.execute('SELECT * FROM tool_calls')}
        self.assertEqual(tools['Read'], ('file', '/work/alpha/a.py'))
        self.assertEqual(tools['Bash'], (None, None))
        session = self.db.execute('SELECT * FROM sessions').fetchone()
        self.assertEqual((session['title'], session['project'], session['model']), ('Alpha planning', '/work/alpha', 'claude-test'))
        self.assertEqual(self.db.execute("SELECT url FROM urls WHERE kind='search'").fetchone()[0], 'https://en.wikipedia.org/wiki/Orbit')

    def test_incremental_reads_only_appended_complete_lines(self):
        path = code_transcript(self.code / '-work-alpha')
        store.ingest_transcript(self.db, path, 'code', self.config)
        self.assertEqual(store.ingest_transcript(self.db, path, 'code', self.config), 0)
        with open(path, 'a') as handle:
            handle.write(line(type='user', uuid='late', sessionId='s-1', cwd='/work/alpha', timestamp='2026-12-01T11:00:00Z',
                              message={'role': 'user', 'content': 'appended later'}))
            handle.write('{"type":"user","partial')
        self.assertEqual(store.ingest_transcript(self.db, path, 'code', self.config), 1)
        with open(path, 'a') as handle:
            handle.write('":1}\n')
        self.assertEqual(store.ingest_transcript(self.db, path, 'code', self.config), 0)
        self.assertEqual(self.db.execute('SELECT ended_at FROM sessions').fetchone()[0], '2026-12-01T11:00:00Z')

    def test_rewritten_file_is_reread_without_duplicates(self):
        path = code_transcript(self.code / '-work-alpha')
        store.ingest_transcript(self.db, path, 'code', self.config)
        path.unlink()
        code_transcript(self.code / '-work-alpha')
        self.assertEqual(store.ingest_transcript(self.db, path, 'code', self.config), 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 2)

    def test_excluded_projects_are_skipped(self):
        path = code_transcript(self.code / '-tmp-x', cwd='/tmp/x')
        self.assertEqual(store.ingest_transcript(self.db, path, 'code', self.config), 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 0)

    def test_backfill_labels_desktop_and_cowork_sessions(self):
        code_transcript(self.code / '-work-alpha', session='plain')
        code_transcript(self.code / '-work-beta', session='desk', cwd='/work/beta')
        meta = self.desktop / 'claude-code-sessions/acct/org'
        meta.mkdir(parents=True)
        (meta / 'local_1.json').write_text(json.dumps({'cliSessionId': 'desk', 'title': 'From desktop', 'emailAddress': 'x'}))
        cowork = self.desktop / 'local-agent-mode-sessions/acct/org/abcd/.claude/projects/session'
        code_transcript(cowork, session='cw', cwd='/sessions/cw')
        survey = store.survey(self.code, self.desktop)
        self.assertEqual({k: v['transcripts'] for k, v in survey.items()}, {'code': 2, 'cowork': 1})
        store.backfill(self.db, self.config, self.code, self.desktop)
        sources = {r['id']: r['source'] for r in self.db.execute('SELECT id, source FROM sessions')}
        self.assertEqual(sources, {'plain': 'code', 'desk': 'desktop-code', 'cw': 'cowork'})
        self.assertEqual(self.db.execute("SELECT title FROM sessions WHERE id='desk'").fetchone()[0], 'Alpha planning')

    def test_export_and_gallery_materialisation(self):
        code_transcript(self.code / '-work-alpha')
        store.backfill(self.db, self.config, self.code, self.desktop)
        archive = export_zip(self.root / 'export.zip')
        self.assertEqual(store.ingest_export(self.db, [archive]), 2)
        self.assertEqual(store.ingest_export(self.db, [archive]), 0)
        result = store.materialize(self.db, self.root)
        sessions = json.loads((self.root / 'data/sessions.json').read_text())
        self.assertEqual(result['sessions'], 2)
        self.assertEqual({s['kind'] for s in sessions}, {'Claude Code', 'Claude'})
        pages = json.loads((self.root / 'data/search-results.json').read_text())
        self.assertEqual(sorted(p['url'] for p in pages), ['https://en.wikipedia.org/wiki/Orbit', 'https://en.wikipedia.org/wiki/Sky'])

    def test_queries(self):
        code_transcript(self.code / '-work-alpha')
        store.backfill(self.db, self.config, self.code, self.desktop)
        found = queries.search_sessions(self.db, {'query': 'orbit'})['results']
        self.assertEqual(found[0]['session_id'], 's-1')
        self.assertIn('[orbit]', found[0]['snippet'].lower())
        self.assertEqual(found[0]['citation']['source'], 'code')
        self.assertEqual(queries.search_sessions(self.db, {'query': '"); DROP TABLE messages; --'})['results'], [])
        self.assertEqual(queries.get_session(self.db, {'session_id': 's-1'})['files'][0]['target'], '/work/alpha/a.py')
        self.assertEqual(queries.list_projects(self.db, {})['projects'][0]['project'], '/work/alpha')
        self.assertEqual(queries.project_timeline(self.db, {'project': '/work/alpha'})['sessions'][0]['files'], 1)
        vocabulary = queries.search_vocabulary(self.db, {'word': 'orbit'})
        self.assertEqual((vocabulary['you']['messages'], vocabulary['claude']['messages']), (1, 1))
        self.assertEqual(queries.find_urls(self.db, {'query': 'Orbit'})['urls'][0]['kinds'], 'search')
        with self.assertRaises(LookupError):
            queries.get_session(self.db, {'session_id': 'missing'})


class ServerTest(unittest.TestCase):
    KEY = 'correct horse battery staple'

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix='context server '))
        db = store.connect(cls.root / 'context.db')
        path = code_transcript(cls.root / 'projects/-work-alpha')
        store.ingest_transcript(db, path, 'code', store.load_config(cls.root))
        db.close()
        (cls.root / 'experiences').mkdir()
        (cls.root / 'experiences/index.html').write_text('<h1>gallery</h1>')
        (cls.root / 'secret.txt').write_text('outside')
        cls.server = context_server.make_server(cls.root, cls.root / 'context.db', secret_store.Verifier(cls.KEY), 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.root)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = {'Host': f'127.0.0.1:{self.port}', **(headers or {})}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def mcp(self, method, params=None, key=KEY):
        body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})
        response, data = self.request('POST', '/mcp', body, {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
        return response.status, json.loads(data) if data else None

    def test_everything_but_login_requires_the_key(self):
        response, _ = self.request('GET', '/experiences/index.html')
        self.assertEqual((response.status, response.getheader('Location')), (303, '/login'))
        self.assertEqual(self.request('GET', '/api/stats')[0].status, 401)
        self.assertEqual(self.mcp('tools/list', key='wrong key value')[0], 401)
        self.assertEqual(self.request('GET', '/login')[0].status, 200)

    def test_login_cookie_unlocks_the_gallery_and_logout_ends_it(self):
        response, _ = self.request('POST', '/login', 'key=wrong+password+here', {'Content-Type': 'application/x-www-form-urlencoded'})
        self.assertEqual(response.status, 401)
        response, _ = self.request('POST', '/login', 'key=' + urllib.parse.quote_plus(self.KEY), {'Content-Type': 'application/x-www-form-urlencoded'})
        self.assertEqual(response.status, 303)
        cookie = response.getheader('Set-Cookie')
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        jar = {'Cookie': cookie.split(';')[0]}
        response, data = self.request('GET', '/experiences/index.html', headers=jar)
        self.assertEqual((response.status, data), (200, b'<h1>gallery</h1>'))
        self.assertEqual(self.request('GET', '/api/projects', headers=jar)[0].status, 200)
        self.request('POST', '/logout', headers=jar)
        self.assertEqual(self.request('GET', '/experiences/index.html', headers=jar)[0].status, 303)

    def test_sign_in_link_needs_the_key_works_once_and_expires(self):
        self.assertEqual(self.request('POST', '/login/handoff')[0].status, 401)
        response, data = self.request('POST', '/login/handoff', headers={'Authorization': f'Bearer {self.KEY}'})
        link = json.loads(data)['path']
        self.assertTrue(link.startswith('/login/handoff?t='))
        response, _ = self.request('GET', link)
        self.assertEqual((response.status, response.getheader('Referrer-Policy')), (303, 'no-referrer'))
        jar = {'Cookie': response.getheader('Set-Cookie').split(';')[0]}
        self.assertEqual(self.request('GET', '/experiences/index.html', headers=jar)[0].status, 200)
        self.assertEqual(self.request('GET', link)[0].status, 401)  # single use
        self.assertEqual(self.request('GET', '/login/handoff?t=made-up')[0].status, 401)
        _, data = self.request('POST', '/login/handoff', headers={'Authorization': f'Bearer {self.KEY}'})
        stale = json.loads(data)['path']
        with self.server.state.lock:
            self.server.state.handoffs = {k: 0 for k in self.server.state.handoffs}
        self.assertEqual(self.request('GET', stale)[0].status, 401)

    def test_static_files_stay_inside_the_allowed_folders(self):
        auth = {'Authorization': f'Bearer {self.KEY}'}
        self.assertEqual(self.request('GET', '/experiences/../secret.txt', headers=auth)[0].status, 404)
        self.assertEqual(self.request('GET', '/experiences/%2e%2e/secret.txt', headers=auth)[0].status, 404)
        self.assertEqual(self.request('GET', '/context.db', headers=auth)[0].status, 404)

    def test_refused_post_body_does_not_leak_into_the_next_request(self):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        connection.request('POST', '/login', body='key=abcdefghijklmnop', headers={'Host': f'127.0.0.1:{self.port}', 'Origin': 'http://evil.example'})
        self.assertEqual(connection.getresponse().read() and 403, 403)
        connection.request('GET', '/login', headers={'Host': f'127.0.0.1:{self.port}'})
        self.assertEqual(connection.getresponse().status, 200)
        connection.close()

    def test_foreign_host_and_origin_are_refused(self):
        auth = {'Authorization': f'Bearer {self.KEY}'}
        self.assertEqual(self.request('GET', '/api/stats', headers={**auth, 'Host': 'evil.example'})[0].status, 403)
        self.assertEqual(self.request('POST', '/mcp', '{}', {**auth, 'Origin': 'http://evil.example'})[0].status, 403)

    def test_mcp_handshake_and_tools(self):
        status, reply = self.mcp('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't'}})
        self.assertEqual((status, reply['result']['protocolVersion']), (200, '2025-06-18'))
        response, _ = self.request('POST', '/mcp', json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
                                   {'Authorization': f'Bearer {self.KEY}'})
        self.assertEqual(response.status, 202)
        names = {tool['name'] for tool in self.mcp('tools/list')[1]['result']['tools']}
        self.assertEqual(names, set(queries.TOOLS))
        result = self.mcp('tools/call', {'name': 'search_sessions', 'arguments': {'query': 'orbit'}})[1]['result']
        self.assertEqual(result['structuredContent']['results'][0]['title'], 'Alpha planning')
        error = self.mcp('tools/call', {'name': 'get_session', 'arguments': {'session_id': 'nope'}})[1]['result']
        self.assertTrue(error['isError'])
        self.assertEqual(self.mcp('tools/call', {'name': 'drop_everything'})[1]['error']['code'], -32602)


class CliTest(unittest.TestCase):
    def test_init_hook_and_rebuild_rotate_the_key(self):
        root = Path(tempfile.mkdtemp(prefix='context cli '))
        self.addCleanup(shutil.rmtree, root)
        env = {**os.environ, 'HOME': str(root / 'home'), 'PYTHONDONTWRITEBYTECODE': '1'}
        workspace = root / 'workspace'
        cli = lambda *args, stdin=None: subprocess.run([sys.executable, str(SCRIPTS / 'context.py'), *args, '--workspace', str(workspace)],
                                                       input=stdin, capture_output=True, text=True, env=env, check=True).stdout
        # Before init, the hook is a silent no-op and leaves nothing behind.
        subprocess.run([sys.executable, str(SCRIPTS / 'context.py'), 'hook', '--workspace', str(workspace)],
                       input='{"transcript_path": "/nope"}', capture_output=True, text=True, env=env, check=True)
        self.assertFalse(workspace.exists())
        first = json.loads(cli('init', '--backend', 'file', '--port', '0'))['key']
        self.assertEqual(cli('key').strip(), first)
        self.assertEqual(oct((workspace / '.access-key').stat().st_mode & 0o777), '0o600')
        transcript = code_transcript(root / 'home/.claude/projects/-work-alpha')
        subprocess.run([sys.executable, str(SCRIPTS / 'context.py'), 'hook', '--workspace', str(workspace)],
                       input=json.dumps({'transcript_path': str(transcript)}), text=True, env=env, check=True)
        for _ in range(50):
            if json.loads(cli('status'))['messages'] == 2:
                break
            time.sleep(0.1)
        self.assertEqual(json.loads(cli('status'))['messages'], 2)
        cli('rebuild', '--new-password', '--password-stdin', stdin='a brand new password\n')
        try:
            self.assertEqual(cli('key').strip(), 'a brand new password')
            port = json.loads((workspace / '.server.json').read_text())['port']
            for key, expected in [(first, 401), ('a brand new password', 200)]:
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
                connection.request('GET', '/api/stats', headers={'Authorization': f'Bearer {key}'})
                self.assertEqual(connection.getresponse().status, expected)
                connection.close()
            self.assertEqual(json.loads(cli('status'))['messages'], 2)
        finally:
            cli('stop')


class SetupTest(unittest.TestCase):
    def test_first_run_from_scratch_needs_consent_then_opens_without_a_password(self):
        root = Path(tempfile.mkdtemp(prefix='context setup '))
        self.addCleanup(shutil.rmtree, root)
        env = {**os.environ, 'HOME': str(root / 'home'), 'PYTHONDONTWRITEBYTECODE': '1', 'CLAUDE_CONTEXT_SECRET_BACKEND': 'file',
               'BROWSER': 'true', 'PATH': os.environ['PATH']}
        workspace = root / 'workspace'
        cli = lambda *args, check=True: subprocess.run([sys.executable, str(SCRIPTS / 'context.py'), *args, '--workspace', str(workspace)],
                                                       capture_output=True, text=True, env=env, check=check)
        code_transcript(root / 'home/.claude/projects/-work-alpha')
        survey = json.loads(cli('setup', '--survey').stdout)
        self.assertEqual(survey['would_read']['code']['transcripts'], 1)
        self.assertFalse(workspace.joinpath('context.db').exists())  # a survey reads nothing and stores nothing
        refused = cli('setup', '--local', check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('--consent', refused.stdout + refused.stderr)
        cli('setup', '--consent')
        try:
            report = json.loads(cli('setup', '--local').stdout.split('\n}\n', 1)[1])
            done = {step['step']: step['done'] for step in report['steps']}
            self.assertTrue(done['consent'] and done['local'])
            self.assertFalse(done['aws'])
            self.assertEqual(report['next']['step'], 'capture')
            self.assertNotIn('key', cli('status').stdout.lower().replace('secret_backend', ''))
            archive = Path(json.loads(cli('export', '--output', str(root / 'out.zip')).stdout)['archive'])
            self.assertEqual(oct(archive.stat().st_mode & 0o777), '0o600')
            import zipfile
            with zipfile.ZipFile(archive) as bundle:
                self.assertEqual(sorted(bundle.namelist()), ['context.db', 'context.json', 'setup.json'])
                self.assertNotIn(b'.access-key', bundle.read('context.json'))
        finally:
            cli('stop')


if __name__ == '__main__':
    unittest.main()
