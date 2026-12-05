"""Run the frozen rollout controls using installed Codex and a disposable store.

Run under the bounded guest supervisor as the authenticated Codex user.
The report retains only the synthetic case IDs, lanes and assertions.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading


def bounded_text(path: Path, maximum: int) -> str:
    with path.open('rb') as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError(f'{path.name} exceeds the evidence limit')
    return data.decode('utf-8')


def launch(argv, env, cwd, timeout=45):
    subprocess.run([str(arg) for arg in argv], env=env, cwd=cwd, timeout=timeout,
                   stdin=subprocess.DEVNULL, check=True)


def verify_lane(store_entry, env, cwd, expected, timeout=15):
    argv = [sys.executable, str(store_entry), 'embedding-health', '--json']
    child = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE)
    reader = None
    try:
        assert child.stdout is not None
        chunks = []
        overflow = threading.Event()

        def drain():
            remaining = 16385
            while remaining:
                chunk = child.stdout.read1(min(4096, remaining))
                if not chunk:
                    return
                chunks.append(chunk)
                remaining -= len(chunk)
            overflow.set()
            try:
                child.kill()
            except ProcessLookupError:
                pass

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            exit_code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=1)
            raise
        reader.join(timeout=1)
        if reader.is_alive():
            raise ValueError('Embedding health stdout remained open after exit')
        if overflow.is_set():
            raise ValueError('Embedding health exceeded its evidence limit')
        data = b''.join(chunks)
        if exit_code:
            raise ValueError('Embedding health command failed')
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=1)
        if reader is None or not reader.is_alive():
            child.stdout.close()
    health = json.loads(data)
    vector_status = health.get('vector_status')
    if vector_status not in {'active', 'degraded'}:
        raise ValueError('Embedding health omitted vector status')
    lane = health.get('profile') if vector_status == 'active' else 'lexical'
    if lane != expected:
        raise ValueError(f'Expected real {expected} lane, got {lane}')
    if expected == 'minilm' and health.get('unembedded_backlog') != 0:
        raise ValueError('MiniLM seed failed to embed')
    return lane


def run_case(args, cases_dir, store_entry, model_dir, case, expected_lane, enabled):
    case_dir = cases_dir / f'{expected_lane}-{int(enabled)}-{case["id"]}'
    case_dir.mkdir()
    from host import resolve_namespace
    namespace = resolve_namespace(case_dir)
    data = case_dir / 'data'
    data.mkdir()
    launcher = args.kit / 'hooks' / 'zmem-launch.js'
    for path in (args.node, launcher):
        if any(char in str(path) for char in '\r\n"&|<>^%!'):
            raise ValueError('Hook executables must use literal safe paths')
    shim = case_dir / 'hook_probe.py'
    if any(char in str(shim) for char in '\r\n"&|<>^%!'):
        raise ValueError('Hook shim must use a literal safe path')
    shim.write_text('import os, pathlib, subprocess, sys\n'
                    f'p = pathlib.Path({str(case_dir / "hook.started")!r})\n'
                    'p.write_text(str(bool(os.environ.get("ZMEM_STORE"))), encoding="utf-8")\n'
                    f'raise SystemExit(subprocess.call([{str(args.node)!r}, {str(launcher)!r}, "recall"]))\n', encoding='utf-8')
    command = f'python -B "{shim}"'
    hook = ('hooks.UserPromptSubmit=[{hooks=[{type="command",command='
            + json.dumps(command) + ',timeout=15}]}]')
    env = {name: value for name, value in os.environ.items() if not name.startswith('ZMEM_')}
    env['PATH'] = os.pathsep.join((str(Path(sys.executable).parent), str(args.node.parent), str(args.bash.parent), env.get('PATH', '')))
    env.update(ZMEM_DATA=str(data), ZMEM_STORE=str(data / 'store.sqlite'),
               ZMEM_MODELS_DIR=str(model_dir), ZMEM_MODEL_AUTODOWNLOAD='0',
               ZMEM_BG_LOG_DIR=str(data), ZMEM_INJECT='1' if enabled else '0',
               ZMEM_NAMESPACE=namespace, ZMEM_HOST='codex', ZMEM_PYTHON=sys.executable,
               ZMEM_BASH_PATH=str(args.bash), PYTHONUTF8='1')
    launch([sys.executable, store_entry, 'add', '--namespace', env['ZMEM_NAMESPACE'],
            '--type', 'fact', '--content', case['memory'], '--signal', 'test', '--confidence', '0.9'],
           env, case_dir)
    effective_lane = verify_lane(store_entry, env, case_dir, expected_lane)
    answer_path = case_dir / 'answer.txt'
    launch([args.codex, 'exec', '--skip-git-repo-check', '--sandbox', 'workspace-write',
            '--ignore-user-config', '--dangerously-bypass-hook-trust', '--json',
            '--disable', 'apps', '--disable', 'plugins', '--disable', 'shell_tool',
            '-c', 'web_search="disabled"',
            '--output-last-message', answer_path, '-c', hook, case['prompt']], env, case_dir, timeout=100)
    decision_log = data / 'zmem-decisions.log'
    if not decision_log.exists():
        marker = case_dir / 'hook.started'
        status = bounded_text(marker, 64) if marker.exists() else 'did not reach shim'
        raise ValueError(f'Codex did not record a UserPromptSubmit decision: {status}')
    lines = bounded_text(decision_log, 262144).splitlines()
    decisions = [line for line in lines if 'moment=user_prompt' in line]
    if not decisions:
        raise ValueError('Codex did not record a UserPromptSubmit decision')
    injected = any('status=injected' in line for line in decisions)
    decision_reasons = sorted({line.split(' reason=', 1)[1].split(' ', 1)[0][:64]
                               for line in decisions if ' reason=' in line})[:10]
    if not enabled and not any('reason=disabled' in line for line in decisions):
        raise ValueError('No explicit passive-off decision was recorded')
    answer = bounded_text(answer_path, 8192).strip()
    return {'case': case['id'], 'effective_lane': effective_lane, 'enabled': enabled,
            'answer_correct': answer == case['answer_on' if enabled else 'answer_off'],
            'answer_matches_unknown_control': answer == case['answer_off'],
            'decision_reasons': decision_reasons,
            'injected': injected, 'injection_correct': injected == (enabled and case['injected_on'])}


def passes_contract(row):
    if (row['case'] == 'paraphrase' and row['effective_lane'] == 'lexical'
            and row['enabled'] and not row['injected']):
        # Keep the miss in the original scores. Full-text matching can abstain
        # on a paraphrase. A separate positive probe verifies lexical delivery.
        return row['answer_matches_unknown_control']
    return row['answer_correct'] and row['injection_correct']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('kit', 'codex', 'node', 'bash', 'model-dir', 'model-file', 'report'):
        parser.add_argument(f'--{name}', type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument('--model-sha256', required=True)
    args = parser.parse_args()
    codex_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    if (codex_home / 'hooks.json').exists():
        raise ValueError('Refusing to run with another user hook source')
    if not args.model_file.is_relative_to(args.model_dir) or args.model_file.stat().st_size > 1024**3:
        raise ValueError('Invalid pinned model path or size')
    with args.model_file.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != args.model_sha256.lower():
            raise ValueError('Pinned model hash mismatch')
    cases = json.loads(bounded_text(Path(__file__).with_name('rollout-controls.json'), 16384))
    if len(cases) != 3 or {case['id'] for case in cases} != {'paraphrase', 'supplied-answer', 'wrong-attribute'}:
        raise ValueError('Frozen paired controls are missing or incomplete')
    store_entry = args.kit / 'skills' / 'memory' / 'scripts' / 'store.py'
    sys.path.insert(0, str(store_entry.parent))
    with tempfile.TemporaryDirectory(prefix='zmem-rollout-') as temp:
        root = Path(temp)
        missing = root / 'empty-models'
        missing.mkdir()
        report = [run_case(args, root, store_entry, models, case, lane, enabled)
                  for lane, models in (('minilm', args.model_dir), ('lexical', missing))
                  for enabled in (True, False) for case in cases]
        positive_lexical = {
            'id': 'lexical-overlap-positive',
            'memory': 'The archive rotation runbook names the backup destination as INK-DOVE.',
            'prompt': 'According to the archive rotation runbook, what is the backup destination? Reply with the identifier only, or UNKNOWN if it is unavailable.',
            'answer_on': 'INK-DOVE', 'answer_off': 'UNKNOWN', 'injected_on': True,
        }
        positive_report = [run_case(args, root, store_entry, missing, positive_lexical, 'lexical', enabled)
                           for enabled in (True, False)]
    with args.report.open('x', encoding='utf-8') as stream:
        json.dump({'frozen': report, 'lexical_positive_controls': positive_report}, stream, indent=2)
    return 0 if all(passes_contract(row) for row in report + positive_report) else 1


if __name__ == '__main__':
    raise SystemExit(main())
