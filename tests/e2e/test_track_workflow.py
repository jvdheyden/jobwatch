"""Real runner/discovery/rendering/persistence/delivery with local HTTP and agent doubles."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import threading
import time

import pytest

from health.observations import backfill, configured_sources, read_observations


@pytest.fixture
def workflow(tmp_path, repo_root, run_cmd):
    board = {'jobs': [1, 2], 'later_jobs': [], 'status': 200, 'descriptions': {}}
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            board.setdefault("messages", []).append(message["text"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"ok": board["accept"]}).encode())

        def do_GET(self):
            if self.path == '/empty':
                body, status = '<main>No open roles</main>', 200
            elif self.path in {'/careers', '/later'}:
                jobs = board['jobs'] if self.path == '/careers' else board['later_jobs']
                body = ''.join(f'<a href="/jobs/{i}">Cryptography Engineer {i}</a>' for i in jobs)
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
    board["base"] = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = tmp_path / 'repo with spaces'
    shutil.copytree(repo_root / 'scripts', root / 'scripts', ignore=shutil.ignore_patterns('__pycache__', 'local'))
    (root / '.venv').symlink_to(repo_root / '.venv', target_is_directory=True)
    track = root / 'tracks/demo'
    track.mkdir(parents=True)
    (track / 'AGENTS.md').write_text('Review technical roles from the fixture board.\n')
    (track / 'sources.json').write_text(json.dumps({'schema_version': 1, 'track': 'demo', 'track_terms': ['cryptography'],
        'sources': [{'id': 'local', 'name': 'Local Careers', 'url': f'http://127.0.0.1:{server.server_port}/careers',
                     'discovery_mode': 'html', 'cadence_group': 'every_run'}]}))
    def run(stamp='2030-01-15', behavior='success', provider='codex', deliver=True, graph=None):
        env = os.environ | {'JOB_AGENT_ROOT': str(root), 'JOB_AGENT_PROVIDER': provider,
            'JOB_AGENT_BIN': str(repo_root / 'tests/e2e/fake_codex.sh'), 'JOB_AGENT_TODAY': stamp,
            'JOB_AGENT_JOURNAL_DATE': stamp.replace('-', '_'), 'TEST_AGENT_BEHAVIOR': behavior,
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
    prompt = (root / 'agent-prompt.txt').read_text()
    for path in (
        'tracks/demo/AGENTS.md', 'tracks/demo/prefs.md', 'tracks/demo/sources.json',
        'tracks/demo/seen_jobs.json', 'tracks/demo/reference_jobs.json',
        'profile/cv.md', 'profile/prefs_global.md', '.agents/skills/find-jobs/SKILL.md',
        '.agents/skills/rank-jobs/SKILL.md', 'artifacts/digests/demo/2030-01-15.json',
    ):
        assert f'./{path}' in prompt
    assert 'mode: track_run' in prompt
    assert 'Do not invoke ./scripts/run_track.sh' in prompt
    assert 'Do not open the full discovery snapshot or rerun discovery' in prompt
    assert 'artifacts/discovery/' not in prompt
    assert 'shared/digest_schema.md' not in prompt
    assert len(list((root / 'artifacts/reviews/demo').glob('*.decisions.json'))) == 1
    assert len(list((root / 'artifacts/reviews/demo').glob('*.receipt.json'))) == 1
    discovery = read(root, 'artifacts/discovery/demo/2030-01-15.json')
    assert [c['title'] for c in discovery['sources'][0]['candidates']] == ['Cryptography Engineer 1', 'Cryptography Engineer 2']
    assert discovery['sources'][0]['candidates'][0]['description']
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


def test_prepared_review_with_legacy_workflow_and_empty_source(workflow):
    root, _, run = workflow
    track = root / 'tracks/demo'
    (track / 'AGENTS.md').write_text('Write the daily digest, Markdown and a separate review receipt.\n')
    config = read(track, 'sources.json')
    config['sources'].append({
        **config['sources'][0], 'id': 'empty', 'name': 'Empty Careers',
        'url': config['sources'][0]['url'].removesuffix('/careers') + '/empty',
    })
    (track / 'sources.json').write_text(json.dumps(config))

    result, log = run(deliver=False)
    assert result.returncode == 0, log
    prompt = (root / 'agent-prompt.txt').read_text()
    assert 'overrides legacy workflow instructions' in prompt
    assert 'including sources with no queued roles' in prompt
    digest = read(root, 'artifacts/digests/demo/2030-01-15.json')
    sources = {row['source']: row for row in digest['runs'][0]['source_notes']}
    assert sources['Empty Careers']['status'] == 'complete'
    assert sources['Empty Careers']['note'].startswith('0 matches.')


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
    result, log = run(behavior='failure')
    assert result.returncode == 0, log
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
    assert all(not {'description_quality', 'description_source', 'description_failure_reason'} & c.keys()
               for c in first['sources'][0]['candidates'])
    assert read(root, 'tracks/demo/seen_jobs.json')['jobs'] == []

    result, log = run('2030-01-16', behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    second = latest_prepared_review(root)
    assert (root / 'agent-invocations.txt').read_text().splitlines() == ['2030-01-15']
    assert second['run_id'] != first['run_id']
    assert second['review_counts'] == {'queued': 0, 'skipped': 100, 'deferred': 0}
    assert second['review_order'] == []
    assert second['sources'][0]['candidates'] == []
    full = read(root, 'artifacts/discovery/demo/2030-01-16.json')['sources'][0]
    assert len(full['candidates']) == 100
    assert full['description_coverage']['total'] == 100
    assert full['description_coverage']['usable'] == 100
    assert {k: v for k, v in second['sources'][0].items() if k not in {'candidates', 'review_counts'}} == {
        k: v for k, v in full.items() if k not in {'candidates', 'description_coverage'}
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
    initial, failed = read_observations(root, 'demo')
    assert initial['run_id'] != failed['run_id']
    assert initial['sources'][0]['review'] == {
        'queued': 3, 'skipped': 0, 'previously_deferred': 0, 'reviewed': 1, 'deferred': 0, 'untouched': 2,
    }
    assert 'review' not in failed['sources'][0]
    current = read(root, 'artifacts/source-health/current/demo.json')
    assert current['run_id'] == failed['run_id']
    assert current['sources'][0]['checks'] == 1
    assert 'review' not in current['sources'][0]['evidence']
    assert failed['sources'][0]['description_coverage']['missing'] == 1
    assert 'source_health' not in review_input(root)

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
    assert backfill(root, 'demo') == {'imported': 0, 'existing': 1, 'invalid': 0}
    runs = read_observations(root, 'demo')
    assert len(runs) == 4 and runs[:2] == [initial, failed]
    assert runs[-1]['review_run_id'] == latest_prepared_review(root)['run_id']
    assert runs[-1]['sources'][0]['review']['previously_deferred'] == 1
    assert runs[-1]['sources'][0]['config_fingerprint'] == configured_sources(root, 'demo')[0]['config_fingerprint']
    assert runs[-1]['sources'][0]['duration_ms'] >= 0

    board['descriptions'].update({'/jobs/1': 'Now using Go.', '/jobs/2': 'Build cryptography services.'})
    result, log = run('2030-01-16', deliver=False)
    assert result.returncode == 0, log
    assert [c['title'] for c in review_input(root)['sources'][0]['candidates']] == [
        'Cryptography Engineer 1', 'Cryptography Engineer 2',
    ]
    roles = read(root, 'artifacts/digests/demo/2030-01-16.json')['runs'][0]['top_matches']
    assert [role['title'] for role in roles] == ['Cryptography Engineer 2']


def test_partial_review_follows_track_wide_prefix_and_requeues_untouched_candidates(workflow):
    root, board, run = workflow
    track = root / 'tracks/demo'
    config = read(track, 'sources.json')
    config['sources'].append({
        **config['sources'][0], 'id': 'later', 'name': 'Later Careers',
        'url': config['sources'][0]['url'].removesuffix('/careers') + '/later',
    })
    (track / 'sources.json').write_text(json.dumps(config))
    board['later_jobs'] = [3]
    board['descriptions']['/jobs/2'] = ''
    result, log = run(behavior='no_reports', deliver=False)
    assert result.returncode == 0, log

    (track / 'prefs.md').write_text('Prefer infrastructure roles.')
    board['jobs'].append(6)
    board['later_jobs'] += [4, 5]
    board['descriptions']['/jobs/2'] = 'Build cryptography libraries in Go.'
    board['descriptions']['/jobs/4'] = ''
    result, log = run('2030-01-16', behavior='ordered_prefix', deliver=False)
    assert result.returncode == 0, log
    prompt = (root / 'agent-prompt.txt').read_text()
    assert 'traverse review_order across sources' in prompt
    assert 'one batch per attempted source' in prompt
    assert 'Base fit scores, recommendations and rankings on fit.' in prompt
    assert 'identify them in executive_summary or source_observations' in prompt
    review = review_input(root)
    ids_by_job = {int(c['url'].rsplit('/', 1)[1]): c['candidate_id']
                  for source in review['sources'] for c in source['candidates']}
    assert review['review_order'] == [ids_by_job[i] for i in (6, 4, 5, 2, 1, 3)]
    receipt = read(root, f"artifacts/reviews/demo/{review['run_id']}.receipt.json")
    assert receipt['batches'] == [
        {'source_id': 'local', 'complete': False, 'reviewed': [ids_by_job[6]]},
        {'source_id': 'later', 'complete': False, 'reviewed': [], 'deferred': [ids_by_job[4]]},
    ]
    history = read(track, 'candidate_review_history.json')['candidates']
    assert {cid: entry['status'] for cid, entry in history.items()
            if entry['prepared_at_ns'] == review['prepared_at_ns']} == {
        ids_by_job[6]: 'reviewed', ids_by_job[4]: 'deferred',
    }
    [digest_run] = read(root, 'artifacts/digests/demo/2030-01-16.json')['runs']
    assert 'Unfinished groups: new, deferred_evidence_changed, criteria_only.' in digest_run['executive_summary']
    assert [row['note'] for row in digest_run['source_notes']] == [
        '3 matches. 0 previously reviewed. 0 previously deferred. 1 reviewed this run. '
        '0 newly deferred. 2 left untouched.',
        '3 matches. 0 previously reviewed. 0 previously deferred. 0 reviewed this run. '
        '1 newly deferred. 2 left untouched.',
    ]

    board['descriptions']['/jobs/4'] = 'Build cryptography services.'
    result, log = run('2030-01-17', behavior='no_reports', deliver=False)
    assert result.returncode == 0, log
    retry = review_input(root)
    assert retry['review_order'] == [ids_by_job[i] for i in (5, 2, 4, 1, 3)]
    assert retry['review_counts'] == {'queued': 5, 'skipped': 1, 'deferred': 0}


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
    assert len(list((root / 'artifacts/reviews/demo').glob('*.receipt.json'))) == 1
    assert history_path.read_bytes() == previous
    prompt = (root / 'agent-prompt.txt').read_text()
    assert 'Discovery artifact generation failed with status 1.' in prompt
    assert './artifacts/discovery/demo/latest.json' in prompt
    assert './tracks/demo/source_state.json' in prompt
    assert './shared/digest_schema.md' in prompt
    assert 'check-decisions' not in prompt
    assert 'review_order' not in prompt
    digest_path = root / 'artifacts/digests/demo/2030-01-15.json'
    digest = digest_path.read_bytes()
    initial, update = json.loads(digest)['runs']
    assert initial['top_matches'] == []
    assert update['kind'] == 'update'
    assert len(update['top_matches']) == 2

    result, log = run(deliver=False)
    assert result.returncode == 0, log
    assert digest_path.read_bytes() == digest
    assert history_path.read_bytes() == previous
    assert len(list((root / 'artifacts/reviews/demo').glob('*.decisions.json'))) == 1
    assert len(read_observations(root, 'demo')) == 1


def test_source_health_errors_cannot_fail_the_track_or_leak_details(workflow):
    root, _, run = workflow
    (root / 'scripts/source_health.py').write_text('raise RuntimeError("private diagnostic")\n')
    result, log = run(deliver=False)
    assert result.returncode == 0, log
    assert 'private diagnostic' not in log
    assert read_observations(root, 'demo') == []
    assert len(read(root, 'tracks/demo/seen_jobs.json')['jobs']) == 2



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


def test_persistent_source_failure_is_visible_even_without_a_review_queue(workflow, run_cmd):
    root, board, run = workflow
    board["status"] = 503
    store = "artifacts/source-health"
    for day, expected in (("2030-01-15", "degraded"), ("2030-01-16", "failing")):
        result, log = run(day)
        assert result.returncode == 0, log
        current = read(root, f"{store}/current/demo.json")
        assert current["sources"][0]["overall"] == expected
        assert current["sources"][0]["evidence"]["review"]["queued"] == 0
        assert current["run_id"] == read(root, f"artifacts/discovery/demo/{day}.json")["source_health"]["run_id"]
        assert bool(current["changes"]) == (expected == "failing")
        assert "Local Careers" in (root / "tracks/demo/source_health.md").read_text()
        page = root / "graph/pages/Demo Source Health.md"
        assert page.read_bytes().startswith((root / "tracks/demo/source_health.md").read_bytes())
        digest = (root / f"tracks/demo/digests/{day}.md").read_text()
        assert ("Job site updates" in digest) == (expected == "failing")
        assert (root / f"graph/pages/Demo Job Digest {day}.md").read_text() == digest
    assert not (root / "agent-invocations.txt").exists()
    assert "Local Careers" in (root / store / "overview.md").read_text()
    assert "source_health" not in read(root, "artifacts/digests/demo/2030-01-16.json")
    assert "⚠️ Local Careers" in digest and "snooze reminders" in digest
    incident_id = current["sources"][0]["incident"]["id"]
    result = run_cmd(
        str(root / ".venv/bin/python"), str(root / "scripts/source_health.py"), "snooze",
        "--track", "demo", "--incident", incident_id, "--until", "2030-01-18",
        env=os.environ | {"JOB_AGENT_ROOT": str(root), "JOB_AGENT_TODAY": "2030-01-16"},
    )
    assert result.returncode == 0, result.stderr
    assert (root / "tracks/demo/digests/2030-01-16.md").read_text() == digest

    # A new attempt can reuse the structured digest. It must not repeat the warning.
    structured = root / "artifacts/digests/demo/2030-01-16.json"
    previous = structured.read_bytes()
    result, log = run("2030-01-16")
    assert result.returncode == 0, log
    assert structured.read_bytes() == previous
    assert "Job site updates" not in (root / "tracks/demo/digests/2030-01-16.md").read_text()
    assert read(root, f"{store}/current/demo.json")["sources"][0]["persistent"]

    # A muted incident still gets fresh checks. Its reminder survives review finalization.
    for day, expected in (("2030-01-17", []), ("2030-01-18", ["reminder"])):
        result, log = run(day)
        assert result.returncode == 0, log
        current = read(root, f"{store}/current/demo.json")
        source, = current["sources"]
        assert source["last_checked"] == day and source["incident"]["id"] == incident_id
        assert [change["kind"] for change in current["changes"]] == expected
        digest = (root / f"tracks/demo/digests/{day}.md").read_text()
        assert ("⚠️ Local Careers" in digest and "Reminder" in digest) == bool(expected)
        assert (root / f"graph/pages/Demo Job Digest {day}.md").read_text() == digest


def test_scheduled_results_survive_closed_chat_and_partial_delivery(workflow, repo_root, run_cmd):
    root, board, manual = workflow
    env = os.environ | dict(
        JOB_AGENT_ROOT=str(root), JOB_AGENT_PROVIDER="codex", JOB_AGENT_BIN=str(repo_root / "tests/e2e/fake_codex.sh"),
        JOB_AGENT_TODAY="2030-01-15", JOB_AGENT_SCHEDULE_TIME="09:00", JOB_AGENT_CAFFEINATED="1",
        LOGSEQ_GRAPH_DIR=str(root / "graph"), JOB_AGENT_SMTP_TLS="none", JOB_AGENT_SMTP_HOST="fake",
        JOB_AGENT_SMTP_FROM="from@example.org", JOB_AGENT_SMTP_TO="to@example.org",
        JOB_AGENT_TELEGRAM_BOT_TOKEN_CMD="printf fixture", JOB_AGENT_TELEGRAM_CHAT_ID="demo",
        JOB_AGENT_TELEGRAM_API_BASE=board["base"],
    )
    launcher = [str(root / ".venv/bin/python"), str(root / "scripts/start_source_integration.py"), "--track", "demo"]
    launched = run_cmd(*launcher, "--source", "local", env=env, cwd=root)
    assert launched.returncode == 0, launched.stderr
    batch = json.loads(launched.stdout)["batch_id"]
    store = root / "artifacts/maintenance/demo"
    progress = store / "batches" / batch / "progress.json"
    for _ in range(200):
        if json.loads(progress.read_text())["status"] == "completed":
            break
        time.sleep(.05)
    original = progress.read_bytes()
    board["jobs"] = []
    day = "2030-01-16"
    title = "Job site integration results"
    local = root / f"tracks/demo/digests/{day}.md"
    result, log = manual(day)
    assert result.returncode == 0, log
    assert title not in local.read_text() and not (store / "reporting.json").exists()
    structured = root / f"artifacts/digests/demo/{day}.json"
    saved = structured.read_bytes()
    (root / "scripts/smtplib.py").write_text("""
import json
class SMTP:
    def __init__(self, host, port):
        assert host == "fake"
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def send_message(self, message, **kwargs):
        with open("emails", "a") as out:
            print(json.dumps([p.get_content() for p in message.walk() if not p.is_multipart()]), file=out)
        return {}
""")
    (root / ".schedule.local").write_text("daily 08:00 track demo --delivery logseq --delivery email --delivery telegram\n")

    def scheduled(stamp):
        env.update(JOB_AGENT_TODAY=stamp, JOB_AGENT_SCHEDULE_DATE=stamp, JOB_AGENT_JOURNAL_DATE=stamp.replace("-", "_"))
        return run_cmd("bash", str(root / "scripts/run_scheduled_jobs.sh"), env=env, cwd=root)

    board["accept"] = False
    assert scheduled(day).returncode != 0
    assert structured.read_bytes() == saved and title.encode() not in saved
    assert local.read_text().count(title) == 1 and "2030-01-15" in local.read_text()
    assert (root / f"graph/pages/Demo Job Digest {day}.md").read_bytes() == local.read_bytes()
    text, html = json.loads((root / "emails").read_text().splitlines()[0])
    for body in (text, html, board["messages"][0]):
        assert body.count(title) == 1 and "1 passed basic checks only" in body
    result, log = manual(day)
    assert result.returncode == 0, log
    assert local.read_text().count(title) == 1
    assert (root / "graph/journals/2030_01_16.md").read_text().count("Demo Job Digest") == 1
    board["accept"] = True
    assert scheduled("2030-01-17").returncode == 0
    assert title not in (root / "tracks/demo/digests/2030-01-17.md").read_text()
    assert board["messages"][-1].count(title) == 1
    assert title not in (root / "emails").read_text().splitlines()[-1]
    assert scheduled("2030-01-18").returncode == 0
    assert title not in board["messages"][-1]
    assert title not in (root / "emails").read_text().splitlines()[-1]
    report = run_cmd(*launcher, "--results", env=env, cwd=root)
    assert json.loads(report.stdout)["counts"] == {"basic": 1}
    assert progress.read_bytes() == original and not (root / "agent-invocations.txt").exists()
