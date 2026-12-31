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
track = os.environ['JOB_AGENT_TRACK']
today = os.environ['JOB_AGENT_TODAY']
prompt = sys.stdin.read()
behavior = os.environ.get('TEST_AGENT_BEHAVIOR', 'success')
(root / 'agent-prompt.txt').write_text(prompt)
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
if review_path:
    artifact = root / review_path[1]
    decision_path = re.search(r'^Write only one JSON object to \./(\S+\.decisions\.json)', prompt, re.M)
    assert decision_path, 'Runner must supply the decisions path'
    (root / 'agent-review-input.txt').write_text(review_path[1])
else:
    discovery_path = re.search(r'^Check \./(\S+\.json) first and \./(\S+\.json) second', prompt, re.M)
    digest_path = re.search(r'write only the structured digest at \./(\S+\.json)\.', prompt)
    assert discovery_path and digest_path, 'Runner must supply fallback paths'
    # This double reuses a same-day fixture snapshot. It never makes live requests.
    artifact = next((root / path for path in discovery_path.groups() if (root / path).is_file()))
    daily_digest = root / digest_path[1]
discovery = json.loads(artifact.read_text())
seen_path = root / 'tracks' / track / 'seen_jobs.json'
seen = {(job['company'], job['title']) for job in json.loads(seen_path.read_text())['jobs']} if seen_path.exists() else set()
roles = []
notes = []
batches = []
summary_note = ''
if behavior == 'ordered_prefix':
    candidates_by_id = {candidate['candidate_id']: candidate
                        for source in discovery['sources'] for candidate in source['candidates']}
    order = discovery['review_order']
    prefix_ids = set(order[:2])
    remaining = dict.fromkeys(candidates_by_id[cid]['review_reason'] for cid in order[2:])
    summary_note = f" Unfinished groups: {', '.join(remaining)}." if remaining else ''
partial = behavior in {'partial', 'ordered_prefix'}
for source in discovery['sources']:
    batch = {'source_id': source['source_id'], 'complete': not partial}
    candidates = source['candidates']
    if behavior == 'partial':
        candidates = candidates[:1]
    elif behavior == 'ordered_prefix':
        candidates = [candidate for candidate in candidates if candidate['candidate_id'] in prefix_ids]
        if not candidates:
            continue
    # The standalone smoke uses a file board and only tests plumbing.
    usable = [candidate for candidate in candidates if candidate['description'] or candidate['url'].startswith('file:')]
    if review_path:
        if candidates and not usable and not partial:
            batch.update(complete=False, defer_all=True)
        else:
            if partial:
                batch['reviewed'] = [candidate['candidate_id'] for candidate in usable]
            deferred = [candidate['candidate_id'] for candidate in candidates if candidate not in usable]
            if deferred:
                batch['deferred'] = deferred
        batches.append(batch)
    for candidate in usable:
        if behavior == 'no_reports' or (candidate['employer'], candidate['title']) in seen:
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
                 'executive_summary': f'{len(roles)} synthetic matches.{summary_note}',
                 'top_matches': roles, 'other_new_roles': []}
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
    output = root / decision_path[1]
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
if previous and not roles and behavior == 'success':
    assert 'touch the file' in prompt
    daily_digest.touch()
    raise SystemExit(0)
if previous:
    payload['runs'][0]['kind'] = 'update'
    payload['runs'] = previous['runs'] + payload['runs']
if behavior == 'invalid_schema':
    payload['schema_version'] = 999
daily_digest.write_text('{not JSON' if behavior == 'malformed' else json.dumps(payload, indent=2) + '\n')
