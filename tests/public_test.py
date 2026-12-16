"""The public plane: the no-auth MCP's tools over published snapshots, and the publish flow's local guarantees."""
import importlib.util
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/context-gallery/scripts'))
import context_aws  # noqa: E402
import context_publish  # noqa: E402

spec = importlib.util.spec_from_file_location('public_handler', ROOT / 'cloud/public/handler.py')
public = importlib.util.module_from_spec(spec)
spec.loader.exec_module(public)


class FakeS3:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objects):
        self.objects = objects

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey()
        return {'Body': io.BytesIO(json.dumps(self.objects[Key]).encode())}


def context(tool):
    return type('Context', (), {'client_context': type('Client', (), {'custom': {'bedrockAgentCoreToolName': 'public___' + tool}})()})()


class PublicToolsTest(unittest.TestCase):
    def setUp(self):
        public._cache.clear()
        public._s3 = FakeS3({'vocabulary/snapshot.json': {
            'experience': 'vocabulary', 'totals': {'sessions': 2, 'tokens': 9, 'distinct_words': 2},
            'by_kind': {'Claude Code': 9}, 'months': {'2026-01': 9}, 'words': [['the', 6, 2], ['plan', 3, 2]]}})

    def test_tools_answer_from_the_snapshot_only(self):
        self.assertEqual(public.handler({'limit': 1}, context('top_words'))['words'], [{'word': 'the', 'uses': 6, 'sessions': 2}])
        self.assertEqual(public.handler({'word': ' PLAN '}, context('word_usage'))['rank'], 2)
        self.assertFalse(public.handler({'word': 'secret'}, context('word_usage'))['found'])
        self.assertEqual(public.handler({}, context('vocabulary_activity'))['months'], {'2026-01': 9})
        self.assertEqual(public.handler({}, context('list_experiences')), {'experiences': []})
        with self.assertRaises(LookupError):
            public.handler({}, context('search_pages'))
        with self.assertRaises(ValueError):
            public.handler({'limit': 'all'}, context('top_words'))
        with self.assertRaises(ValueError):
            public.handler({}, context('run_sql'))

    def test_gateway_schema_lists_every_tool(self):
        self.assertEqual({tool['name'] for tool in public.gateway_tools()}, set(public.TOOLS))


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='publish '))
        self.addCleanup(shutil.rmtree, self.root)

    def test_deny_words_name_projects_but_not_generic_or_tool_folders(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE sessions (project TEXT)')
        db.executemany('INSERT INTO sessions VALUES (?)', [('/Users/someone/Code/orbit-planner',), ('/Users/someone/.claude',), (None,)])
        with mock.patch.object(Path, 'home', return_value=Path('/Users/someone')):
            words = context_publish.deny_words(db, {'publish_deny_words': ['Acme']})
        self.assertIn('orbit-planner', words)
        self.assertIn('someone', words)
        self.assertIn('acme', words)
        for generic in ('code', 'users', 'claude'):
            self.assertNotIn(generic, words)

    def test_publish_refuses_a_preview_that_changed_after_it_was_built(self):
        folder = self.root / 'public/vocabulary'
        folder.mkdir(parents=True)
        for name in context_publish.FILES:
            (folder / name).write_text('built')
        (folder / 'report.json').write_text(json.dumps({'files': context_publish.digest(folder), 'title': 'T', 'shows': []}))
        (folder / 'index.html').write_text('edited later')
        context_aws.save_state(self.root, {'public_bucket': 'b', 'region': 'us-east-1'})
        with mock.patch.object(context_aws, 'aws') as aws:
            with self.assertRaisesRegex(ValueError, 'changed after it was built'):
                context_publish.publish(self.root, 'vocabulary')
            aws.assert_not_called()

    def test_index_page_escapes_titles(self):
        page = context_publish.index_page([{'name': 'vocabulary', 'title': '<b>x</b>', 'shows': ['<i>'], 'published_at': '2026-12-16'}])
        self.assertNotIn('<b>x', page)
        self.assertNotIn('<i>', page)


if __name__ == '__main__':
    unittest.main()
