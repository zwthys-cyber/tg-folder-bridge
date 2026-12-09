"""Import a quiescent D1 snapshot for standalone polling; never replay sends."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Store


def restore(edge_database, index, bot_id):
    with sqlite3.connect(Path(edge_database).resolve().as_uri() + '?mode=ro', uri=True) as edge:
        edge.row_factory = sqlite3.Row
        active = edge.execute("SELECT value FROM config WHERE key='active'").fetchone()
        generation = edge.execute('SELECT * FROM generations WHERE id=?', (active['value'],)).fetchone() if active else None
        if not generation or generation['bot_id'] != bot_id:
            raise ValueError('Serving database bot identity mismatch')
        folders = [json.loads(row['payload']) for row in edge.execute(
            'SELECT payload FROM folders WHERE generation=? ORDER BY ordinal', (generation['id'],))]
        if len(folders) != generation['expected'] or len({f['id'] for f in folders}) != len(folders):
            raise ValueError('Incomplete serving database generation')
        favorites = [tuple(r) for r in edge.execute('SELECT owner,job FROM favorites')]
        subscribers = [tuple(r) for r in edge.execute('SELECT owner,enabled FROM subscribers')]
        seen = [row[0] for row in edge.execute('SELECT job FROM notice_seen')]
        events = [dict(row) for row in edge.execute('SELECT * FROM events')]
        tables = {r[0] for r in edge.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        panels = [tuple(r) for r in edge.execute('SELECT chat,message,stats FROM panels')] if 'panels' in tables else []
        used_cards = [tuple(r) for r in edge.execute('SELECT chat,origin FROM views')] if 'views' in tables else []
    index = Path(index)
    if index.exists():
        with sqlite3.connect(index.resolve().as_uri() + '?mode=ro', uri=True) as check:
            if check.execute("SELECT 1 FROM jobs WHERE state IN ('running','queued','cooldown') LIMIT 1").fetchone():
                raise RuntimeError('Stop writers and let active transfers settle before serving migration')
    store = Store(index)
    db = store.db
    hidden = []
    try:
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS serving_migrations(generation TEXT PRIMARY KEY,at REAL,payload TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS edge_legacy_events(id TEXT PRIMARY KEY,payload TEXT NOT NULL)')
            published = {f['id'] for f in folders}
            titles = {f['title'] for f in folders}
            for folder in folders:
                job = folder['id']
                if store.get(job):
                    saved = {(x['kind'], x['file_id']) for x in store.files(job)}
                    if not {(x['kind'], x['file_id']) for x in folder['items']}.issubset(saved):
                        raise ValueError('Local job is missing published media')
                    continue
                # Archive namespaced keys identify delivery receipts only. They
                # are deliberately not plausible Telegram source message IDs.
                db.execute('''INSERT INTO jobs(id,owner,link,state,expected,title,detail,
                    source_created_at,source_updated_at,cover_file_id,partial_notice,audit_public)
                    VALUES(?,NULL,NULL,?,NULL,?,?,?,?,?,?,?)''',
                    (job, folder.get('state') or 'complete', folder['title'],
                     '从公开目录恢复；原始来源记录不可用，保留浏览和取回。',
                     folder.get('source_created_at', ''), folder.get('source_updated_at', ''),
                     folder.get('cover') or '', folder.get('partial_notice') or '',
                     int(folder.get('state') != 'complete')))
                db.execute('INSERT INTO archived_jobs VALUES(?,?)', (job, generation['id']))
                for position, item in enumerate(folder['items'], 1):
                    db.execute('''INSERT INTO files(job,source_chat,source_message,file_id,kind,caption)
                                  VALUES(?,?,?,?,?,?)''',
                               (job, 'archive:' + job, position, item['file_id'], item['kind'], item.get('caption') or ''))
                    db.execute('INSERT INTO archive_entries VALUES(?,?,?,?,?)',
                               (job, position, item.get('name') or '', item.get('file_size'),
                                item.get('source_kind') or item['kind']))
            # Same titles do not prove equivalence. Keep extra recovered jobs
            # intact for administrator review instead of replacing public IDs.
            for row in db.execute('SELECT id,title FROM jobs').fetchall():
                if row['id'] not in published and row['title'] in titles:
                    db.execute('UPDATE jobs SET catalog_hidden=1 WHERE id=?', (row['id'],))
                    hidden.append(row['id'])
            db.execute('DELETE FROM favorites')
            db.executemany('INSERT INTO favorites VALUES(?,?)', favorites)
            db.execute('DELETE FROM subscribers')
            db.executemany('INSERT INTO subscribers VALUES(?,?)', subscribers)
            db.executemany('INSERT OR IGNORE INTO notice_events VALUES(?,?)', [(job, 0) for job in set(seen) | published])
            db.executemany('INSERT OR REPLACE INTO edge_legacy_events VALUES(?,?)',
                           [(event['id'], json.dumps(event, ensure_ascii=False)) for event in events])
            db.executemany('INSERT OR IGNORE INTO catalog_panels VALUES(?,?,?)', panels)
            db.executemany('INSERT OR IGNORE INTO retired_menus VALUES(?,?)', used_cards)
            report = dict(published_folders=len(folders), published_media=sum(len(f['items']) for f in folders),
                          favorites=len(favorites), subscribers=len(subscribers),
                          held_same_title_jobs=len(hidden), legacy_events=len(events),
                          unresolved_legacy_events=sum(e['state'] != 'complete' for e in events))
            db.execute('INSERT OR REPLACE INTO serving_migrations VALUES(?,?,?)',
                       (generation['id'], time.time(), json.dumps(report)))
        return report
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--edge-database', type=Path, required=True)
    parser.add_argument('--index', type=Path, required=True)
    parser.add_argument('--bot-id', type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(restore(args.edge_database, args.index, args.bot_id)))


if __name__ == '__main__':
    main()
