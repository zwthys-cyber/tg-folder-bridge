"""GitHub Actions health check and on-demand wake-up for the source Codespace."""
import argparse
import json
import math
import os
import subprocess
import time
import urllib.request
from pathlib import Path


def heartbeat_age():
    account = os.environ['CLOUDFLARE_ACCOUNT_ID']
    database = os.environ['EDGE_DATABASE_ID']
    request = urllib.request.Request(
        f'https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{database}/query',
        data=json.dumps({'sql': "SELECT value FROM config WHERE key='importer_heartbeat'"}).encode(),
        headers={'Authorization': 'Bearer ' + os.environ['CLOUDFLARE_API_TOKEN'],
                 'Content-Type': 'application/json', 'User-Agent': 'tg-folder-bridge-source-wake/1.0'},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not payload.get('success') or not payload['result'][0].get('success'):
        raise RuntimeError('Could not read the edge importer heartbeat')
    rows = payload['result'][0]['results']
    if not rows:
        return math.inf
    heartbeat = float(rows[0]['value'])
    if not math.isfinite(heartbeat) or heartbeat > time.time() + 60:
        raise RuntimeError('Invalid edge importer heartbeat')
    return max(0, time.time() - heartbeat)


def ensure_services(runtime):
    if not os.environ.get('GH_TOKEN'):
        raise RuntimeError('Configure the existing CODESPACES_TOKEN secret for source recovery')
    state = subprocess.check_output(['gh', 'api', 'user/codespaces/' + runtime, '--jq', '.state'],
                                    text=True, timeout=30).strip()
    print('Codespace state before connecting:', state, flush=True)
    # GitHub CLI starts the existing Codespace if necessary. Use the tested
    # copy from this workflow without pulling changes under live transfers.
    command = ('cd /workspaces/tg-folder-bridge && '
               '.venv/bin/python - --ensure-running --repo /workspaces/tg-folder-bridge')
    with Path(__file__).with_name('recover_collector.py').open('rb') as helper:
        subprocess.run(['gh', 'codespace', 'ssh', '-c', runtime, '--', command],
                       stdin=helper, check=True, timeout=420)


def wake(runtime, *, ensure=False):
    age = heartbeat_age()
    print(f'Importer heartbeat age before check: {age:.0f} seconds', flush=True)
    if not ensure and age <= 180:
        print('Importer is active. Codespace connection skipped.', flush=True)
        return
    ensure_services(runtime)
    for _ in range(12):
        age = heartbeat_age()
        if age <= 90:
            print(f'Importer heartbeat confirmed: {age:.0f} seconds old', flush=True)
            return
        time.sleep(5)
    raise RuntimeError('Supervisor started but the importer did not report a recent heartbeat')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ensure', action='store_true', help='Check both services even if the heartbeat is recent')
    wake(os.environ['RUNTIME_NAME'], ensure=parser.parse_args().ensure)
