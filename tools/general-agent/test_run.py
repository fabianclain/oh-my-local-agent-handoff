#!/usr/bin/env python3
"""CPU controls: dispatch, declarative validation, repair gating and complete patch."""
import copy
import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys
import time
import tempfile
import unittest
from unittest.mock import patch

BASE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('general_run', BASE / 'run.py')
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.repo / 'first.txt').write_text('before\n')
        (self.repo / 'vendor').mkdir()
        (self.repo / 'vendor/autoload.php').write_text('<?php')

    def make_attempt(self, source, out, index, failed=True):
        out.mkdir()
        paths = run.runtime.inventory(source)[1]
        run.runtime.copy_inventory(source, out / 'baseline', paths)
        run.runtime.copy_inventory(source, out / 'workspace', paths)
        file = 'first.txt' if index == 1 else 'second.txt'
        (out / 'workspace' / file).write_text('changed\n')
        with tempfile.TemporaryDirectory() as tmp:
            diffroot = pathlib.Path(tmp)
            shutil.copytree(out / 'baseline', diffroot / 'a')
            shutil.copytree(out / 'workspace', diffroot / 'b')
            result = subprocess.run(['git', 'diff', '--no-index', '--binary', '--no-prefix', '--', 'a', 'b'], cwd=diffroot, capture_output=True)
            (out / 'changes.diff').write_text(run.runtime.normalize_diff_headers(result.stdout.decode()))
        state = {'agent': {'state': 'error', 'finish_reason': 'empty-final'},
                 'candidate': {'state': 'changed', 'changed_files': [file]},
                 'integrity': {'state': 'pass', 'diff_reproduces_git_semantic_candidate': True},
                 'checks': {'state': 'fail' if failed else 'pass',
                            'owner': [{'argv': ['test'], 'exit': 1 if failed else 0}],
                            'php_syntax': {'state': 'not_applicable', 'results': []}}}
        (out / 'runtime').mkdir()
        run.runtime.dump(out / 'runtime/server-slots-after-agent.json', {'idle_confirmed': True, 'orphan_risk': False, 'samples': [{'active': 0}]})
        run.runtime.dump(out / 'states.json', state)
        return state

    def test_repair_gate_is_fail_closed(self):
        out = self.root / 'attempt'
        state = self.make_attempt(self.repo, out, 1)
        self.assertTrue(run.repair_allowed(out, state))
        for section, field, value in [('integrity', 'state', 'fail'), ('candidate', 'state', 'no_change'), ('integrity', 'diff_reproduces_git_semantic_candidate', False)]:
            changed = copy.deepcopy(state)
            changed[section][field] = value
            self.assertFalse(run.repair_allowed(out, changed))
        changed = copy.deepcopy(state)
        changed['checks']['owner'][0]['exit'] = None
        self.assertFalse(run.repair_allowed(out, changed))
        changed = copy.deepcopy(state)
        changed['checks']['owner'][0]['exit'] = 0
        self.assertFalse(run.repair_allowed(out, changed))
        changed = copy.deepcopy(state)
        changed['candidate']['changed_files'] = ['.env']
        self.assertFalse(run.repair_allowed(out, changed))
        (out / 'changes.diff').write_text('')
        self.assertFalse(run.repair_allowed(out, state))

    def test_repair_requires_explicit_idle_evidence(self):
        out = self.root / 'attempt'
        state = self.make_attempt(self.repo, out, 1)
        evidence = out / 'runtime/server-slots-after-agent.json'
        self.assertTrue(run.repair_allowed(out, state))
        for value in [None, {}, {'idle_confirmed': True, 'orphan_risk': False, 'samples': []},
                      {'idle_confirmed': True, 'orphan_risk': False, 'samples': [{'active': 1}]},
                      {'idle_confirmed': True, 'orphan_risk': True, 'samples': [{'active': 0}]},
                      {'idle_confirmed': True, 'orphan_risk': False, 'samples': [{'active': None}]}]:
            evidence.write_text(json.dumps(value))
            self.assertFalse(run.repair_allowed(out, state))
        evidence.write_text('malformed')
        self.assertFalse(run.repair_allowed(out, state))
        evidence.unlink()
        self.assertFalse(run.repair_allowed(out, state))

    def test_outer_driver_deadline_terminates_owned_group(self):
        with (self.root / 'console').open('w') as console:
            result = run.run_attempt([sys.executable, '-c', 'import time; time.sleep(60)'], console,
                                     run.runtime.now() + run.dt.timedelta(seconds=.1))
        self.assertEqual(result.returncode, 124)

    def test_deadline_cleans_separate_sessions_despite_delayed_driver_cleanup(self):
        script = self.root / 'detached.py'
        script.write_text("""import os, pathlib, signal, subprocess, sys, time
root = pathlib.Path(sys.argv[1])
mode = sys.argv[2]
(root / (mode + '.pid')).write_text(str(os.getpid()))
if mode == 'driver':
    signal.signal(signal.SIGINT, lambda *_: time.sleep(30))
else:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode != 'grandchild':
    subprocess.Popen([sys.executable, __file__, str(root), 'child' if mode == 'driver' else 'grandchild'], start_new_session=True)
time.sleep(60)
""")
        unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        started = time.monotonic()
        try:
            with (self.root / 'console').open('w') as console:
                result = run.run_attempt([sys.executable, str(script), str(self.root), 'driver'], console,
                                         run.runtime.now() + run.dt.timedelta(seconds=1))
            self.assertEqual(result.returncode, 124)
            self.assertLess(time.monotonic() - started, 10)
            for mode in ('driver', 'child', 'grandchild'):
                pid = int((self.root / (mode + '.pid')).read_text())
                identity = run.process_identity(pid)
                self.assertTrue(identity is None or identity['state'] == 'Z', mode)
            self.assertIsNone(unrelated.poll())
            # A reused/mismatched PID identity must never be signalled.
            run.signal_identity(unrelated.pid, 'wrong-start-time', run.signal.SIGKILL)
            self.assertIsNone(unrelated.poll())
        finally:
            unrelated.terminate()
            unrelated.wait()

    def test_aggregate_preserves_first_edit_and_repair(self):
        first, second = self.root / 'first', self.root / 'second'
        self.make_attempt(self.repo, first, 1)
        self.make_attempt(first / 'workspace', second, 2, False)
        out = self.root / 'result'
        out.mkdir()
        self.assertEqual(run.aggregate([first, second], out), ['first.txt', 'second.txt'])
        reconstructed = self.root / 'reconstructed'
        shutil.copytree(first / 'baseline', reconstructed)
        run.apply_patch(reconstructed, out / 'changes.diff')
        self.assertEqual((reconstructed / 'first.txt').read_text(), 'changed\n')
        self.assertEqual((reconstructed / 'second.txt').read_text(), 'changed\n')
        self.assertEqual((self.repo / 'first.txt').read_text(), 'before\n')

    def test_aggregate_rejects_drift_between_attempts(self):
        first, second = self.root / 'first', self.root / 'second'
        self.make_attempt(self.repo, first, 1)
        self.make_attempt(first / 'workspace', second, 2, False)
        (second / 'baseline/first.txt').write_text('drift\n')
        with self.assertRaisesRegex(ValueError, 'repair baseline'):
            run.aggregate([first, second], self.root)

    def test_declarative_config_validation(self):
        path = self.root / 'config.json'
        for invalid in [[], {'unknown': True}, {'checks': ['echo fail']}, {'instructions': []}, {'profile': 'missing'}, {'profile': []}, {'exclude_dirs': 'crawler'}]:
            path.write_text(json.dumps(invalid))
            with self.assertRaises(ValueError):
                run.config(path)
        valid = {'checks': [['php', '-v']], 'instructions': 'Project rules', 'exclude_dirs': [], 'profile': run.DEFAULT_PROFILE}
        path.write_text(json.dumps(valid))
        self.assertEqual(run.config(path), valid)

    def test_two_attempt_driver_keeps_incomplete_agent_and_full_patch(self):
        out = self.root / 'output'
        calls = []
        real_run = subprocess.run
        def fake(command, *args, **kwargs):
            if len(command) > 1 and command[1] == str(BASE / 'local-code'):
                calls.append(command)
                source = pathlib.Path(command[command.index('--repo') + 1])
                target = pathlib.Path(command[command.index('--output') + 1])
                self.make_attempt(source, target, len(calls), failed=len(calls) == 1)
                return subprocess.CompletedProcess(command, 1)
            return real_run(command, **kwargs)
        argv = ['handoff run', '--repo', str(self.repo), '--output', str(out), '--repair-once', '--check-json', '["test"]', 'Fix the behavior']
        with patch.object(sys, 'argv', argv), patch.object(run, 'run_attempt', fake), patch('builtins.print'):
            self.assertEqual(run.main(), 0)
        final = run.read_json(out / 'states.json')
        self.assertEqual(len(calls), 2)
        self.assertEqual(final['agent']['state'], 'error')
        self.assertTrue(final['evaluation']['mechanically_verified'])
        self.assertFalse(final['evaluation']['agent_completed'])
        self.assertEqual(final['candidate']['changed_files'], ['first.txt', 'second.txt'])
        self.assertEqual(calls[0][calls[0].index('--deadline') + 1], calls[1][calls[1].index('--deadline') + 1])

    def test_no_checks_is_unverified_and_not_retried(self):
        out = self.root / 'output'
        calls = []
        real_run = subprocess.run
        def fake(command, *args, **kwargs):
            if len(command) > 1 and command[1] == str(BASE / 'local-code'):
                calls.append(command)
                target = pathlib.Path(command[command.index('--output') + 1])
                state = self.make_attempt(self.repo, target, 1, failed=False)
                state['checks']['state'] = 'not_configured'
                state['checks']['owner'] = []
                run.runtime.dump(target / 'states.json', state)
                return subprocess.CompletedProcess(command, 1)
            return real_run(command, **kwargs)
        with patch.object(sys, 'argv', ['handoff run', '--repo', str(self.repo), '--output', str(out), '--repair-once', 'Fix']), patch.object(run, 'run_attempt', fake), patch('builtins.print'):
            self.assertEqual(run.main(), 1)
        self.assertEqual(len(calls), 1)
        self.assertFalse(run.read_json(out / 'states.json')['evaluation']['mechanically_verified'])

    def test_aggregate_lint_catches_unrepaired_first_attempt_php(self):
        attempt = self.root / 'last-attempt'
        (attempt / 'workspace').mkdir(parents=True)
        (attempt / 'workspace/bad.php').write_text('<?php function broken( {')
        (attempt / 'workspace/repaired.php').write_text('<?php echo 1;')
        real_run = subprocess.run
        def local_lint(command, **kwargs):
            command[-1] = str(attempt / 'workspace' / command[-1].removeprefix('/work/'))
            return real_run(command, **kwargs)
        with patch.object(run.runtime, 'box', return_value=[]), patch.object(run.subprocess, 'run', local_lint):
            result = run.aggregate_php_syntax(attempt, ['bad.php', 'repaired.php'], self.repo / 'vendor', self.root, run.runtime.now() + run.dt.timedelta(seconds=20))
        self.assertEqual(result['state'], 'fail')
        self.assertEqual(len(result['results']), 2)
        self.assertNotEqual(result['results'][0]['exit'], 0)
        self.assertEqual(result['results'][1]['exit'], 0)

    def budget_exhausted_driver(self, check_exit):
        out = self.root / 'output'
        calls, checks_run = [], []
        real_run = subprocess.run
        def driver(command, *args):
            calls.append(command)
            target = pathlib.Path(command[command.index('--output') + 1])
            source = pathlib.Path(command[command.index('--repo') + 1])
            state = self.make_attempt(source, target, len(calls), failed=False)
            state['checks']['owner'][0]['argv'] = ['check']
            if len(calls) == 1:
                state['agent'] = {'state': 'cutoff', 'timed_out': True}
                state['checks']['state'] = 'fail'
                state['checks']['owner'][0].update({'exit': None, 'timed_out': True})
            run.runtime.dump(target / 'states.json', state)
            return subprocess.CompletedProcess(command, 1)
        def commands(command, **kwargs):
            if command == ['check']:
                checks_run.append(command)
                return subprocess.CompletedProcess(command, check_exit, 'check output', '')
            return real_run(command, **kwargs)
        argv = ['handoff run', '--repo', str(self.repo), '--output', str(out), '--repair-once', '--check-json', '["check"]', 'Fix']
        with patch.object(sys, 'argv', argv), patch.object(run, 'run_attempt', driver), patch.object(run.runtime, 'box', return_value=[]), patch.object(run.subprocess, 'run', commands), patch('builtins.print'):
            status = run.main()
        return out, calls, checks_run, status

    def test_agent_budget_exhaustion_postcheck_failure_triggers_one_repair(self):
        out, calls, checks_run, status = self.budget_exhausted_driver(1)
        self.assertEqual(status, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(checks_run), 1)
        raw = run.read_json(out / 'attempt-1/states.json')
        self.assertIsNone(raw['checks']['owner'][0]['exit'])
        post = run.read_json(out / 'attempt-1/post-attempt-verification.json')
        self.assertEqual(post['effective_checks']['owner'][0]['exit'], 1)
        self.assertEqual(run.read_json(out / 'states.json')['candidate']['changed_files'], ['first.txt', 'second.txt'])

    def test_postcheck_success_verifies_candidate_but_preserves_agent_cutoff(self):
        out, calls, checks_run, status = self.budget_exhausted_driver(0)
        final = run.read_json(out / 'states.json')
        self.assertEqual(status, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(checks_run), 1)
        self.assertTrue(final['evaluation']['mechanically_verified'])
        self.assertEqual(final['agent']['state'], 'cutoff')
        self.assertFalse(final['evaluation']['agent_completed'])

    def test_postcheck_exhausted_global_deadline_does_not_run_or_allow_repair(self):
        attempt = self.root / 'attempt'
        states = self.make_attempt(self.repo, attempt, 1)
        states['checks']['owner'][0].update({'exit': None, 'timed_out': True})
        with patch.object(run.subprocess, 'run') as execute:
            effective = run.post_attempt_verify(attempt, states, [['test']], self.repo / 'vendor', run.runtime.now() - run.dt.timedelta(seconds=1))
        execute.assert_not_called()
        self.assertFalse(run.repair_allowed(attempt, effective))
        self.assertEqual(run.read_json(attempt / 'post-attempt-verification.json')['executed_commands'], 0)

    def test_postcheck_keeps_completed_checks_without_rerunning(self):
        attempt = self.root / 'attempt'
        states = self.make_attempt(self.repo, attempt, 1)
        with patch.object(run.subprocess, 'run') as execute:
            effective = run.post_attempt_verify(attempt, states, [['test']], self.repo / 'vendor', run.runtime.now() + run.dt.timedelta(seconds=60))
        execute.assert_not_called()
        self.assertIs(effective, states)

    def test_handoff_dispatch_outside_git(self):
        result = subprocess.run([str(BASE.parent.parent / 'bin/handoff'), 'run', '--help'], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('handoff run', result.stdout)


if __name__ == '__main__':
    unittest.main()
