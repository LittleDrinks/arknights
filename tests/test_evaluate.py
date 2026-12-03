"""Bounded unittest integration checks; no training or production game writes."""
import hashlib
import json
import os
from pathlib import Path
import py_compile
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from arknights.evaluate import evaluate, verify_run
from arknights.evaluate import runner
from arknights.evaluate.process import JsonlProcess, run_command


FIXTURE_BACKEND = '''import json, os, sys
from arknights.evaluate.runner import RULES_COMMIT
state = None
for line in sys.stdin:
    request = json.loads(line)
    if request['cmd'] == 'reset':
        version = request.get('version', 'act2autochess')
        state = {'terminal': False, 'seed': request['seed'], 'pid': os.getpid(), 'outcome': None,
                 'version': version, 'season': version.partition('@')[0], 'rules': RULES_COMMIT}
    elif request['cmd'] == 'act':
        victory = state['seed'] % 2 == 1
        individual = victory and state['seed'] % 4 == 3
        state.update(terminal=True, outcome={'team': {'victory': victory},
            'summary': {'victory': victory}, 'learner': {'victory': individual}})
    elif request['cmd'] != 'observe':
        raise ValueError('fixture unsupported command')
    print(json.dumps({'ok': True, 'state': state}), flush=True)
'''

FIXTURE_SESSION = '''import json, sys
from pathlib import Path
from arknights.evaluate.process import JsonlProcess
class Session:
    def __init__(self, *, root, directory, timeout, max_requests, **config):
        self.root, self.directory = Path(root), Path(directory)
        self.timeout, self.maximum, self.config = timeout, max_requests, config
        self.count, self.state = 0, None
    def __enter__(self):
        self.directory.mkdir(exist_ok=False)
        self.requests = (self.directory / 'requests.jsonl').open('xb')
        self.child = JsonlProcess([sys.executable, '-B', '-u', str(Path(__file__).with_name('backend.py'))],
            timeout=self.timeout, raw_path=self.directory / 'protocol.jsonl', stderr_path=self.directory / 'stderr.log')
        self._request({'cmd': 'reset', **self.config})
        return self
    def _request(self, request):
        if self.count >= self.maximum:
            raise RuntimeError('Request budget exhausted')
        self.count += 1
        self.requests.write((json.dumps({'seq': self.count, 'request': request}) + '\\n').encode())
        self.requests.flush()
        response = self.child.request(request)
        self.state = response['state']
        if self.state['terminal'] and not (self.directory / 'terminal.json').exists():
            (self.directory / 'terminal.json').write_text(json.dumps(self.state))
        return response
    def observe(self):
        return self._request({'cmd': 'observe'})['state']
    def act(self, action):
        return self._request({'cmd': 'act', 'action': action})
    def close(self):
        try:
            self.child.close()
        finally:
            self.requests.close()
    def __exit__(self, *_):
        self.close()
'''

STRATEGY = '''def play(game):
    import os
    assert game.observe()['pid'] != os.getpid()
    game.act({'type': 'ready'})
'''


class ProcessTests(unittest.TestCase):
    def command(self, code):
        return [sys.executable, '-B', '-u', '-c', code]

    def test_supervisor_drains_stderr_and_preserves_nonzero(self):
        result = run_command(self.command("import os; os.write(2, b'e'*200000); print('prefix'); raise SystemExit(7)"), timeout=3)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.reason, 'nonzero_exit')
        self.assertEqual(result.stdout, b'prefix\n')
        self.assertEqual(len(result.stderr), 200000)

    def test_supervisor_timeout_and_explicit_cancellation(self):
        result = run_command(self.command('import time; time.sleep(20)'), timeout=.12)
        self.assertEqual(result.reason, 'timeout')
        cancel = threading.Event()
        cancel.set()
        result = run_command(self.command('import time; time.sleep(20)'), timeout=3, cancel=cancel)
        self.assertEqual(result.status, 'cancelled')

    def test_closed_pipes_do_not_bypass_deadline(self):
        code = 'import os,time; os.close(1); os.close(2); time.sleep(20)'
        self.assertEqual(run_command(self.command(code), timeout=.12).reason, 'timeout')

    def test_output_cap_is_a_failure_and_caps_saved_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            raw, err = Path(directory) / 'out', Path(directory) / 'err'
            result = run_command(self.command("import os; os.write(1,b'x'*200000)"),
                                 stdout_path=raw, stderr_path=err, max_bytes=1024, timeout=3)
            self.assertEqual(result.reason, 'output_limit')
            self.assertLessEqual(raw.stat().st_size + err.stat().st_size, 1024)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'process group check uses /proc')
    def test_parent_exit_kills_descendant_holding_pipes(self):
        code = ("import subprocess,sys; child=subprocess.Popen([sys.executable,'-c',"
                "'import time; time.sleep(20)']); print(child.pid,flush=True)")
        result = run_command(self.command(code), timeout=3)
        self.assertEqual(result.status, 'complete')
        pid = int(result.stdout)
        state = Path(f'/proc/{pid}/stat')
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                process_state = state.read_text().rsplit(')', 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                return
            if process_state == 'Z':
                return
            time.sleep(.02)
        self.fail(f'Child {pid} still running in state {process_state}')

    def test_jsonl_drains_stderr_and_records_raw(self):
        code = ("import sys,json,os\nfor line in sys.stdin:\n"
                " os.write(2,b'e'*200000)\n print(json.dumps({'value':json.loads(line)}),flush=True)")
        with tempfile.TemporaryDirectory() as directory:
            raw, err = Path(directory) / 'raw', Path(directory) / 'err'
            with JsonlProcess(self.command(code), raw_path=raw, stderr_path=err, timeout=3) as child:
                self.assertEqual(child.request({'n': 4}), {'value': {'n': 4}})
                self.assertEqual(child.request({'n': 5}), {'value': {'n': 5}})
            self.assertEqual(len(raw.read_text().splitlines()), 2)
            self.assertEqual(err.stat().st_size, 400000)
            self.assertTrue(child.eof)

    def test_jsonl_timeout_covers_blocked_stdin(self):
        child = JsonlProcess(self.command('import time; time.sleep(20)'), timeout=.12)
        with self.assertRaises(TimeoutError):
            child.request({'large': 'x' * 2000000})
        self.assertTrue(child.closed)
        self.assertIsNotNone(child.returncode)

    def test_jsonl_nonzero_exit_after_valid_response_is_a_failure(self):
        code = "import sys; input(); print('{}',flush=True); sys.stdin.read(); raise SystemExit(7)"
        child = JsonlProcess(self.command(code), timeout=2)
        self.assertEqual(child.request({}), {})
        with self.assertRaisesRegex(RuntimeError, 'exit cleanly: 7'):
            child.close()
        self.assertTrue(child.closed)

    def test_jsonl_malformed_eof_and_output_cap(self):
        for code, error, cap in (
            ("input(); print('invalid',flush=True)", ValueError, 1000),
            ('input()', EOFError, 1000),
            ("import os; input(); os.write(1,b'x'*10000)", RuntimeError, 100)):
            with self.subTest(code=code):
                child = JsonlProcess(self.command(code), timeout=2, max_bytes=cap)
                with self.assertRaises(error):
                    child.request({})
                self.assertTrue(child.closed)
                self.assertIsNotNone(child.returncode)

    def test_existing_output_is_never_truncated_on_spawn_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'raw'
            path.write_bytes(b'original')
            with self.assertRaises(FileExistsError):
                JsonlProcess(['/missing-program'], raw_path=path)
            self.assertEqual(path.read_bytes(), b'original')
            with self.assertRaises(FileNotFoundError):
                JsonlProcess(['/missing-program'])


class NativeEvaluationTests(unittest.TestCase):
    def test_default_plan_pins_real_session_despite_strategy_import_environment(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ):
            os.environ.pop('ARK_GAME_VERSION', None)
            script = Path(temporary) / 'change_environment.py'
            script.write_text('''import os
os.environ['ARK_GAME_VERSION'] = 'act3autochess@V3_1'

def play(game):
    assert game.observe()['version'] == 'act2autochess'
    lookup = game.lookup({'kind': 'bands', 'limit': 1})
    assert lookup['source'] == 'game/data/bands.json@3af8a386d5d6c1a2d7c74d7e288ac575b69b7ffa'
    assert game.act({'type': 'leave'})['accepted']
''')
            run = evaluate(script, mode='solo', difficulty='NORMAL', seeds=(1,))
            self.addCleanup(shutil.rmtree, run.path)
            summary = verify_run(run.path)
            self.assertEqual(summary['complete'], 1)
            self.assertEqual(json.loads((run.path / 'spec.json').read_text())['version'], 'act2autochess')
            trajectory = run.path / summary['games'][0]['id'] / 'trajectory'
            request = json.loads((trajectory / 'requests.jsonl').read_text().splitlines()[0])['request']
            self.assertEqual((request['cmd'], request['version']), ('reset', 'act2autochess'))
            terminal = json.loads((trajectory / 'terminal.json').read_text())
            self.assertEqual(terminal['version'], 'act2autochess')

    def test_regulation_reset_is_saved_and_verified_by_the_real_evaluator(self):
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / 'regulation.py'
            script.write_text('''def play(game):
    state = game.observe()
    assert state['public']['modeId'] == 'mode_single_5'
    assert state['version'] == 'act3autochess@V3_1'
    lookup = game.lookup({'kind': 'bands', 'limit': 1})
    assert lookup['source'] == 'game/data/versions/act3autochess-v3_1/bands.json@3af8a386d5d6c1a2d7c74d7e288ac575b69b7ffa'
    assert game.act({'type': 'leave'})['accepted']
''')
            run = evaluate(script, mode='solo', difficulty='NORMAL', seeds=(1,),
                           version='act3autochess@V3_1')
        self.addCleanup(shutil.rmtree, run.path)
        self.assertEqual(json.loads((run.path / 'spec.json').read_text())['version'], 'act3autochess@V3_1')
        summary = verify_run(run.path)
        self.assertEqual(summary['complete'], 1)
        self.assertIs(summary['games'][0]['teamVictory'], False)


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        package = self.root / 'arknights'
        (package / 'evaluate').mkdir(parents=True)
        (package / '__init__.py').write_text('')
        source = Path(runner.__file__).parent
        shutil.copyfile(source.parent / '__main__.py', package / '__main__.py')
        for name in ('__init__.py', 'runner.py', 'worker.py', 'process.py', 'dashboard.py'):
            (package / 'evaluate' / name).write_bytes((source / name).read_bytes())
        (package / 'adapter').mkdir()
        (package / 'adapter/__init__.py').write_text(FIXTURE_SESSION)
        (package / 'adapter/backend.py').write_text(FIXTURE_BACKEND)
        game = self.root / 'game'
        game.mkdir()
        (game / 'shared').mkdir()
        upstream = source.parents[1] / 'game'
        for name in ('versions.js', 'constants.js', 'i18n.js', 'i18nPacks.js'):
            shutil.copyfile(upstream / 'shared' / name, game / 'shared' / name)
        shutil.copyfile(upstream / 'package.json', game / 'package.json')
        subprocess.run(['git', 'init', '-q', str(game)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(game), 'add', '.'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(game), '-c', 'user.name=Fixture', '-c',
                        'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                        'commit', '-qm', 'fixture rules'], check=True, capture_output=True)
        commit = subprocess.check_output(['git', '-C', str(game), 'rev-parse', 'HEAD'], text=True).strip()
        fixture_runner = package / 'evaluate/runner.py'
        fixture_runner.write_text(fixture_runner.read_text().replace(
            f"RULES_COMMIT = '{runner.RULES_COMMIT}'", f"RULES_COMMIT = '{commit}'", 1))
        # Only this fixture's initial admission pin changes; children still verify
        # the captured, pristine fixture commit independently at both boundaries.
        pin = patch.object(runner, 'RULES_COMMIT', commit)
        pin.start()
        self.addCleanup(pin.stop)
        self.script = self.root / 'policy.py'
        self.script.write_text(STRATEGY)

    def run_eval(self, **kwargs):
        return evaluate(self.script, root=self.root, seeds=(1,), timeout=3, **kwargs)

    def test_unknown_registry_version_is_rejected_before_run_creation(self):
        with self.assertRaisesRegex(ValueError, 'Invalid official version ID'):
            self.run_eval(version='act3autochess@V2_2')
        self.assertFalse((self.root / 'results').exists())

    def test_cli_plan_reports_resolved_registry_version_and_rejects_unknown_ids(self):
        cases = (
            (None, None, 'act2autochess'),
            ('act3autochess@V3_1', None, 'act3autochess@V3_1'),
            ('act3autochess@V3_1', 'act2autochess@V2_1', 'act2autochess@V2_1'),
            ('act3autochess@V2_2', None, None),
            (None, 'act3autochess@V2_2', None),
        )
        for environment, explicit, expected in cases:
            with self.subTest(environment=environment, explicit=explicit):
                env = {'PATH': os.environ['PATH']}
                if environment is not None:
                    env['ARK_GAME_VERSION'] = environment
                command = [sys.executable, '-m', 'arknights', 'evaluate', 'policy.py', '--suite', 'smoke', '--plan']
                if explicit is not None:
                    command.extend(('--version', explicit))
                result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=20)
                if expected is None:
                    self.assertEqual(result.returncode, 2)
                    self.assertIn('Invalid official version ID', result.stderr)
                    self.assertEqual(result.stdout, '')
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    output = json.loads(result.stdout)
                    self.assertEqual(output.get('version'), expected)
                    self.assertEqual((output['seeds'], output['cases']), ([17], 1))
                self.assertFalse((self.root / 'results').exists())

    @staticmethod
    def reseal(directory):
        path = directory / 'seal.json'
        seal = json.loads(path.read_text())
        for relative in seal['files']:
            content = (directory / relative).read_bytes()
            seal['files'][relative] = {'sha256': hashlib.sha256(content).hexdigest(), 'bytes': len(content)}
        path.write_text(json.dumps(seal))

    def test_verifier_checks_resealed_lookup_version_and_source(self):
        run = self.run_eval(version='act2autochess@V2_1')
        directory = run.path / run.summary['games'][0]['id']
        commit = json.loads((run.path / 'identity.json').read_text())['rules']['commit']
        path = 'game/data/versions/act2autochess-v2_1/bands.json'
        cases = (
            ('correct', 'act2autochess@V2_1', f'{path}@{commit}', None),
            ('wrong-version', 'act2autochess', f'{path}@{commit}', 'Lookup.*version'),
            ('wrong-directory', 'act2autochess@V2_1', f'game/data/bands.json@{commit}', 'Lookup.*source'),
            ('wrong-kind', 'act2autochess@V2_1', f'{path.replace("bands", "items")}@{commit}', 'Lookup.*source'),
            ('wrong-sha', 'act2autochess@V2_1', f'{path}@6ab2468279e926d107788f63d7fe219b85f67b4a', 'Lookup.*source'),
            ('short-sha', 'act2autochess@V2_1', f'{path}@{commit[:7]}', 'Lookup.*source'),
            ('missing-source', 'act2autochess@V2_1', None, 'Lookup.*source'),
            ('wrong-season', 'act2autochess@V2_1', f'{path}@{commit}', 'Lookup.*season'),
            ('missing-season', 'act2autochess@V2_1', f'{path}@{commit}', 'Lookup.*season'),
        )
        for issue, version, source, error in cases:
            with self.subTest(issue=issue):
                archived = shutil.copytree(run.path, self.root / issue)
                episode = archived / directory.name
                trajectory = episode / 'trajectory'
                requests = trajectory / 'requests.jsonl'
                records = [json.loads(line) for line in requests.read_text().splitlines()]
                records.insert(1, {'request': {'cmd': 'lookup', 'query': {'kind': 'bands'}}})
                for seq, record in enumerate(records, 1):
                    record['seq'] = seq
                requests.write_text(''.join(json.dumps(record) + '\n' for record in records))
                protocol = trajectory / 'protocol.jsonl'
                records = [json.loads(line) for line in protocol.read_text().splitlines()]
                lookup = {
                    'kind': 'bands', 'season': 'act2autochess', 'version': version, 'entries': [],
                }
                if issue == 'wrong-season':
                    lookup['season'] = 'act3autochess'
                elif issue == 'missing-season':
                    del lookup['season']
                if source is not None:
                    lookup['source'] = source
                records.insert(1, {'ok': True, 'result': lookup})
                protocol.write_text(''.join(json.dumps(record) + '\n' for record in records))
                result_path = episode / 'result.json'
                result = json.loads(result_path.read_text())
                result['requests'] += 1
                result_path.write_text(json.dumps(result))
                self.reseal(episode)
                self.reseal(archived)
                if error is None:
                    self.assertEqual(verify_run(archived)['complete'], 1)
                else:
                    with self.assertRaisesRegex(ValueError, error):
                        verify_run(archived)

    def test_verifier_rejects_resealed_conflicting_or_missing_version_evidence(self):
        run = self.run_eval(version='act2autochess')
        episode = run.summary['games'][0]['id']
        self.assertEqual(verify_run(run.path)['complete'], 1)
        for issue in ('no plan version', 'wrong reset request', 'no reset state', 'wrong reset state', 'wrong observed state'):
            with self.subTest(issue=issue):
                copy = shutil.copytree(run.path, self.root / issue)
                directory = copy / episode
                if issue == 'no plan version':
                    path = copy / 'spec.json'
                    spec = json.loads(path.read_text())
                    del spec['version']
                    path.write_text(json.dumps(spec))
                else:
                    path = directory / 'trajectory' / ('requests.jsonl' if issue == 'wrong reset request' else 'protocol.jsonl')
                    records = [json.loads(line) for line in path.read_text().splitlines()]
                    if issue == 'wrong reset request':
                        records[0]['request']['version'] = 'act3autochess@V3_1'
                    elif issue == 'no reset state':
                        del records[0]['state']
                    else:
                        records[int(issue == 'wrong observed state')]['state']['version'] = 'act3autochess@V3_1'
                    path.write_text(''.join(json.dumps(record) + '\n' for record in records))
                    self.reseal(directory)
                self.reseal(copy)
                with self.assertRaisesRegex(ValueError, '[Vv]ersion|Reset'):
                    verify_run(copy)

    def test_verifier_rejects_resealed_missing_or_wrong_state_rules(self):
        run = self.run_eval(version='act2autochess')
        self.assertEqual(verify_run(run.path)['complete'], 1)
        episode = run.summary['games'][0]['id']
        for index, rules in ((0, '6ab2468279e926d107788f63d7fe219b85f67b4a'), (1, None)):
            with self.subTest(index=index, rules=rules):
                archived = shutil.copytree(run.path, self.root / f'wrong-rules-{index}')
                directory = archived / episode
                path = directory / 'trajectory/protocol.jsonl'
                records = [json.loads(line) for line in path.read_text().splitlines()]
                if rules is None:
                    del records[index]['state']['rules']
                else:
                    records[index]['state']['rules'] = rules
                path.write_text(''.join(json.dumps(record) + '\n' for record in records))
                self.reseal(directory)
                self.reseal(archived)
                with self.assertRaisesRegex(ValueError, 'Raw state rules'):
                    verify_run(archived)

    def test_verifier_rejects_wrong_reset_season_and_missing_observed_season(self):
        run = self.run_eval(version='act3autochess@V3_1')
        self.assertEqual(verify_run(run.path)['complete'], 1)
        episode = run.summary['games'][0]['id']
        for frame in ('reset', 'observe'):
            with self.subTest(frame=frame):
                archived = shutil.copytree(run.path, self.root / frame)
                directory = archived / episode
                path = directory / 'trajectory/protocol.jsonl'
                records = [json.loads(line) for line in path.read_text().splitlines()]
                if frame == 'reset':
                    records[0]['state']['season'] = 'act2autochess'
                else:
                    del records[1]['state']['season']
                path.write_text(''.join(json.dumps(record) + '\n' for record in records))
                self.reseal(directory)
                self.reseal(archived)
                with self.assertRaisesRegex(ValueError, 'Raw state.*season'):
                    verify_run(archived)

    def rewrite_run_version(self, run, *, version, commit=None):
        directory = run.path / run.summary['games'][0]['id']
        trajectory = directory / 'trajectory'
        spec_path = run.path / 'spec.json'
        spec = json.loads(spec_path.read_text())
        if version is None:
            del spec['version']
        else:
            spec['version'] = version
        if commit is not None:
            spec['identity']['rules']['commit'] = commit
        spec_path.write_text(json.dumps(spec))
        (run.path / 'identity.json').write_text(json.dumps(spec['identity']))

        requests = trajectory / 'requests.jsonl'
        records = [json.loads(line) for line in requests.read_text().splitlines()]
        if version is None:
            del records[0]['request']['version']
        else:
            records[0]['request']['version'] = version
        requests.write_text(''.join(json.dumps(record) + '\n' for record in records))
        protocol = trajectory / 'protocol.jsonl'
        records = [json.loads(line) for line in protocol.read_text().splitlines()]
        for record in records:
            if 'state' in record:
                state = record['state']
                if commit is not None:
                    state['rules'] = commit
                if version is None:
                    state['season'] = state.pop('version').split('@')[0]
                else:
                    state.update(version=version, season=version.split('@')[0])
        protocol.write_text(''.join(json.dumps(record) + '\n' for record in records))
        terminal = next(record['state'] for record in reversed(records) if 'state' in record)
        state_bytes = (json.dumps(terminal, sort_keys=True, separators=(',', ':')) + '\n').encode()
        (trajectory / 'terminal.json').write_bytes(state_bytes)
        digest = hashlib.sha256(state_bytes).hexdigest()
        result_path = directory / 'result.json'
        result = json.loads(result_path.read_text())
        result.update(state=terminal, stateSHA256=digest)
        result_path.write_text(json.dumps(result))
        for name in ('manifest.json', 'summary.json'):
            path = run.path / name
            artifact = json.loads(path.read_text())
            artifact['games'][0]['stateSHA256'] = digest
            path.write_text(json.dumps(artifact))
        self.reseal(directory)
        self.reseal(run.path)

    def test_verifier_rejects_consistent_but_unregistered_version_offline(self):
        run = self.run_eval(version='act2autochess')
        shutil.rmtree(self.root / 'game')
        self.assertEqual(verify_run(run.path)['complete'], 1)
        self.rewrite_run_version(run, version='act3autochess@V2_2')
        with self.assertRaisesRegex(ValueError, 'Invalid official version ID'):
            verify_run(run.path)

    def test_verifier_accepts_legacy_covenant_evidence_without_version_fields(self):
        run = self.run_eval(version='act2autochess')
        self.rewrite_run_version(run, version=None, commit='6ab2468279e926d107788f63d7fe219b85f67b4a')
        self.assertEqual(verify_run(run.path)['complete'], 1)

    def test_verifier_rejects_legacy_rules_claim_on_regulation_evidence(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                run = self.run_eval(version='act3autochess@V3_1')
                self.rewrite_run_version(run, version='act3autochess@V3_1' if explicit else None,
                                         commit='6ab2468279e926d107788f63d7fe219b85f67b4a')
                with self.assertRaisesRegex(ValueError, 'version|season'):
                    verify_run(run.path)

    def test_isolated_terminal_outcomes_all_partner_seed_cases_and_seals(self):
        run = evaluate(self.script, root=self.root, seeds=(1, 2), partners=('original', 'mixed'),
                       workers=2, timeout=4)
        summary = verify_run(run.path)
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual((summary['planned'], summary['complete'], summary['teamWins'], summary['gameLosses']), (4, 4, 2, 2))
        self.assertEqual(summary['winRate'], .5)
        self.assertEqual((summary['learnerWins'], summary['learnerWinRate'], summary['learnerWinRateDenominator']), (0, 0, 4))
        self.assertEqual(summary, run.summary)
        self.assertEqual([g['id'] for g in summary['games']],
                         ['0001-original-s1', '0002-original-s2', '0003-mixed-s1', '0004-mixed-s2'])
        self.assertNotIn(str(self.root), (run.path / 'identity.json').read_text().replace(str(self.script), ''))

    def test_policy_return_is_not_automatic_ready_or_terminal(self):
        self.script.write_text('def play(game):\n    return None\n')
        run = self.run_eval()
        summary = verify_run(run.path)
        self.assertEqual((summary['status'], summary['complete'], summary['technicalFailures'], summary['gameLosses']), ('failed', 0, 1, 0))
        row = summary['games'][0]
        directory = run.path / row['id']
        result = json.loads((directory / 'result.json').read_text())
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result['prefixState']['terminal'])
        self.assertTrue((directory / 'trajectory/protocol.jsonl').stat().st_size)

    def test_team_and_individual_are_distinct_and_partial_rate_uses_all_planned(self):
        self.script.write_text(STRATEGY.replace("    game.act", "    if game.state['seed'] == 2:\n        raise RuntimeError('technical failure')\n    game.act"))
        run = evaluate(self.script, root=self.root, seeds=(1, 2, 3), workers=2, timeout=4)
        summary = verify_run(run.path)
        self.assertEqual((summary['status'], summary['partial']), ('partial', True))
        self.assertEqual((summary['planned'], summary['complete'], summary['technicalFailures']), (3, 2, 1))
        self.assertEqual((summary['teamWins'], summary['learnerWins']), (2, 1))
        self.assertEqual((summary['winRate'], summary['learnerWinRate']), (2 / 3, 1 / 3))
        self.assertEqual([row['learnerIndividualVictory'] for row in summary['games']], [False, None, True])

    def test_missing_or_nonboolean_individual_outcome_is_not_inferred_from_team(self):
        backend = self.root / 'arknights/adapter/backend.py'
        for value in ('None', '1'):
            with self.subTest(value=value):
                backend.write_text(FIXTURE_BACKEND.replace("'victory': individual", "'victory': " + value))
                run = self.run_eval()
                self.assertEqual(verify_run(run.path)['technicalFailures'], 1)
                self.assertIsNone(run.summary['games'][0]['learnerIndividualVictory'])

    def test_parent_independently_rejects_false_individual_worker_claim(self):
        real_command = runner.run_command
        def corrupt(*args, **kwargs):
            result = real_command(*args, **kwargs)
            path = Path(kwargs['stdout_path']).parent / 'result.json'
            data = json.loads(path.read_bytes())
            data['learnerIndividualVictory'] = True
            path.write_text(json.dumps(data))
            return result
        with patch.object(runner, 'run_command', side_effect=corrupt):
            run = self.run_eval()
        self.assertEqual(verify_run(run.path)['technicalFailures'], 1)
        self.assertIsNone(run.summary['games'][0]['learnerIndividualVictory'])

    def test_active_web_and_reference_sources_are_hashed_legacy_is_excluded(self):
        package = self.root / 'arknights'
        legacy = package / 'evaluate/_legacy'
        legacy.mkdir()
        (legacy / 'old.py').write_text('legacy = 1')
        active = package / 'adapter/reference.json'
        active.write_text('{"reference":1}')
        web = package / 'replay/web'
        web.mkdir(parents=True)
        (web / 'viewer.js').write_text('const enabled = true;')
        (web / 'viewer.css').write_text('body { color: black; }')
        run = self.run_eval()
        identity = json.loads((run.path / 'identity.json').read_bytes())
        names = identity['code']['files']
        self.assertIn('arknights/adapter/reference.json', names)
        self.assertIn('arknights/replay/web/viewer.js', names)
        self.assertIn('arknights/replay/web/viewer.css', names)
        self.assertFalse(any('_legacy' in name for name in names))
        (legacy / 'old.py').write_text('legacy = 2')
        runner.check_identity(self.root, identity)
        active.write_text('{"reference":2}')
        with self.assertRaisesRegex(ValueError, 'dependency source changed'):
            runner.check_identity(self.root, identity)

    def test_bad_partners_rejected_before_run_except_irrelevant_solo_partners(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported coop partner'):
            self.run_eval(partners=('unknown',))
        self.assertFalse((self.root / 'results').exists())
        run = self.run_eval(mode='solo', partners=('unknown', 'mixed'))
        self.assertEqual(verify_run(run.path)['planned'], 1)
        self.assertEqual(run.summary['games'][0]['partner'], 'original')

    def test_timeout_preserves_all_planned_denominator(self):
        self.script.write_text('def play(game):\n    import time\n    time.sleep(20)\n')
        run = evaluate(self.script, root=self.root, seeds=(1, 2), workers=1, timeout=.3)
        summary = verify_run(run.path)
        self.assertEqual(summary['planned'], 2)
        self.assertEqual(summary['failed'], 2)
        self.assertEqual(summary['complete'], 0)
        self.assertEqual([row['process']['reason'] for row in summary['games']], ['timeout', 'timeout'])
        for row in summary['games']:
            protocol = run.path / row['id'] / 'trajectory/protocol.jsonl'
            if protocol.exists() and protocol.stat().st_size:
                pid = json.loads(protocol.read_text().splitlines()[0])['state']['pid']
                state = Path(f'/proc/{pid}/stat')
                if state.exists():
                    self.assertEqual(state.read_text().rsplit(')', 1)[1].split()[0], 'Z')

    def test_interruption_cancels_running_and_pending_cases_without_erasing_plan(self):
        self.script.write_text('def play(game):\n    import time\n    time.sleep(20)\n')
        with patch.object(runner, 'wait', side_effect=KeyboardInterrupt):
            run = evaluate(self.script, root=self.root, seeds=(1, 2, 3), timeout=3)
        summary = verify_run(run.path)
        self.assertEqual(summary['status'], 'cancelled')
        self.assertEqual((summary['planned'], summary['cancelled'], summary['complete']), (3, 3, 0))

    def test_all_failures_and_attempts_are_retained(self):
        self.script.write_text("def play(game):\n    print('policy prefix',flush=True)\n    raise RuntimeError('fixture failure')\n")
        first, second = self.run_eval(), self.run_eval()
        self.assertNotEqual(first.path, second.path)
        for run in (first, second):
            summary = verify_run(run.path)
            row = summary['games'][0]
            self.assertEqual(row['status'], 'failed')
            directory = run.path / row['id']
            self.assertIn('policy prefix', (directory / 'stdout.log').read_text())
            self.assertIn('fixture failure', (directory / 'stderr.log').read_text())
            self.assertIn('fixture failure', (directory / 'result.json').read_text())

    def test_budget_exhaustion_is_technical_failure(self):
        run = self.run_eval(max_requests=1)
        self.assertEqual(verify_run(run.path)['technicalFailures'], 1)
        self.assertEqual(run.summary['teamWins'], 0)

    def test_strategy_uses_hashed_source_even_with_timestamp_valid_stale_bytecode(self):
        bad = "def play(game):\n    raise RuntimeError('stale bytecode')\n"
        self.script.write_text(bad.ljust(len(STRATEGY)))
        py_compile.compile(str(self.script), doraise=True)
        stamp = self.script.stat()
        self.script.write_text(STRATEGY)
        os.utime(self.script, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.run_eval().summary['status'], 'complete')

    def test_protected_seeds_and_duplicate_plan_fail_before_outputs(self):
        for values in ((100001,), (100064,), (1, 1)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                evaluate(self.script, root=self.root, seeds=values)
        with self.assertRaises(ValueError):
            self.run_eval(partners=('original', 'original'))
        self.assertFalse((self.root / 'results').exists())
        # Already exposed validation seeds remain available for explicit development.
        self.assertEqual(self.run_explicit_seed(90001).summary['complete'], 1)

    def run_explicit_seed(self, seed):
        return evaluate(self.script, root=self.root, seeds=(seed,), timeout=3)

    def test_source_change_invalidates_run_end_guards(self):
        self.script.write_text(STRATEGY + "    from pathlib import Path\n    Path(__file__).write_text('# changed')\n")
        run = self.run_eval()
        self.assertEqual(run.summary['status'], 'failed')
        self.assertIsNotNone(run.summary['guardError'])
        self.assertEqual(run.summary['complete'], 0)
        with self.assertRaisesRegex(ValueError, 'end guards'):
            verify_run(run.path)

    def test_corrupt_result_and_added_artifact_rejected(self):
        run = self.run_eval()
        directory = run.path / run.summary['games'][0]['id']
        original = (directory / 'result.json').read_bytes()
        (directory / 'result.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'inventory/hash'):
            verify_run(run.path)
        (directory / 'result.json').write_bytes(original)
        (directory / 'extra').write_text('not in sealed evidence')
        with self.assertRaisesRegex(ValueError, 'inventory/hash'):
            verify_run(run.path)

    def test_parent_rejects_success_exit_with_corrupt_raw_inventory(self):
        real_command = runner.run_command
        def corrupt(*args, **kwargs):
            result = real_command(*args, **kwargs)
            directory = Path(kwargs['stdout_path']).parent
            (directory / 'trajectory/protocol.jsonl').write_text('{}\n')
            return result
        with patch.object(runner, 'run_command', side_effect=corrupt):
            run = self.run_eval()
        self.assertEqual(run.summary['failed'], 1)
        self.assertEqual(run.summary['teamWins'], 0)
        self.assertEqual(verify_run(run.path)['technicalFailures'], 1)

    def test_symlink_output_and_artifacts_rejected(self):
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        (self.root / 'results').symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            self.run_eval()
        self.assertEqual(list(elsewhere.iterdir()), [])
        (self.root / 'results').unlink()
        run = self.run_eval()
        target = run.path / 'summary.json'
        target.unlink()
        target.symlink_to(self.script)
        with self.assertRaisesRegex(ValueError, 'Symlink'):
            verify_run(run.path)

    def test_dirty_rules_rejected_before_run_creation(self):
        (self.root / 'game/untracked').write_text('changed rules')
        with self.assertRaisesRegex(ValueError, 'not pristine'):
            self.run_eval()
        self.assertFalse((self.root / 'results').exists())

    def test_replay_is_lazy_and_verifies_before_import(self):
        run = self.run_eval()
        fake_replay = type(sys)('arknights.replay')
        fake_replay.replay = lambda value, **kwargs: (value.path, kwargs)
        with patch.dict(sys.modules, {'arknights.replay': fake_replay}):
            self.assertEqual(run.replay('0001-original-s1', serve=False),
                             (run.path, {'episode': '0001-original-s1', 'serve': False}))
            (run.path / 'summary.json').write_text('{}')
            with self.assertRaises(ValueError):
                run.replay()


if __name__ == '__main__':
    unittest.main()
