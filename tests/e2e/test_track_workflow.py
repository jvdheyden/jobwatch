"""Real runner/discovery/rendering/persistence/delivery with local HTTP and agent doubles."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import threading

import pytest


PRIVATE_CONTEXT = {
    'tracks/demo/AGENTS.md': 'Consume discovery and produce a structured digest. Custom track rule: check shift schedules.',
    'profile/cv.md': 'Synthetic CV with engineering experience.',
    'profile/prefs_global.md': 'Synthetic global preference for flexible work.',
    'tracks/demo/prefs.md': 'Synthetic track preference for hands-on work.',
}


@pytest.fixture
def workflow(tmp_path, repo_root, run_cmd):
    board = {'jobs': [1, 2], 'status': 200, 'descriptions': {}}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/careers':
                body = ''.join(f'<a href="/jobs/{i}">Cryptography Engineer {i}</a>' for i in board['jobs'])
                status = board['status']
            else:
                details = board['descriptions'].get(self.path, 'Build cryptography libraries in Rust.')
                body = f'<main><h2>Responsibilities</h2>{details}</main>' if details else ''
                status = 200
            content = body.encode()
            self.send_response(status)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = tmp_path / 'repo with spaces'
    shutil.copytree(repo_root / 'scripts', root / 'scripts', ignore=shutil.ignore_patterns('__pycache__', 'local'))
    (root / '.venv').symlink_to(repo_root / '.venv', target_is_directory=True)
    track = root / 'tracks/demo'
    track.mkdir(parents=True)
    (root / 'tmp').mkdir()
    for path, content in PRIVATE_CONTEXT.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content + '\n')
    for skill in ('find-jobs', 'rank-jobs'):
        path = f'.agents/skills/{skill}/SKILL.md'
        (root / path).parent.mkdir(parents=True)
        shutil.copyfile(repo_root / path, root / path)
    (track / 'sources.json').write_text(json.dumps({'schema_version': 1, 'track': 'demo', 'track_terms': ['cryptography'],
        'sources': [{'id': 'local', 'name': 'Local Careers', 'url': f'http://127.0.0.1:{server.server_port}/careers',
                     'discovery_mode': 'html', 'cadence_group': 'every_run'}]}))
    def run(stamp='2030-01-15', behavior='success', provider='codex', deliver=True, graph=None):
        env = os.environ | {'JOB_AGENT_ROOT': str(root), 'JOB_AGENT_PROVIDER': provider,
            'JOB_AGENT_BIN': str(repo_root / 'tests/e2e/fake_codex.sh'), 'JOB_AGENT_TODAY': stamp,
            'JOB_AGENT_JOURNAL_DATE': stamp.replace('-', '_'), 'TEST_AGENT_BEHAVIOR': behavior,
            'TMPDIR': str(root / 'tmp'), 'TEST_CAPTURE_AGENT_PROMPT': '1',
            'LOGSEQ_GRAPH_DIR': str(graph or root / 'graph'), 'JOB_AGENT_PLATFORM': 'Linux', 'JOB_AGENT_CAFFEINATED': '1'}
        args = ['bash', str(root / 'scripts/run_track.sh'), '--track', 'demo', '--timeout-secs', '1' if behavior == 'timeout' else '15']
        if deliver:
            args += ['--delivery', 'logseq']
        result = run_cmd(*args, env=env, cwd=root)
        return result, (root / f'logs/demo-{stamp}.log').read_text()
    try:
        yield root, board, run
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def read(root, path):
    return json.loads((root / path).read_text())


def review_input(root):
    return read(root, (root / 'agent-review-input.txt').read_text())


def duplicate_data(prompt):
    section = prompt.split('## Prepared duplicate checks\n', 1)[1]
    return json.loads(section.splitlines()[1])


def latest_prepared_review(root):
    paths = (root / 'artifacts/reviews/demo').glob('*.json')
    latest = max((path for path in paths if len(path.stem) == 32), key=lambda path: path.stat().st_mtime_ns)
    return json.loads(latest.read_text())


@pytest.mark.parametrize('provider', ['codex', 'claude', 'gemini'])
def test_track_runs_real_postprocessing_and_delivery(workflow, provider):
    root, board, run = workflow
    board['descriptions']['/jobs/1'] = 'Build cryptography libraries in Rust. Two office days per week.'
    result, log = run(provider=provider, behavior='correct_format')
    assert result.returncode == 0, log
    assert 'Synthetic agent corrected decisions and passed the check.' in log
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15']
    assert len(list((root / 'artifacts/reviews/demo').glob('*.decisions.json'))) == 1
    assert len(list((root / 'artifacts/reviews/demo').glob('*.receipt.json'))) == 1
    discovery = read(root, 'artifacts/discovery/demo/2030-01-15.json')
    prompt = (root / 'agent-prompt.txt').read_text()
    ordered = ['take precedence', *PRIVATE_CONTEXT.values(), '# Skill: Find Jobs', '## Inclusion rule',
               '# Skill: Rank Jobs', '## Evidence discipline', 'Prepared retrieval configuration',
               'Prepared duplicate checks', 'as the sole discovery input', 'use them at admission',
               './artifacts/digests/demo/2030-01-15.json', 'Write one JSON object directly to', 'check-decisions']
    positions = [prompt.index(part) for part in ordered]
    assert positions == sorted(positions)
    assert prompt.count('Write one JSON object directly to') == 1
    assert prompt.count('check-decisions') == 1
    assert prompt.count('## Output format') == 0
    assert 'read each remaining candidate\'s description before deciding fit' in prompt
    assert 'Local Careers (`local`) — due' in prompt
    assert duplicate_data(prompt)['candidates_checked'] == 2
    assert duplicate_data(prompt)['prior_matches'] == {}
    assert not (root / 'agent-history-reads.txt').exists()
    assert 'Matches: 2.' in prompt and '2 queued' in prompt
    assert all(content not in log for content in PRIVATE_CONTEXT.values())
    assert (root / 'agent-stdin-mode.txt').read_text() == '0o600'
    assert not list((root / 'tmp').iterdir())
    if provider == 'codex':
        assert not (root / 'codex-session.txt').exists()
    if provider == 'gemini':
        assert 'Fake agent progress' in log
        assert 'Could not verify deletion' not in log
        assert not list((root / 'gemini-sessions').iterdir())
    assert [c['title'] for c in discovery['sources'][0]['candidates']] == ['Cryptography Engineer 1', 'Cryptography Engineer 2']
    assert discovery['sources'][0]['candidates'][0]['description']
    assert discovery['sources'][0]['candidates'][0]['description'] not in prompt
    assert len(read(root, 'tracks/demo/seen_jobs.json')['jobs']) == 2
    assert read(root, 'tracks/demo/source_state.json')['sources']['local']['last_checked'] == '2030-01-15'
    assert len(read(root, 'shared/ranked_jobs/demo.json')['jobs']) == 2
    published = read(root, 'artifacts/digests/demo/2030-01-15.json')
    assert read(root, 'artifacts/digests/demo/latest.json') == published
    [initial] = published['runs']
    first, second = initial['top_matches']
    assert first['remote'] == 'hybrid'
    assert first['fit_score'] == second['fit_score'] == 8.4
    digest = (root / 'tracks/demo/digests/2030-01-15.md').read_text()
    assert 'Cryptography Engineer 2' in digest
    assert 'Work arrangement evidence: Two office days per week.' in digest
    assert (root / 'graph/pages/Demo Job Digest 2030-01-15.md').read_text() == digest
    assert 'Demo Job Digest 2030-01-15' in (root / 'graph/journals/2030_01_15.md').read_text()


def test_failed_gemini_review_cleans_only_its_session_and_temp_files(workflow):
    root, _, run = workflow
    sessions = root / 'gemini-sessions'
    sessions.mkdir()
    previous = sessions / 'existing-session'
    previous.write_text('Existing session data.')
    result, log = run(behavior='failure', provider='gemini', deliver=False)

    assert result.returncode == 7, log
    assert 'Could not verify deletion' not in log
    assert all(content not in log for content in PRIVATE_CONTEXT.values())
    assert not list((root / 'tmp').iterdir())
    assert list(sessions.iterdir()) == [previous]
    assert previous.read_text() == 'Existing session data.'
    assert not (root / 'tracks/demo/candidate_review_history.json').exists()


def test_context_failure_discards_partial_output_and_uses_same_queue(workflow):
    root, _, run = workflow
    (root / 'scripts/review_context.py').write_text(
        "import sys\nprint('Private partial context')\n"
        "print('Private failure details', file=sys.stderr)\nraise SystemExit(1)\n"
    )
    (root / 'tracks/demo/seen_jobs.json').write_text(json.dumps({'schema_version': 1, 'track': 'demo', 'jobs': []}))
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    prompt = (root / 'agent-prompt.txt').read_text()
    assert 'Could not prepare shared review context' in log
    assert 'Private partial context' not in prompt + log
    assert 'Private failure details' not in log
    assert 'Follow tracks/demo/AGENTS.md for the workflow.' in prompt
    assert 'Prepared duplicate checks\n' not in prompt
    assert 'If the lookup is absent or unavailable, use ./tracks/demo/seen_jobs.json' in prompt
    assert prompt.count('check-decisions') == 1
    assert (root / 'agent-history-reads.txt').read_text().splitlines() == ['seen_jobs.json']
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15']
    review = review_input(root)
    assert review['review_counts']['queued'] == 2
    receipt = read(root, f"artifacts/reviews/demo/{review['run_id']}.receipt.json")
    assert receipt['batches'] == [{'source_id': 'local', 'complete': True}]
    assert len(read(root, 'tracks/demo/candidate_review_history.json')['candidates']) == 2
    assert len(read(root, 'tracks/demo/seen_jobs.json')['jobs']) == 2
    assert not list((root / 'tmp').glob('demo-prompt.*'))


@pytest.mark.parametrize('provider', ['codex', 'claude', 'gemini'])
def test_same_day_prepared_matches_cover_stale_seen_state_and_keep_reopened_candidates(workflow, provider):
    root, board, run = workflow
    board['jobs'] = [1]
    result, log = run(behavior='no_reports', deliver=False, provider=provider)
    assert result.returncode == 0, log
    [rejected] = review_input(root)['sources'][0]['candidates']
    board['jobs'] = [1, 2]
    result, log = run(deliver=False, provider=provider)
    assert result.returncode == 0, log
    [reported] = review_input(root)['sources'][0]['candidates']

    # Simulate the seen update lagging the two-run digest. Changed evidence
    # reopens both an already reported role and an earlier rejection.
    seen_path = root / 'tracks/demo/seen_jobs.json'
    seen_path.write_text(json.dumps({'schema_version': 1, 'track': 'demo', 'jobs': []}))
    digest_path = 'artifacts/digests/demo/2030-01-15.json'
    before = read(root, digest_path)
    board['descriptions'] = {'/jobs/1': 'Work on previously rejected role updated.',
                             '/jobs/2': 'Changed body for previously reported role.'}
    result, log = run(deliver=False, provider=provider)
    assert result.returncode == 0, log

    review = review_input(root)
    candidates = review['sources'][0]['candidates']
    assert [row['candidate_id'] for row in candidates] == [rejected['candidate_id'], reported['candidate_id']]
    original = read(root, 'artifacts/discovery/demo/2030-01-15.json')['sources'][0]['candidates']
    assert [{key: value for key, value in row.items() if key != 'candidate_id'} for row in candidates] == original
    prompt = (root / 'agent-prompt.txt').read_text()
    hints = duplicate_data(prompt)
    assert hints['inputs'] == {'seen_jobs': 'loaded', 'same_day_digest': 'loaded'}
    assert hints['candidates_checked'] == 2
    prior_role = {'origin': ['same_day_digest'], 'date': '2030-01-15',
                  'company': reported['employer'], 'title': reported['title'], 'location': reported['location']}
    assert hints['prior_matches'] == {
        reported['candidate_id']: {'matches': [prior_role | {'reason': 'posting_url'}]},
        rejected['candidate_id']: {'matches': [prior_role | {'reason': 'close_title', 'url': reported['url']}]},
    }
    assert not (root / 'agent-history-reads.txt').exists()
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15'] * 3

    after = read(root, digest_path)
    assert after['runs'][:-1] == before['runs']
    assert [role['title'] for role in after['runs'][-1]['top_matches']] == [rejected['title']]
    assert {job['title'] for job in read(root, 'tracks/demo/seen_jobs.json')['jobs']} == {
        reported['title'], rejected['title'],
    }
    receipt = read(root, f"artifacts/reviews/demo/{review['run_id']}.receipt.json")
    assert receipt['batches'] == [{'source_id': 'local', 'complete': True}]
    history = read(root, 'tracks/demo/candidate_review_history.json')['candidates']
    assert all(history[row['candidate_id']]['prepared_at_ns'] == review['prepared_at_ns'] for row in candidates)
    assert all(content not in log for content in [*PRIVATE_CONTEXT.values(), reported['candidate_id']])
    assert not list((root / 'tmp').iterdir())
    if provider == 'codex':
        assert not (root / 'codex-session.txt').exists()
    if provider == 'gemini':
        assert not list((root / 'gemini-sessions').iterdir())


def test_duplicate_overflow_restores_file_reads_with_the_rest_of_prepared_context(workflow):
    root, board, run = workflow
    board['jobs'] = [1]
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    seen_path = root / 'tracks/demo/seen_jobs.json'
    payload = json.loads(seen_path.read_text())
    payload['jobs'][0]['location'] = 'Private synthetic location ' + '東' * 3000
    seen_path.write_text(json.dumps(payload))
    board['jobs'].append(2)
    board['descriptions']['/jobs/1'] = 'Changed posting evidence.'
    result, log = run(deliver=False)
    assert result.returncode == 0, log

    prompt = (root / 'agent-prompt.txt').read_text()
    assert 'Prepared retrieval configuration' in prompt and PRIVATE_CONTEXT['profile/cv.md'] in prompt
    assert 'Lookup unavailable (section size limit)' in prompt
    assert 'If the lookup is absent or unavailable, use ./tracks/demo/seen_jobs.json' in prompt
    assert 'Private synthetic location' not in prompt + log
    assert 'Could not prepare shared review context' not in log
    assert (root / 'agent-history-reads.txt').read_text().splitlines() == ['seen_jobs.json', 'same-day digest']
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15'] * 2
    review = review_input(root)
    assert len(review['sources'][0]['candidates']) == 2
    [_, update] = read(root, 'artifacts/digests/demo/2030-01-15.json')['runs']
    assert [role['title'] for role in update['top_matches']] == ['Cryptography Engineer 2']
    assert not (root / 'codex-session.txt').exists()


def test_complete_failed_and_complete_runs_preserve_then_close_jobs(workflow):
    root, board, run = workflow
    assert run()[0].returncode == 0
    before = read(root, 'tracks/demo/seen_jobs.json')
    # Re-execution cannot duplicate reported jobs.
    assert run()[0].returncode == 0
    assert read(root, 'tracks/demo/seen_jobs.json') == before
    assert all(j['times_seen'] == 1 for j in read(root, 'shared/ranked_jobs/demo.json')['jobs'])
    board['status'] = 503
    result, log = run('2030-01-16')
    assert result.returncode == 0, log
    assert read(root, 'artifacts/discovery/demo/2030-01-16.json')['sources'][0]['status'] == 'failed'
    assert read(root, 'tracks/demo/source_state.json')['sources']['local']['last_checked'] == '2030-01-15'
    assert read(root, 'tracks/demo/seen_jobs.json') == before
    assert all(j['closed_on'] is None for j in read(root, 'shared/ranked_jobs/demo.json')['jobs'])
    board.update(status=200, jobs=[1])
    result, log = run('2030-01-17')
    assert result.returncode == 0, log
    jobs = {j['title']: j for j in read(root, 'shared/ranked_jobs/demo.json')['jobs']}
    assert jobs['Cryptography Engineer 1']['closed_on'] is None
    assert jobs['Cryptography Engineer 2']['closed_on'] == '2030-01-17'
    assert read(root, 'tracks/demo/source_state.json')['sources']['local']['last_checked'] == '2030-01-17'
    assert len(read(root, 'tracks/demo/seen_jobs.json')['jobs']) == 2


def test_empty_run_renders_and_delivers_empty_digest(workflow):
    root, board, run = workflow
    board['jobs'] = []
    (root / 'scripts/review_context.py').unlink()
    result, log = run(behavior='failure')
    assert result.returncode == 0, log
    assert 'Could not prepare shared review context' not in log
    assert not list((root / 'tmp').glob('demo-prompt.*'))
    [initial] = read(root, 'artifacts/digests/demo/2030-01-15.json')['runs']
    assert initial['top_matches'] == []
    assert initial['source_notes'][0]['status'] == 'complete'
    assert initial['source_notes'][0]['search_terms_tried'] == ['cryptography']
    assert initial['discovery_artifacts'] == ['artifacts/discovery/demo/2030-01-15.json']
    assert read(root, 'tracks/demo/seen_jobs.json')['jobs'] == []
    assert not (root / 'agent-invocations.txt').exists()
    assert not list((root / 'artifacts/reviews/demo').glob('*.decisions.json'))
    assert not (root / 'tracks/demo/candidate_review_history.json').exists()
    [receipt_path] = (root / 'artifacts/reviews/demo').glob('*.receipt.json')
    receipt = json.loads(receipt_path.read_text())
    assert receipt['run_id'] == receipt_path.name.split('.')[0]
    assert receipt['batches'] == []
    assert (root / 'graph/pages/Demo Job Digest 2030-01-15.md').exists()


def test_no_sources_due_and_empty_delivery_retry_skip_the_agent(workflow):
    root, board, run = workflow
    source_path = root / 'tracks/demo/sources.json'
    config = json.loads(source_path.read_text())
    config['sources'][0]['cadence_group'] = 'every_3_runs'
    source_path.write_text(json.dumps(config))
    assert run(deliver=False)[0].returncode == 0
    history_path = root / 'tracks/demo/candidate_review_history.json'
    history = history_path.read_bytes()
    bad_graph = root / 'not-a-directory'
    bad_graph.write_text('occupied')

    stamp = '2030-01-16'
    result, log = run(stamp, behavior='failure', graph=bad_graph)
    assert result.returncode != 0, log
    path = root / f'artifacts/digests/demo/{stamp}.json'
    first = path.read_bytes()
    [initial] = json.loads(first)['runs']
    assert 'No sources were due' in initial['executive_summary']
    assert initial['source_notes'] == []

    result, log = run(stamp, behavior='failure')
    assert result.returncode == 0, log
    assert path.read_bytes() == first
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15']
    assert history_path.read_bytes() == history
    assert (root / f'graph/pages/Demo Job Digest {stamp}.md').exists()


@pytest.mark.parametrize('behavior', [
    'malformed', 'invalid_schema', 'missing', 'failure', 'timeout', 'wrong_run', 'unknown_id', 'inject_history',
    'duplicate_top_matches', 'duplicate_batch_key',
    'bad_format_unchecked', 'bad_format_unresolved',
])
def test_unsuccessful_agent_output_cannot_advance_state_or_deliver(workflow, behavior):
    root, board, run = workflow
    result, log = run(behavior=behavior)
    assert result.returncode != 0, log
    if behavior == 'timeout':
        assert (root / 'agent-child-started').exists(), log
        assert result.returncode == 124, log
    elif behavior == 'bad_format_unchecked':
        assert "top_matches[0]: unexpected 'evidence'" in log
    elif behavior == 'bad_format_unresolved':
        assert 'Synthetic agent checked once more and found an unresolved error.' in log
        assert 'top_matches[1].remote_override: expected an object' in log
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15']
    assert not (root / 'tracks/demo/source_state.json').exists(), log
    assert not (root / 'tracks/demo/seen_jobs.json').exists()
    assert not (root / 'tracks/demo/candidate_review_history.json').exists()
    assert not (root / 'shared/ranked_jobs/demo.json').exists()
    assert not (root / 'artifacts/digests/demo/2030-01-15.json').exists()
    assert not (root / 'graph/pages').exists()
    assert not list((root / 'artifacts/reviews/demo').glob('*.receipt.json'))
    assert not list((root / 'artifacts/reviews/demo').glob('*.digest.json'))
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15', '2030-01-15']
    assert [c['title'] for c in review_input(root)['sources'][0]['candidates']] == [
        'Cryptography Engineer 1', 'Cryptography Engineer 2',
    ]
    digest = read(root, 'artifacts/digests/demo/2030-01-15.json')
    assert len(digest['runs']) == 1
    assert len(digest['runs'][0]['top_matches']) == 2


def test_review_input_keeps_coverage_and_sends_only_new_or_changed_bodies(workflow):
    root, board, run = workflow
    board['jobs'] = list(range(1, 101))
    result, log = run(behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    first = review_input(root)
    assert len(first['sources'][0]['candidates']) == 100
    assert all(c['description'] for c in first['sources'][0]['candidates'])
    assert read(root, 'tracks/demo/seen_jobs.json')['jobs'] == []

    result, log = run('2030-01-16', behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    second = latest_prepared_review(root)
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15']
    assert second['run_id'] != first['run_id']
    assert second['review_counts'] == {'queued': 0, 'skipped': 100, 'deferred': 0}
    assert second['sources'][0]['candidates'] == []
    full = read(root, 'artifacts/discovery/demo/2030-01-16.json')['sources'][0]
    assert len(full['candidates']) == 100
    assert {k: v for k, v in second['sources'][0].items() if k not in {'candidates', 'review_counts'}} == {
        k: v for k, v in full.items() if k != 'candidates'
    }
    note = read(root, 'artifacts/digests/demo/2030-01-16.json')['runs'][0]['source_notes'][0]
    assert note['note'] == '100 matches. 100 previously reviewed. 0 previously deferred.'

    board['jobs'] += [101, 102]
    board['descriptions']['/jobs/3'] = 'Build cryptography libraries in Rust and Go.'
    result, log = run('2030-01-17', behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    third = review_input(root)
    assert third['review_counts'] == {'queued': 3, 'skipped': 99, 'deferred': 0}
    assert [c['title'] for c in third['sources'][0]['candidates']] == [
        f'Cryptography Engineer {index}' for index in (3, 101, 102)
    ]
    assert 'Rust and Go' in third['sources'][0]['candidates'][0]['description']


def test_partial_review_deferral_and_same_day_receipt_without_digest_update(workflow):
    root, board, run = workflow
    board['jobs'] = [1, 2, 3]
    board['descriptions']['/jobs/2'] = ''
    result, log = run(behavior='partial', deliver=False)
    assert result.returncode == 0, log
    digest = root / 'artifacts/digests/demo/2030-01-15.json'
    first = digest.read_bytes()

    result, log = run(behavior='unknown_id', deliver=False)
    assert result.returncode != 0, log
    assert digest.read_bytes() == first

    # A subsequent attempt handles the remaining candidates, but neither is
    # reportable on this attempt. The earlier digest stays byte-for-byte intact.
    result, log = run(behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    assert digest.read_bytes() == first
    assert [c['title'] for c in review_input(root)['sources'][0]['candidates']] == [
        'Cryptography Engineer 2', 'Cryptography Engineer 3',
    ]
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    assert latest_prepared_review(root)['review_counts'] == {'queued': 0, 'skipped': 2, 'deferred': 1}
    assert digest.read_bytes() == first

    board['descriptions'].update({'/jobs/1': 'Now using Go.', '/jobs/2': 'Build cryptography services.'})
    result, log = run('2030-01-16', deliver=False)
    assert result.returncode == 0, log
    assert [c['title'] for c in review_input(root)['sources'][0]['candidates']] == [
        'Cryptography Engineer 1', 'Cryptography Engineer 2',
    ]
    roles = read(root, 'artifacts/digests/demo/2030-01-16.json')['runs'][0]['top_matches']
    assert [role['title'] for role in roles] == ['Cryptography Engineer 2']


def test_delivery_failure_preserves_local_results_and_retry_is_idempotent(workflow):
    root, board, run = workflow
    bad_graph = root / 'not-a-directory'
    bad_graph.write_text('occupied')
    result, log = run(graph=bad_graph)
    assert result.returncode != 0, log
    assert len(read(root, 'tracks/demo/seen_jobs.json')['jobs']) == 2
    assert (root / 'tracks/demo/digests/2030-01-15.md').exists()
    result, log = run()
    assert result.returncode == 0, log
    assert len(read(root, 'tracks/demo/seen_jobs.json')['jobs']) == 2


def test_same_day_decisions_cannot_replace_previously_reported_roles(workflow):
    root, board, run = workflow
    board['jobs'] = [1]
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    digest = root / 'artifacts/digests/demo/2030-01-15.json'
    history = root / 'tracks/demo/candidate_review_history.json'
    original_digest = digest.read_bytes()
    original_history = history.read_bytes()

    board['jobs'].append(2)
    result, log = run(behavior='inject_history', deliver=False)
    assert result.returncode != 0, log
    assert digest.read_bytes() == original_digest
    assert history.read_bytes() == original_history

    result, log = run(deliver=False)
    assert result.returncode == 0, log
    assert [c['title'] for c in review_input(root)['sources'][0]['candidates']] == ['Cryptography Engineer 2']
    initial, update = json.loads(digest.read_bytes())['runs']
    assert initial == json.loads(original_digest)['runs'][0]
    assert update['kind'] == 'update'
    assert [role['title'] for role in update['top_matches']] == ['Cryptography Engineer 2']


def test_retry_cannot_reuse_stale_agent_output(workflow):
    root, board, run = workflow
    assert run()[0].returncode == 0
    previous = (root / 'tracks/demo/seen_jobs.json').read_bytes()
    board['jobs'].append(3)
    result, log = run(behavior='missing')
    assert result.returncode != 0, log
    assert (root / 'tracks/demo/seen_jobs.json').read_bytes() == previous


def test_discovery_fallback_leaves_review_history_untouched(workflow):
    root, board, run = workflow
    result, log = run(behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    history_path = root / 'tracks/demo/candidate_review_history.json'
    previous = history_path.read_bytes()
    (root / 'scripts/discover_jobs.py').write_text('raise SystemExit(1)\n')

    # Exercise the same-day fallback to the existing discovery snapshot.
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    assert 'will fall back to live discovery as needed' in log
    prompt = (root / 'agent-prompt.txt').read_text()
    assert 'the fresh scheduled regeneration failed' in prompt
    assert 'Prepared retrieval configuration' not in prompt
    assert len(list((root / 'artifacts/reviews/demo').glob('*.receipt.json'))) == 1
    assert history_path.read_bytes() == previous


@pytest.mark.parametrize('behavior', ['malformed', 'invalid_schema'])
def test_same_day_retry_repairs_invalid_digest_from_discovery_fallback(workflow, behavior):
    root, board, run = workflow
    board['jobs'] = [1]
    # Produce today's discovery artifact without publishing a digest.
    result, log = run(behavior='missing', deliver=False)
    assert result.returncode != 0, log
    discovery = root / 'scripts/discover_jobs.py'
    original_script = discovery.read_bytes()
    discovery.write_text('raise SystemExit(1)\n')

    result, log = run(behavior=behavior, deliver=False)
    assert result.returncode != 0, log
    assert 'will fall back to live discovery as needed' in log
    digest_path = root / 'artifacts/digests/demo/2030-01-15.json'
    assert digest_path.is_file()
    history = root / 'tracks/demo/candidate_review_history.json'
    assert not history.exists()

    discovery.write_bytes(original_script)
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    [initial] = json.loads(digest_path.read_bytes())['runs']
    assert initial['kind'] == 'initial'
    assert [role['title'] for role in initial['top_matches']] == ['Cryptography Engineer 1']
    [reviewed] = json.loads(history.read_bytes())['candidates'].values()
    assert reviewed['status'] == 'reviewed'


def test_standalone_workflow_smoke_uses_same_agent_boundary(repo_root, tmp_path, run_cmd):
    result = run_cmd('bash', str(repo_root / 'scripts/test_track_workflow.sh'), cwd=repo_root,
        env=os.environ | {'TEST_WORKFLOW_DIR': str(tmp_path / 'smoke'), 'JOB_AGENT_TODAY': '2030-01-15',
                          'JOB_AGENT_JOURNAL_DATE': '2030_01_15', 'JOB_AGENT_CAFFEINATED': '1'})
    assert result.returncode == 0, result.stdout + result.stderr
    root = tmp_path / 'smoke/root'
    assert read(root, 'tracks/test_workflow/seen_jobs.json')['jobs'][0]['title'] == 'Cryptography Advisor'
