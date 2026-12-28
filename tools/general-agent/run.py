#!/usr/bin/env python3
"""Direct local requests with declarative project setup and at most one repair."""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import signal
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

BASE = pathlib.Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader('local_code', str(BASE / 'local-code'))
spec = importlib.util.spec_from_loader(loader.name, loader)
runtime = importlib.util.module_from_spec(spec)
loader.exec_module(runtime)
PROFILES = json.loads((BASE / 'profiles.json').read_text())
DEFAULT_PROFILE = 'omnicoder-q6-128k'


def read_json(path):
    return json.loads(path.read_text())


def config(path):
    value = read_json(path) if path else {}
    allowed = {'profile', 'exclude_dirs', 'instructions', 'checks', 'vendor_path'}
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError('config must be an object using only: ' + ', '.join(sorted(allowed)))
    if not isinstance(value.get('profile', DEFAULT_PROFILE), str) or value.get('profile', DEFAULT_PROFILE) not in PROFILES:
        raise ValueError('unknown profile')
    exclusions = value.get('exclude_dirs', [])
    if not isinstance(exclusions, list) or not all(isinstance(x, str) for x in exclusions):
        raise ValueError('exclude_dirs must be an array of directory names')
    instructions = value.get('instructions', '')
    if not isinstance(instructions, str) or len(instructions.encode()) > 131072:
        raise ValueError('instructions must be text, at most 128 KiB')
    checks = value.get('checks', [])
    if not isinstance(checks, list) or not all(isinstance(argv, list) and argv and all(isinstance(x, str) and x and '\0' not in x for x in argv) for argv in checks):
        raise ValueError('checks must be an array of nonempty argv arrays')
    if 'vendor_path' in value and (not isinstance(value['vendor_path'], str) or not value['vendor_path']):
        raise ValueError('vendor_path must be a nonempty path string')
    return value


def failures(states):
    checks = states.get('checks', {})
    results = checks.get('owner', []) + checks.get('php_syntax', {}).get('results', [])
    return [x for x in results if type(x.get('exit')) is int and x['exit'] != 0 and not x.get('timed_out')]



def idle_confirmed(attempt):
    try:
        evidence = read_json(attempt / 'runtime/server-slots-after-agent.json')
        samples = evidence.get('samples')
        return (evidence.get('idle_confirmed') is True and evidence.get('orphan_risk') is False
                and isinstance(samples, list) and bool(samples) and isinstance(samples[-1], dict)
                and type(samples[-1].get('active')) is int and samples[-1]['active'] == 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def process_identity(pid):
    try:
        fields = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return {'parent': int(fields[1]), 'start': fields[19], 'state': fields[0]}
    except (OSError, ValueError, IndexError):
        return None


def capture_descendants(owned):
    """Retain PID/start-time identities even after a captured child is reparented."""
    current = {}
    for path in pathlib.Path('/proc').iterdir():
        if path.name.isdigit():
            identity = process_identity(int(path.name))
            if identity:
                current[int(path.name)] = identity
    roots = {pid for pid, start in owned.items() if pid in current and current[pid]['start'] == start}
    while roots:
        children = {pid for pid, value in current.items() if value['parent'] in roots and pid not in owned}
        for pid in children:
            owned[pid] = current[pid]['start']
        roots = children


def signal_identity(pid, start, sig):
    """A pidfd pins the checked process, so PID reuse cannot target an unrelated task."""
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        identity = process_identity(pid)
        if identity and identity['start'] == start:
            try:
                signal.pidfd_send_signal(descriptor, sig)
            except ProcessLookupError:
                pass
    finally:
        os.close(descriptor)


def owned_alive(owned):
    return any((value := process_identity(pid)) and value['start'] == start and value['state'] != 'Z'
               for pid, start in owned.items())


def run_attempt(command, console, deadline):
    """Bound the driver and clean up captured descendants, including separate sessions."""
    process = subprocess.Popen(command, stdout=console, stderr=subprocess.STDOUT, start_new_session=True)
    identity = process_identity(process.pid)
    owned = {process.pid: identity['start']} if identity else {}
    try:
        return subprocess.CompletedProcess(command, process.wait(max(0, (deadline - runtime.now()).total_seconds())))
    except subprocess.TimeoutExpired:
        # Capture before interrupting: the driver's cleanup can exit or reparent detached
        # broker/agent sessions. Process-group membership alone does not cover those sessions.
        capture_descendants(owned)
        if process.pid in owned:
            signal_identity(process.pid, owned[process.pid], signal.SIGINT)
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            capture_descendants(owned)
            for pid, start in reversed(list(owned.items())):
                signal_identity(pid, start, sig)
            until = time.monotonic() + 2
            while owned_alive(owned) and time.monotonic() < until:
                time.sleep(.05)
        process.wait(timeout=2)
        return subprocess.CompletedProcess(command, 124)


def repair_allowed(attempt, states):
    if not idle_confirmed(attempt):
        return False
    if states.get('integrity', {}).get('state') != 'pass':
        return False
    if states.get('candidate', {}).get('state') != 'changed' or not failures(states):
        return False
    if states.get('integrity', {}).get('diff_reproduces_git_semantic_candidate') is not True:
        return False
    paths = states['candidate'].get('changed_files', [])
    # Secret-like files are deliberately omitted by the copier; never silently lose them on repair.
    if any(runtime.excluded(p) for p in paths):
        return False
    return all((attempt / x).is_dir() for x in ('baseline', 'workspace')) and (attempt / 'changes.diff').is_file() and (attempt / 'changes.diff').stat().st_size > 0


def clean_baseline(attempt, target):
    shutil.copytree(attempt / 'baseline', target, symlinks=True)
    bootstrap = read_json(attempt / 'runtime-bootstrap.json') if (attempt / 'runtime-bootstrap.json').exists() else {}
    if bootstrap.get('applied'):
        (target / '.env').unlink(missing_ok=True)


def apply_patch(tree, patch):
    if patch.stat().st_size:
        subprocess.run(['git', 'apply', '--binary', str(patch.resolve())], cwd=tree, check=True, capture_output=True)


def aggregate(attempts, output):
    """Reconstruct each verified patch; reject any drift between repair input and prior result."""
    with tempfile.TemporaryDirectory(prefix='handoff-aggregate-') as tmp:
        root = pathlib.Path(tmp)
        clean_baseline(attempts[0], root / 'a')
        shutil.copytree(root / 'a', root / 'b', symlinks=True)
        for index, attempt in enumerate(attempts):
            if index:
                expected = root / f'input-{index}'
                clean_baseline(attempt, expected)
                if runtime.git_semantic_snapshot(runtime.snapshot(expected)) != runtime.git_semantic_snapshot(runtime.snapshot(root / 'b')):
                    raise ValueError('repair baseline does not reproduce preceding candidate')
            apply_patch(root / 'b', attempt / 'changes.diff')
        diff = subprocess.run(['git', 'diff', '--no-index', '--binary', '--no-prefix', '--', 'a', 'b'], cwd=root, capture_output=True)
        if diff.returncode not in (0, 1):
            raise ValueError('aggregate diff failed')
        patch = output / 'changes.diff'
        patch.write_bytes(runtime.normalize_diff_headers(diff.stdout.decode('utf-8', 'surrogateescape')).encode('utf-8', 'surrogateescape'))
        shutil.copytree(root / 'a', root / 'verified', symlinks=True)
        apply_patch(root / 'verified', patch)
        if runtime.git_semantic_snapshot(runtime.snapshot(root / 'verified')) != runtime.git_semantic_snapshot(runtime.snapshot(root / 'b')):
            raise ValueError('aggregate patch does not reproduce final candidate')
        before, after = runtime.snapshot(root / 'a'), runtime.snapshot(root / 'b')
        return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))



def aggregate_php_syntax(attempt, changed, vendor, output, deadline):
    """Lint every PHP file in the aggregate patch, including earlier untouched edits."""
    results = []
    workspace = attempt / 'workspace'
    php_files = [p for p in changed if p.endswith('.php') and (workspace / p).is_file()]
    with tempfile.TemporaryDirectory(prefix='handoff-final-lint-') as tmp:
        candidate = pathlib.Path(tmp) / 'workspace'
        shutil.copytree(workspace, candidate, symlinks=True)
        shutil.rmtree(candidate / 'vendor', ignore_errors=True)
        runtime.prepare_runtime(candidate)
        for name in php_files:
            argv = ['php', '-l', '/work/' + name]
            remaining = (deadline - runtime.now()).total_seconds()
            if remaining <= 0:
                results.append({'argv': argv, 'exit': None, 'timed_out': True})
                continue
            try:
                result = subprocess.run(runtime.box(candidate, output, None, vendor, False) + argv,
                                        capture_output=True, text=True, timeout=min(30, remaining))
                results.append({'argv': argv, 'exit': result.returncode, 'stdout': result.stdout[-10000:], 'stderr': result.stderr[-10000:]})
            except subprocess.TimeoutExpired:
                results.append({'argv': argv, 'exit': None, 'timed_out': True})
    return {'state': ('pass' if all(x['exit'] == 0 for x in results) else 'fail') if php_files else 'not_applicable', 'results': results, 'scope': 'all aggregate changed PHP files'}



def post_attempt_verify(attempt, states, checks, vendor, deadline):
    """Finish only missing/timed-out checks in an independent, at-most-60-second budget."""
    if states.get('integrity', {}).get('state') != 'pass' or states.get('candidate', {}).get('state') != 'changed':
        return states
    if not (attempt / 'workspace').is_dir() or not (attempt / 'changes.diff').is_file() or not (attempt / 'changes.diff').stat().st_size:
        return states
    effective = json.loads(json.dumps(states))
    old = states.get('checks', {})
    owner, lint, pending = [], [], []
    syntax = old.get('php_syntax', {}).get('results', [])
    php_argv = [['php', '-l', '/work/' + p] for p in states['candidate'].get('changed_files', [])
                if p.endswith('.php') and (attempt / 'workspace' / p).is_file()]
    for target, commands, previous in ((owner, checks, old.get('owner', [])), (lint, php_argv, syntax)):
        for index, argv in enumerate(commands):
            prior = previous[index] if index < len(previous) and previous[index].get('argv') == argv else {}
            if type(prior.get('exit')) is int and not prior.get('timed_out'):
                target.append(prior)
            else:
                target.append({'argv': argv, 'exit': None, 'timed_out': True})
                pending.append((target, len(target) - 1, argv))
    if not pending:
        return states
    finish = min(deadline, runtime.now() + dt.timedelta(seconds=60))
    executed = 0
    if runtime.now() < finish:
        with tempfile.TemporaryDirectory(prefix='handoff-post-check-') as tmp:
            candidate = pathlib.Path(tmp) / 'workspace'
            shutil.copytree(attempt / 'workspace', candidate, symlinks=True)
            shutil.rmtree(candidate / 'vendor', ignore_errors=True)
            runtime.prepare_runtime(candidate)
            for target, index, argv in pending:
                remaining = (finish - runtime.now()).total_seconds()
                if remaining <= 0:
                    break
                executed += 1
                try:
                    result = subprocess.run(runtime.box(candidate, attempt / 'runtime', None, vendor, True) + argv,
                                            capture_output=True, text=True, timeout=remaining)
                    target[index] = {'argv': argv, 'exit': result.returncode, 'stdout': result.stdout[-10000:], 'stderr': result.stderr[-10000:], 'verification_source': 'post_attempt'}
                except subprocess.TimeoutExpired:
                    target[index] = {'argv': argv, 'exit': None, 'timed_out': True, 'verification_source': 'post_attempt'}
    effective['checks'] = {'state': ('pass' if all(x['exit'] == 0 for x in owner) else 'fail') if checks else 'not_configured',
                           'owner': owner, 'php_syntax': {'state': ('pass' if all(x['exit'] == 0 for x in lint) else 'fail') if php_argv else 'not_applicable', 'results': lint}}
    runtime.dump(attempt / 'post-attempt-verification.json', {'raw_checks': old, 'effective_checks': effective['checks'],
                 'executed_commands': executed, 'deadline': finish.isoformat(), 'reason': 'finish missing or timed-out checks independently of agent budget'})
    return effective


def main():
    parser = argparse.ArgumentParser(prog='handoff run', description=__doc__)
    parser.add_argument('--repo', type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument('--config', type=pathlib.Path, help='Default: REPO/.handoff/general-agent.json when present')
    parser.add_argument('--profile', choices=tuple(PROFILES))
    parser.add_argument('--output', type=pathlib.Path, required=True, help='New directory outside the source repository')
    parser.add_argument('--upstream-port', type=int, default=8071)
    parser.add_argument('--vendor-path', type=pathlib.Path)
    parser.add_argument('--repair-once', action='store_true')
    parser.add_argument('--max-bytes', type=int, default=250_000_000)
    parser.add_argument('--max-files', type=int, default=10000)
    parser.add_argument('--deadline', help='Optional ISO-8601 upper deadline for both attempts, lock waiting and cleanup')
    parser.add_argument('--check-json', action='append', help='Explicit owner argv arrays; replaces project checks when supplied')
    parser.add_argument('--max-seconds', type=int, default=480, help='Per attempt, including checks (maximum 720)')
    parser.add_argument('--max-turns', type=int, default=35)
    parser.add_argument('--max-tokens', type=int, default=4096)
    parser.add_argument('--request-timeout', type=int, default=240)
    parser.add_argument('request')
    args = parser.parse_args()
    try:
        repo, output = args.repo.resolve(), args.output.resolve()
        default_config = repo / '.handoff/general-agent.json'
        configuration = config(args.config or (default_config if default_config.is_file() else None))
        if args.check_json is not None:
            configuration['checks'] = [json.loads(raw) for raw in args.check_json]
            if not all(isinstance(argv, list) and argv and all(isinstance(x, str) and x and '\0' not in x for x in argv) for argv in configuration['checks']):
                raise ValueError('check-json must be a nonempty argv array')
        deadline = runtime.now() + dt.timedelta(seconds=args.max_seconds * (2 if args.repair_once else 1) + 60)
        if args.deadline:
            deadline = min(deadline, runtime.parse_deadline(args.deadline))
        if deadline <= runtime.now() or args.max_bytes < 1 or args.max_files < 1:
            raise ValueError('invalid deadline or inventory bounds')
        if not repo.is_dir() or not args.request.strip():
            raise ValueError('repository and nonempty request are required')
        if output == repo or repo in output.parents or output.exists():
            raise ValueError('output must be new and outside the repository')
        if not 1 <= args.upstream_port <= 65535 or args.upstream_port == 18080:
            raise ValueError('invalid upstream port')
        if not (1 <= args.max_seconds <= 720 and 1 <= args.max_turns <= 35 and 128 <= args.max_tokens <= 16384 and 1 <= args.request_timeout <= 300):
            raise ValueError('invalid attempt bounds')
        exclusions = runtime.validate_excluded_roots(repo, configuration.get('exclude_dirs', []))
        vendor = args.vendor_path or pathlib.Path(configuration.get('vendor_path', 'vendor'))
        vendor = (repo / vendor).resolve() if not vendor.is_absolute() else vendor.resolve()
        if not (vendor / 'autoload.php').is_file():
            raise ValueError('Composer vendor is unavailable')
    except (ValueError, OSError) as error:
        parser.error(str(error))
    output.mkdir(parents=True, mode=0o700)
    output.chmod(0o700)
    instructions = output / 'instructions.txt'
    instructions.write_text(configuration.get('instructions', ''))
    profile = args.profile or configuration.get('profile', DEFAULT_PROFILE)
    runtime.dump(output / 'configuration.json', {**configuration, 'profile': profile, 'repo': str(repo), 'vendor_path': str(vendor), 'repair_once': args.repair_once, 'deadline': deadline.isoformat()})
    initial_paths = runtime.inventory(repo, exclusions)[1]
    initial = runtime.selected_snapshot(repo, initial_paths)
    attempts, attempt_states, exit_codes = [], [], []
    repair_blocked_reason = None
    request, source = args.request, repo
    for index in range(1, 3 if args.repair_once else 2):
        if index > 1 and runtime.now() >= deadline - dt.timedelta(seconds=30):
            break
        attempt = output / f'attempt-{index}'
        request_file = output / f'request-{index}.txt'
        request_file.write_text(request)
        command = [sys.executable, str(BASE / 'local-code'), '--repo', str(source), '--output', str(attempt), '--profile', profile,
                   '--vendor-path', str(vendor), '--upstream-port', str(args.upstream_port), '--instructions-file', str(instructions),
                   '--request-file', str(request_file), '--max-seconds', str(args.max_seconds), '--max-turns', str(args.max_turns),
                   '--max-tokens', str(args.max_tokens), '--request-timeout', str(args.request_timeout), '--deadline', deadline.isoformat(),
                   '--max-bytes', str(args.max_bytes), '--max-files', str(args.max_files)]
        if index == 1:
            for directory in exclusions:
                command += ['--exclude-dir', directory]
        for argv in configuration.get('checks', []):
            command += ['--check-json', json.dumps(argv)]
        with (output / f'console-{index}.txt').open('w') as console:
            result = run_attempt(command, console, deadline)
        exit_codes.append(result.returncode)
        states = read_json(attempt / 'states.json') if (attempt / 'states.json').exists() else {'agent': {'state': 'error', 'reason': 'missing_artifacts'}, 'integrity': {'state': 'fail'}}
        states = post_attempt_verify(attempt, states, configuration.get('checks', []), vendor, deadline)
        attempts.append(attempt)
        attempt_states.append(states)
        if index == 1 and args.repair_once and not idle_confirmed(attempt):
            repair_blocked_reason = 'server_idle_not_confirmed'
        if result.returncode == 124:
            repair_blocked_reason = 'outer_attempt_deadline'
        if result.returncode == 124 or index != 1 or not args.repair_once or not repair_allowed(attempt, states):
            break
        failed = [{'argv': x.get('argv'), 'exit': x['exit'], 'stdout': x.get('stdout', '')[-6000:], 'stderr': x.get('stderr', '')[-6000:]} for x in failures(states)]
        request = args.request + '\n\nOne repair attempt: the existing workspace contains your previous candidate. Preserve useful changes and fix the failed checks below. Do not weaken tests or change test configuration to make them pass.\n' + json.dumps(failed, ensure_ascii=False)
        source = attempt / 'workspace'
    final = dict(attempt_states[-1])
    source_unchanged = initial == runtime.selected_snapshot(repo, initial_paths) and initial_paths == runtime.inventory(repo, exclusions)[1]
    valid = all(s.get('integrity', {}).get('state') == 'pass' for s in attempt_states) and source_unchanged
    changed = []
    aggregate_error = None
    if valid:
        try:
            changed = aggregate(attempts, output)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            valid = False
            aggregate_error = str(error)
    final['integrity'] = {**final.get('integrity', {}), 'state': 'pass' if valid else 'fail', 'original_source_unchanged': source_unchanged, 'aggregate_error': aggregate_error}
    final['candidate'] = {'state': 'changed' if changed else 'no_change', 'changed_files': changed}
    checks = final.get('checks', {})
    if valid and changed:
        checks['php_syntax'] = aggregate_php_syntax(attempts[-1], changed, vendor, output, deadline)
        final['checks'] = checks
    owner = checks.get('owner', [])
    verified = valid and bool(changed) and bool(owner) and all(x.get('exit') == 0 for x in owner) and checks.get('state') == 'pass' and checks.get('php_syntax', {}).get('state') in ('pass', 'not_applicable')
    final['evaluation'] = {'mechanically_verified': verified, 'semantic': 'unverified', 'agent_completed': final.get('agent', {}).get('state') == 'completed', 'attempts': len(attempts), 'attempt_exit_codes': exit_codes, 'repair_blocked_reason': repair_blocked_reason}
    runtime.dump(output / 'states.json', final)
    print(json.dumps({'output': str(output), **final}, indent=2))
    return 0 if verified else 1


if __name__ == '__main__':
    raise SystemExit(main())
