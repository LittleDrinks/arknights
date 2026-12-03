"""Evaluate trusted play(game) scripts in isolated, bounded subprocesses.

Every attempt is retained in a fresh run directory; runs do not resume.
Training remains separate. Protected seeds 100001..100064 cannot be evaluated.
Team and learner victories are independently validated against saved terminals.
"""
from .runner import Run, _resolve_version, evaluate, sha_file, verify_run

def submit(script, *, root=None, port=38181, **config):
    """Enqueue trusted local policy code; return the persistent job and dashboard URL."""
    import json
    from pathlib import Path
    from urllib.error import URLError
    import urllib.request
    from arknights.adapter import RULES
    root = Path(root or Path(__file__).resolve().parents[2]).resolve()
    config['version'] = _resolve_version(root, config.get('version'))
    address = f'http://127.0.0.1:{port}'
    unavailable = 'Start the project viewer with --evaluations on port ' + str(port)
    try:
        with urllib.request.urlopen(address + '/healthz', timeout=2) as response:
            health = json.load(response)
    except (URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(unavailable) from exc
    if (not isinstance(health, dict) or health.get('arknightsPreview') != 1
            or health.get('rules') != RULES or health.get('root') != str(root)
            or health.get('replayDir') is not None or health.get('evaluations') is not True):
        raise RuntimeError(unavailable)
    script = Path(script)
    script = script if script.is_absolute() else root / script
    request = urllib.request.Request(address + '/api/evaluations',
        data=json.dumps({'script': str(script), **config}, allow_nan=False).encode(),
        headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(request, timeout=10) as response:
        job = json.load(response)
    return {**job, 'url': address + '/evaluations?job=' + job['id']}


__all__ = ['Run', 'evaluate', 'submit', 'sha_file', 'verify_run']
