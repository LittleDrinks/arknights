from contextlib import contextmanager
import errno
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from arknights.adapter import RULES
from arknights.evaluate import evaluate
from arknights.replay import replay


class ReplayIndexTests(unittest.TestCase):
    @contextmanager
    def regulation_run(self):
        repository = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'clone', '--quiet', '--local', str(repository / 'game'),
                            str(root / 'game')], capture_output=True, check=True, timeout=30)
            shutil.copytree(repository / 'arknights', root / 'arknights',
                            ignore=shutil.ignore_patterns('_legacy', '__pycache__'))
            (root / 'node_modules').symlink_to(repository / 'node_modules', target_is_directory=True)
            strategy = root / 'leave.py'
            strategy.write_text("def play(game):\n    assert game.act({'type': 'g.leave'})['accepted']\n")
            run = evaluate(strategy, root=root, seeds=(17,), mode='solo', difficulty='NORMAL',
                           version='act3autochess@V3_1', timeout=15)
            self.assertEqual(run.summary['complete'], 1, run.summary)
            yield root, run

    def test_replay_appends_to_legacy_index_with_per_episode_rules_and_version(self):
        with self.regulation_run() as (root, run):
            agent = root / 'results/replays/public/dev/agent'
            (agent / 'episodes').mkdir(parents=True)
            historical = agent / 'episodes/historical.json'
            historical.write_text('{"meta": {"id": "historical"}}')
            original = historical.read_bytes()
            index = agent / 'index.json'
            index.write_text(json.dumps({'schema': 'arknights.bot-transitions.v1',
                'commit': '6ab2468279e926d107788f63d7fe219b85f67b4a',
                'episodes': [{'id': 'historical', 'file': 'episodes/historical.json',
                              'steps': 1, 'bytes': len(original)}]}))

            published = replay(run, root=root, serve=False, timeout=15)

            manifest = json.loads(index.read_text())
            self.assertEqual([(row['id'], row.get('commit'), row.get('version'))
                              for row in manifest['episodes']], [
                ('historical', '6ab2468279e926d107788f63d7fe219b85f67b4a', 'act2autochess'),
                (published['episode'], '3af8a386d5d6c1a2d7c74d7e288ac575b69b7ffa',
                 'act3autochess@V3_1'),
            ])
            self.assertNotIn('commit', manifest)
            self.assertNotIn('rules', manifest)
            self.assertNotIn('version', manifest)
            self.assertEqual(historical.read_bytes(), original)

    def test_wrong_viewer_season_leaves_public_index_untouched_and_allows_retry(self):
        with self.regulation_run() as (root, run):
            health = {'arknightsPreview': 1, 'rules': RULES, 'root': str(root), 'replayDir': None,
                      'version': 'act2autochess'}

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path != '/healthz':
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(health).encode())

                def log_message(self, *args):
                    pass

            with HTTPServer(('127.0.0.1', 0), Handler) as viewer:
                thread = threading.Thread(target=viewer.serve_forever, daemon=True)
                thread.start()
                try:
                    with patch.dict(os.environ, {'ARK_GAME_VERSION': 'act1autochess'}):
                        port = viewer.server_port
                        with self.assertRaisesRegex(RuntimeError, 'occupied'):
                            replay(run, root=root, port=port, timeout=15)
                        public = root / 'results/replays/public'
                        self.assertFalse(public.exists())

                        health['version'] = 'act3autochess@V3_1'
                        published = replay(run, root=root, port=port, timeout=15)

                    self.assertEqual(published['url'], f"http://127.0.0.1:{port}/?replay={published['episode']}")
                    index = json.loads((public / 'dev/agent/index.json').read_text())
                    self.assertEqual([(row['id'], row['version']) for row in index['episodes']],
                                     [(published['episode'], 'act3autochess@V3_1')])
                finally:
                    viewer.shutdown()
                    thread.join()

    def test_killed_publisher_releases_lock_and_retry_reuses_inode(self):
        with self.regulation_run() as (root, run):
            index = root / 'results/replays/public/dev/agent/index.json'
            index.parent.mkdir(parents=True)
            original = b'{"schema":"arknights.bot-transitions.v1","episodes":[]}\n'
            index.write_bytes(original)
            script = '''
import os, signal, sys
from pathlib import Path
from arknights.replay import replay

root, run, index = map(Path, sys.argv[1:])
original_open = Path.open
def stop_at_index(filepath, *args, **kwargs):
    if filepath == index:
        os.kill(os.getpid(), signal.SIGKILL)
    return original_open(filepath, *args, **kwargs)

Path.open = stop_at_index
replay(run, root=root, serve=False)
'''
            child = subprocess.run([sys.executable, '-B', '-c', script, str(root), str(run.path), str(index)],
                                   capture_output=True)
            self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr.decode())
            self.assertEqual(index.read_bytes(), original)
            lock = root / 'results/replays/.publish.lock'
            inode = lock.stat().st_ino
            published = replay(run, root=root, serve=False)
            self.assertEqual(lock.stat().st_ino, inode)
            self.assertEqual([row['id'] for row in json.loads(index.read_bytes())['episodes']],
                             [published['episode']])

    def test_retry_publishes_the_same_logical_replay_once(self):
        with self.regulation_run() as (root, run):
            live = root / 'results/replays/public/dev'
            first = replay(run, root=root, serve=False)
            before = {path.relative_to(live): path.read_bytes() for path in live.rglob('*') if path.is_file()}

            retry = replay(run, root=root, serve=False)

            self.assertEqual(retry['episode'], first['episode'])
            self.assertEqual(retry['url'], first['url'])
            self.assertEqual({path.relative_to(live): path.read_bytes() for path in live.rglob('*')
                              if path.is_file()}, before)
            receipt = json.loads((Path(retry['path']) / 'bundle/publication.json').read_bytes())
            self.assertEqual(receipt['episodes'], [first['episode']])
            self.assertEqual(receipt['totalEpisodes'], 1)

    def test_partial_artifact_write_removes_all_new_public_files(self):
        with self.regulation_run() as (root, run):
            live = root / 'results/replays/public/dev'
            original_open = Path.open

            @contextmanager
            def fail_after_partial_write(filepath, args, kwargs):
                with original_open(filepath, *args, **kwargs) as stream:
                    write = stream.write

                    def fail(data):
                        write(data[:16])
                        stream.flush()
                        raise OSError(errno.ENOSPC, 'injected artifact write failure')

                    with patch.object(stream, 'write', fail):
                        yield stream

            def open_with_fault(filepath, *args, **kwargs):
                if filepath.parent == live / 'agent/episodes' and args == ('xb',):
                    return fail_after_partial_write(filepath, args, kwargs)
                return original_open(filepath, *args, **kwargs)

            with patch.object(Path, 'open', open_with_fault):
                with self.assertRaisesRegex(OSError, 'injected artifact write failure'):
                    replay(run, root=root, serve=False)

            self.assertEqual([path for path in live.rglob('*') if path.is_file()], [])
            published = replay(run, root=root, serve=False)
            index = json.loads((live / 'agent/index.json').read_bytes())
            self.assertEqual([row['id'] for row in index['episodes']], [published['episode']])

    def test_index_and_receipt_failures_restore_original_bytes_and_absence(self):
        with self.regulation_run() as (root, run):
            replays = root / 'results/replays'
            live = replays / 'public/dev'
            agent = live / 'agent/index.json'
            recordings = live / 'recordings/index.json'
            replace = os.replace
            fsync = os.fsync

            def index_bytes():
                return tuple(path.read_bytes() if path.exists() else None for path in (agent, recordings))

            for failure in ('agent index replace', 'receipt replace', 'receipt staging'):
                with self.subTest(failure=failure):
                    shutil.rmtree(live, ignore_errors=True)
                    if failure != 'agent index replace':
                        agent.parent.mkdir(parents=True)
                        agent.write_bytes(b'{ "schema": "arknights.bot-transitions.v1", "episodes": [] }\n')
                        if failure == 'receipt replace':
                            recordings.parent.mkdir(parents=True)
                            recordings.write_bytes(b'[  ]\n')
                    before = index_bytes()
                    bundles = set(replays.glob('*/bundle'))
                    failures = []

                    def replace_with_fault(source, target):
                        if not failures and ((failure == 'agent index replace' and target == agent) or
                            (failure == 'receipt replace' and Path(target).name == 'publication.json')):
                            failures.append(failure)
                            raise OSError(errno.EIO, 'injected publication failure')
                        return replace(source, target)

                    def fsync_with_fault(fd):
                        filename = Path(os.readlink(f'/proc/self/fd/{fd}')).name
                        if failure == 'receipt staging' and filename.startswith('publication.json.'):
                            self.assertEqual(index_bytes(), before)
                            failures.append(failure)
                            raise OSError(errno.ENOSPC, 'injected publication failure')
                        return fsync(fd)

                    with patch.object(os, 'replace', replace_with_fault), patch.object(os, 'fsync', fsync_with_fault):
                        with self.assertRaisesRegex(OSError, 'injected publication failure'):
                            replay(run, root=root, serve=False)

                    self.assertEqual(failures, [failure])
                    self.assertEqual(index_bytes(), before)
                    self.assertEqual({path for path in live.rglob('*') if path.is_file()},
                                     {path for path in (agent, recordings) if path.exists()})
                    failed, = set(replays.glob('*/bundle')) - bundles
                    self.assertFalse((failed / 'publication.json').exists())
                    self.assertFalse((failed / 'indexes-before.json').exists())
                    self.assertEqual(list(failed.glob('*.tmp')), [])

            published = replay(run, root=root, serve=False)
            self.assertEqual([row['id'] for row in json.loads(agent.read_bytes())['episodes']],
                             [published['episode']])
