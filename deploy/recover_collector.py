"""Apply the collector update in the existing Codespace; no build or tests here."""
import argparse
import configparser
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path


def split_runtime_config(runtime):
    config = runtime / 'supervisord.conf'
    settings = configparser.ConfigParser(interpolation=None)
    settings.read(config)
    if 'edge_runtime.py run' not in settings.get('program:souga', 'command', fallback=''):
        raise RuntimeError('Expected the split importer configuration; refusing to start a legacy poller')
    return config


def ensure_running(runtime, repo):
    control = [str(repo / '.venv/bin/supervisorctl'), '-c', str(split_runtime_config(runtime))]
    daemon = subprocess.run(control + ['pid'], capture_output=True, text=True, timeout=10)
    if daemon.returncode:
        subprocess.run([sys.executable, str(runtime / 'start.py')], check=True, timeout=60)

    services = ('souga', 'collector')
    attempted = set()
    states = {}
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        result = subprocess.run(control + ['status', *services], capture_output=True, text=True, timeout=10)
        states = {parts[0]: parts[1] for line in result.stdout.splitlines()
                  if len(parts := line.split()) >= 2 and parts[0] in services}
        if all(states.get(name) == 'RUNNING' for name in services):
            print('Importer and collector are running.', flush=True)
            return
        for name in services:
            if name not in attempted and states.get(name) in {'STOPPED', 'EXITED', 'FATAL'}:
                attempted.add(name)
                subprocess.run(control + ['start', name], capture_output=True, text=True, timeout=45)
        time.sleep(2)
    raise RuntimeError(f'Importer or collector failed to start: {states}')


def recover(runtime, repo):
    config = split_runtime_config(runtime)
    index = runtime / 'bridge/data/index.sqlite3'
    database = sqlite3.connect(index.as_uri()+'?mode=ro', uri=True)
    try:
        active = database.execute("SELECT count(*) FROM jobs WHERE state IN ('running','queued','cooldown')").fetchone()[0]
        states = database.execute('SELECT state,count(*) FROM jobs GROUP BY state').fetchall()
    finally:
        database.close()
    if active:
        raise RuntimeError('Transfers are active; leave them running and apply the update when idle')
    control = [str(repo/'.venv/bin/supervisorctl'), '-c', str(config)]
    daemon = subprocess.run(control+['pid'], capture_output=True, text=True)
    if daemon.returncode == 0:
        subprocess.run(control+['stop','collector','souga'], check=False, capture_output=True)
    subprocess.run([sys.executable, str(runtime/'start.py')], check=True)
    subprocess.run(control+['start','souga','collector'], check=False, capture_output=True)
    result = subprocess.run(control+['status','souga','collector'], capture_output=True, text=True)
    print(result.stdout)
    if result.returncode not in (0, 3) or any(word in result.stdout for word in ('FATAL','BACKOFF','EXITED','STOPPED')):
        raise RuntimeError('Runtime did not start; inspect private Supervisor logs')
    print(json.dumps({'original_task_states':states,'media_preserved':True,'cancelled_tasks_not_resumed':True}))


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime',type=Path,default=Path('/workspaces/.tg-runtime'))
    parser.add_argument('--ensure-running', action='store_true', help='Start missing services without restarting active ones')
    parser.add_argument('--repo', type=Path, default=None, help='Set repo path when executing a copy from standard input')
    args = parser.parse_args()
    action = ensure_running if args.ensure_running else recover
    action(args.runtime.resolve(), (args.repo or Path(__file__).resolve().parents[1]).resolve())
