"""Preserve a verified serving archive when source-side metadata is unavailable."""
import hashlib
import json
import os
from pathlib import Path


def source_policy():
    """Known historic shares remain on hold until their source index is rebuilt."""
    path = os.getenv('RECOVERY_SOURCES')
    if not path:
        return dict(links={}, titles=[])
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != os.getenv('RECOVERY_SOURCES_SHA256'):
        raise ValueError('Recovery source policy integrity check failed')
    value = json.loads(raw)
    if value.get('format') != 1 or not isinstance(value.get('links'), dict) or not isinstance(value.get('titles'), list):
        raise ValueError('Invalid recovery source policy')
    return value


def preserve_archive(data):
    path = os.getenv('SERVING_ARCHIVE')
    if not path:
        return data
    expected = os.getenv('SERVING_ARCHIVE_SHA256', '')
    raw = Path(path).read_bytes()
    if len(expected) != 64 or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('Serving archive integrity check failed')
    archive = json.loads(raw)
    folders = archive.get('folders', [])
    generation = archive.get('generation', {})
    if (archive.get('format') != 1 or not isinstance(folders, list)
            or len(folders) != generation.get('expected')
            or not isinstance(generation.get('bot_id'), int)):
        raise ValueError('Invalid serving archive manifest')
    archived = {folder['id']: folder for folder in folders}
    if len(archived) != len(folders):
        raise ValueError('Duplicate folder IDs in serving archive')
    titles = {folder['title'] for folder in folders}
    merged = dict(archived)
    for folder in data['folders']:
        old = archived.get(folder['id'])
        if old:
            # An explicitly reconstructed job may extend its original folder,
            # but cannot silently remove or change an archived media entry.
            saved = {(item['kind'], item['file_id']) for item in old['items']}
            current = {(item['kind'], item['file_id']) for item in folder['items']}
            if not saved.issubset(current):
                raise ValueError('Local folder is missing archived media')
        elif folder['title'] in titles:
            # A title is insufficient evidence to merge unrelated source links.
            raise ValueError('New job conflicts with an archived folder title; reconcile its source link')
        merged[folder['id']] = folder
    return dict(data, folders=list(merged.values()), archive_bot_id=generation['bot_id'])
