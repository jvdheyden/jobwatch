#!/usr/bin/env python3
"""Synthetic agent: writes decisions for a prepared review or a digest for discovery fallback.

Never render, update state, or deliver here: those are runner responsibilities.
"""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys

root = Path(os.environ['JOB_AGENT_ROOT'])
gemini_sessions = root / 'gemini-sessions'
if '--delete-session' in sys.argv:
    session_id = sys.argv[sys.argv.index('--delete-session') + 1]
    assert re.fullmatch(r'a[0-9a-f]{7}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', session_id)
    session = gemini_sessions / session_id
    contents = session.read_text()
    session.unlink()
    print(f'Deleted session 1: {contents}')
    raise SystemExit(0)

track = os.environ['JOB_AGENT_TRACK']
today = os.environ['JOB_AGENT_TODAY']
prompt = sys.stdin.read()
behavior = os.environ.get('TEST_AGENT_BEHAVIOR', 'success')
if os.environ.get('TEST_CAPTURE_AGENT_PROMPT') == '1':
    (root / 'agent-prompt.txt').write_text(prompt)
    (root / 'agent-stdin-mode.txt').write_text(oct(os.fstat(sys.stdin.fileno()).st_mode & 0o777))
    if os.environ['JOB_AGENT_PROVIDER'] == 'gemini':
        if '--session-id' in sys.argv:
            session_id = sys.argv[sys.argv.index('--session-id') + 1]
            gemini_sessions.mkdir(exist_ok=True)
            (gemini_sessions / session_id).write_text(prompt)
            (Path(os.environ['TMPDIR']) / 'gemini-error-report.json').write_text(prompt)
        print(json.dumps({'type': 'message', 'role': 'user', 'content': prompt}))
        print(json.dumps({'type': 'message', 'role': 'assistant', 'content': 'Fake agent progress'}))
    elif os.environ['JOB_AGENT_PROVIDER'] == 'codex':
        if '--ephemeral' not in sys.argv:
            (root / 'codex-session.txt').write_text(prompt)
        if '--json' not in sys.argv:
            print(prompt, file=sys.stderr)
with (root / 'agent-invocations.txt').open('a') as calls:
    calls.write(f'{today}\n')

if behavior == 'failure':
    raise SystemExit(7)
if behavior == 'timeout':
    # Real agent CLIs launch tools. A child retaining stdout must not keep the
    # runner's reader alive after its parent exits on TERM.
    subprocess.Popen([sys.executable, '-c',
        "import os, signal; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(os.environ['JOB_AGENT_ROOT'], 'agent-child-started').touch(); signal.pause()"])
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.pause()
if behavior == 'missing':
    raise SystemExit(0)
review_path = re.search(r'^Use \./(artifacts/reviews/\S+\.json) as the sole discovery input', prompt, re.M)
artifact = root / review_path[1] if review_path else root / 'artifacts/discovery' / track / f'{today}.json'
if review_path:
    assert f'./{artifact.relative_to(root).with_suffix(".decisions.json")}' in prompt
    (root / 'agent-review-input.txt').write_text(str(artifact.relative_to(root)))
daily_digest = root / 'artifacts/digests' / track / f'{today}.json'
discovery = json.loads(artifact.read_text())
seen_path = root / 'tracks' / track / 'seen_jobs.json'
duplicate_section = re.search(r'^## Prepared duplicate checks\n[^\n]*\n(\{[^\n]*\})$', prompt, re.M)
prepared_matches = json.loads(duplicate_section[1])['prior_matches'] if duplicate_section else {}
seen = set()
if not duplicate_section:
    history_reads = root / 'agent-history-reads.txt'
    if seen_path.exists():
        with history_reads.open('a') as calls:
            calls.write('seen_jobs.json\n')
        seen = {(job['company'], job['title']) for job in json.loads(seen_path.read_text())['jobs']}
    if review_path and daily_digest.exists():
        sys.path.insert(0, str(root / 'scripts'))
        from candidate_reviews import valid_existing_digest

        with history_reads.open('a') as calls:
            calls.write('same-day digest\n')
        prior_digest = valid_existing_digest(daily_digest.read_bytes(), track, today)
        for run in (prior_digest or {}).get('runs', []):
            seen.update((role['company'], role['title'])
                        for role in [*run.get('top_matches', []), *run.get('other_new_roles', [])])
roles = []
notes = []
batches = []
for source in discovery['sources']:
    batch = {'source_id': source['source_id'], 'complete': behavior != 'partial'}
    candidates = source['candidates']
    if behavior == 'partial':
        candidates = candidates[:1]
    # The standalone smoke uses a file board and only tests plumbing.
    usable = [candidate for candidate in candidates if candidate['description'] or candidate['url'].startswith('file:')]
    if review_path:
        if candidates and not usable and behavior != 'partial':
            batch.update(complete=False, defer_all=True)
        else:
            if behavior == 'partial':
                batch['reviewed'] = [candidate['candidate_id'] for candidate in usable]
            deferred = [candidate['candidate_id'] for candidate in candidates if candidate not in usable]
            if deferred:
                batch['deferred'] = deferred
        batches.append(batch)
    for candidate in usable:
        hints = prepared_matches.get(candidate.get('candidate_id'), {}).get('matches', [])
        reported = (
            (candidate['employer'], candidate['title']) in seen
            or any(hint['reason'] == 'posting_url' and hint['company'] == candidate['employer']
                   and hint['title'] == candidate['title'] for hint in hints)
        )
        if behavior == 'no_reports' or reported:
            continue
        metadata = {'candidate_id': candidate['candidate_id']} if review_path else {
            'company': candidate['employer'], 'title': candidate['title'], 'listing_url': candidate['url'],
            'location': candidate.get('location') or 'unknown', 'source': source['source'],
        }
        roles.append({**metadata, 'fit_score': 8.4, 'recommendation': 'watch',
                      'why_match': ['Synthetic reviewed match.'], 'concerns': []})
    if not review_path:
        notes.append({'source': source['source'], 'discovery_mode': source['discovery_mode'], 'status': source['status'],
                      'listing_pages_scanned': source['listing_pages_scanned'], 'search_terms_tried': source['search_terms_tried'],
                      'result_pages_summary': source['result_pages_scanned'], 'direct_job_pages_opened': source['direct_job_pages_opened'],
                      'limitations': source['limitations'], 'note': f"{source['matched_jobs']} original matches"})

if review_path:
    decisions = {'schema_version': 1, 'run_id': discovery['run_id'], 'batches': batches,
                 'executive_summary': f'{len(roles)} synthetic matches.', 'top_matches': roles, 'other_new_roles': []}
    if behavior == 'unknown_id':
        roles[0]['candidate_id'] = 'not-in-artifact'
    elif behavior == 'wrong_run':
        decisions['run_id'] = 'older-run-id'
    elif behavior == 'invalid_schema':
        decisions['schema_version'] = 999
    elif behavior == 'inject_history':
        decisions['runs'] = [{'kind': 'initial', 'top_matches': []}]
    if behavior in {'correct_format', 'bad_format_unchecked', 'bad_format_unresolved'}:
        roles[0].update(remote_override={'value': 'hybrid'}, evidence='Two office days per week.')
    if behavior == 'bad_format_unresolved':
        roles[1]['remote_override'] = 'hybrid'
    output = artifact.with_suffix('.decisions.json')
    raw = json.dumps(decisions, separators=(',', ':'))
    if behavior == 'malformed':
        raw = '{not JSON'
    elif behavior == 'duplicate_top_matches':
        raw = raw[:-1] + ',"top_matches":[]}'
    elif behavior == 'duplicate_batch_key':
        raw = raw.replace('"complete":true', '"complete":false,"complete":true', 1)
    output.write_text(raw + '\n')
    if behavior in {'correct_format', 'bad_format_unresolved'}:
        command = shlex.split(prompt.split('run this check from the repo root:\n', 1)[1].splitlines()[0])
        assert command[0] == str(root / '.venv/bin/python')
        assert command[1:3] == ['-B', './scripts/candidate_reviews.py']
        checked = subprocess.run(command, cwd=root, capture_output=True, text=True)
        assert checked.returncode == 1 and "top_matches[0]: unexpected 'evidence'" in checked.stderr, checked
        assert not artifact.with_suffix('.digest.json').exists()
        assert not artifact.with_suffix('.receipt.json').exists()
        roles[0]['remote_override']['evidence'] = roles[0].pop('evidence')
        output.write_text(json.dumps(decisions) + '\n')
        checked = subprocess.run(command, cwd=root, capture_output=True, text=True)
        if behavior == 'correct_format':
            assert checked.returncode == 0, checked
            print('Synthetic agent corrected decisions and passed the check.')
        else:
            assert checked.returncode == 1 and 'top_matches[1].remote_override: expected an object' in checked.stderr, checked
            print('Synthetic agent checked once more and found an unresolved error.')
        assert not artifact.with_suffix('.digest.json').exists()
        assert not artifact.with_suffix('.receipt.json').exists()
    raise SystemExit(0)

daily_digest.parent.mkdir(parents=True, exist_ok=True)
payload = {'schema_version': 1, 'track': track, 'date': today, 'runs': [{
    'kind': 'initial', 'generated_at': f'{today}T09:00:00+00:00',
    'executive_summary': f'{len(roles)} synthetic matches.', 'recommended_actions': [],
    'top_matches': roles, 'other_new_roles': [], 'filtered_roles': [], 'source_notes': notes,
    'notes_for_next_run': [], 'discovery_artifacts': [str(artifact.relative_to(root))]}]}
previous = None
if daily_digest.is_file():
    try:
        existing = json.loads(daily_digest.read_text())
        if existing.get('schema_version') == 1:
            previous = existing
    except (ValueError, AttributeError):
        pass
if previous:
    payload['runs'][0]['kind'] = 'update'
    payload['runs'] = previous['runs'] + payload['runs']
if behavior == 'invalid_schema':
    payload['schema_version'] = 999
daily_digest.write_text('{not JSON' if behavior == 'malformed' else json.dumps(payload, indent=2) + '\n')
