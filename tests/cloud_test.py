"""Offline tests for the AWS pieces: SigV4, the ingest and query handlers, and push batching end to end."""
import datetime as dt
import importlib.util
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/context-gallery/scripts'))
import context_aws  # noqa: E402
import context_store as store  # noqa: E402
from context_test import code_transcript  # noqa: E402


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, **_):
        self.objects[Key] = Body


class FakeAthena:
    def __init__(self, rows=None):
        self.queries, self.rows = [], rows or []

    def start_query_execution(self, **kwargs):
        self.queries.append(kwargs)
        return {'QueryExecutionId': 'q1'}

    def get_query_execution(self, **_):
        return {'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}

    def get_paginator(self, _):
        rows = self.rows
        header = list(rows[0]) if rows else ['x']
        page = {'ResultSet': {'Rows': [{'Data': [{'VarCharValue': h} for h in header]}] +
                              [{'Data': [{'VarCharValue': r[h]} for h in header]} for r in rows]}}
        return types.SimpleNamespace(paginate=lambda **_: [page])


def load_handler(folder, client):
    sys.modules['boto3'] = types.SimpleNamespace(client=lambda *_: client)
    spec = importlib.util.spec_from_file_location(f'{folder}_handler', ROOT / 'cloud' / folder / 'handler.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SigV4Test(unittest.TestCase):
    def test_matches_the_published_aws_example(self):
        # https://docs.aws.amazon.com/IAM/latest/UserGuide/create-signed-request.html (IAM ListUsers example)
        headers = context_aws.sign('GET', 'https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08', b'', 'us-east-1', 'iam',
                                   'AKIDEXAMPLE', 'wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY',
                                   now=dt.datetime(2015, 8, 30, 12, 36, tzinfo=dt.timezone.utc),
                                   headers={'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'})
        self.assertTrue(headers['authorization'].endswith(
            'Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7'))


class IngestHandlerTest(unittest.TestCase):
    def setUp(self):
        self.s3 = FakeS3()
        self.handler = load_handler('ingest', self.s3)
        import os
        os.environ.update({'DATA_BUCKET': 'bucket', 'STACK_NAME': 'claude-context'})

    def test_validates_and_writes_content_addressed_batches(self):
        row = {'uuid': 'u1', 'session_id': 's', 'role': 'user', 'ts': '2026-01-01', 'text': 'hi', 'sha256': 'x', 'source_path': None}
        first = self.handler.handler({'messages': [row]}, None)
        self.handler.handler({'messages': [row]}, None)
        self.assertEqual(first['written'], {'messages': 1})
        self.assertEqual(len(self.s3.objects), 1)  # the same batch lands on the same key
        stored = json.loads(next(iter(self.s3.objects.values())).decode())
        self.assertEqual(stored['text'], 'hi')
        for bad in ({'messages': [{**row, 'role': 'system'}]}, {'messages': [{**row, 'text': 5}]}, {'messages': 'nope'},
                    {'urls': [{}] * 5001}):
            with self.assertRaises(ValueError):
                self.handler.handler(bad, None)

    def test_unknown_fields_are_dropped(self):
        row = {'url': 'https://x', 'kind': 'search', 'session_id': 's', 'title': None, 'observed': 't', 'extra': 'secret'}
        self.handler.handler({'urls': [row]}, None)
        self.assertNotIn('extra', next(iter(self.s3.objects.values())).decode())


class QueryHandlerTest(unittest.TestCase):
    def test_user_input_reaches_athena_only_as_quoted_parameters(self):
        athena = FakeAthena()
        handler = load_handler('query', athena)
        import os
        os.environ.update({'WORKGROUP': 'wg', 'DATABASE': 'db'})
        context = types.SimpleNamespace(client_context=types.SimpleNamespace(custom={'bedrockAgentCoreToolName': 'context___search_sessions'}))
        handler.handler({'query': "orbit'; DROP TABLE x; --", 'project': "/a'b"}, context)
        query = athena.queries[-1]
        self.assertNotIn('DROP', query['QueryString'])
        self.assertNotIn("/a'b", query['QueryString'])
        self.assertIn("'/a''b'", query['ExecutionParameters'])
        self.assertIn("'drop'", query['ExecutionParameters'])
        with self.assertRaises(ValueError):
            handler.handler({}, types.SimpleNamespace(client_context=types.SimpleNamespace(custom={'bedrockAgentCoreToolName': 'context___nope'})))


class PushTest(unittest.TestCase):
    def test_push_sends_sessions_first_batches_and_resumes(self):
        root = Path(tempfile.mkdtemp(prefix='push test '))
        self.addCleanup(shutil.rmtree, root)
        db = store.connect(root / 'context.db')
        self.addCleanup(db.close)
        store.ingest_transcript(db, code_transcript(root / 'projects/-work-alpha'), 'code', store.load_config(root))
        context_aws.save_state(root, {'ingest_mcp_url': 'https://gw.example/mcp', 'region': 'us-east-1', 'profile': 'p'})
        s3 = FakeS3()
        ingest = load_handler('ingest', s3)
        import os
        os.environ.update({'DATA_BUCKET': 'bucket', 'STACK_NAME': 'claude-context'})
        calls = []

        class FakeMcp:
            def __init__(self, *args):
                pass

            def tool(self, name, arguments):
                calls.append((name, sorted(arguments)))
                return ingest.handler(arguments, None)

        original, context_aws.Mcp = context_aws.Mcp, FakeMcp
        self.addCleanup(setattr, context_aws, 'Mcp', original)
        result = context_aws.push(root, db)
        self.assertEqual(result['sent'], {'messages': 2, 'tool_calls': 3, 'urls': 1, 'sessions': 1})
        self.assertEqual(calls[0], ('context___ingest_batch', ['sessions']))
        self.assertEqual(context_aws.push(root, db), {'status': 'up_to_date'})
        kinds = sorted(key.split('/')[1] for key in s3.objects)
        self.assertEqual(kinds, ['messages', 'sessions', 'tool_calls', 'urls'])

    def test_batches_respect_row_and_byte_limits(self):
        rows = [{'text': 'x' * 1000}] * 2000
        batches = list(context_aws._batches(rows, 'messages'))
        self.assertTrue(all(len(b) <= 500 for b in batches))
        self.assertTrue(all(len(json.dumps(b)) <= context_aws.BATCH_BYTES + 2000 for b in batches))
        self.assertEqual(sum(len(b) for b in batches), 2000)


class ConnectTest(unittest.TestCase):
    def test_instructions_use_the_cli_profile_and_never_a_secret(self):
        out = context_aws.connect_instructions({'region': 'eu-west-1', 'profile': 'work', 'query_mcp_url': 'https://q/mcp',
                                                'ingest_mcp_url': 'https://i/mcp', 'gallery_url': 'https://g/'})
        self.assertIn('--profile work', out['claude_code_query'])
        self.assertIn('--service bedrock-agentcore', out['claude_code_query'])
        self.assertEqual(out['connect_page'], 'https://g/connect.html')


if __name__ == '__main__':
    unittest.main()
