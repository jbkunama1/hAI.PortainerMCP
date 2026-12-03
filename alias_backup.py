'''alias_backup.py - export/import of the alias file as MCP tools.

Keys stay on the server by default: export writes a backup file into the data volume,
import reads such a file (or an optional one-time import directory).
'''
import json
import logging
import os
import re
import threading
import time

log = logging.getLogger('portainer-mcp.backup')

ALIASES_FILE = os.getenv('PORTAINER_ALIASES_FILE', 'data/portainer_aliases.json')
BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(ALIASES_FILE)), 'backups')
IMPORT_DIR = os.getenv('PORTAINER_IMPORT_DIR', '/usr/src/app/import')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$')
FILE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,100}\.json$')
MAX_ALIASES = 20
KEEP_BACKUPS = 20
_lock = threading.RLock()


def _read_current():
    try:
        with open(ALIASES_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write(chr(10))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _backup(prefix, aliases):
    name = f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.json"
    payload = {'version': 1, 'exported_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'aliases': aliases}
    _write_atomic(os.path.join(BACKUP_DIR, name), payload)
    files = sorted(f for f in os.listdir(BACKUP_DIR) if FILE_RE.match(f))
    for old in files[:-KEEP_BACKUPS]:
        try:
            os.remove(os.path.join(BACKUP_DIR, old))
        except OSError:
            pass
    return name, payload


def _validate(entries):
    clean, invalid = {}, {}
    for name, v in entries.items():
        if not isinstance(name, str) or not NAME_RE.match(name):
            invalid[str(name)] = 'invalid alias name'
        elif not isinstance(v, dict):
            invalid[name] = 'entry must be an object with url and api_key'
        elif not isinstance(v.get('url'), str) or not v['url'].startswith(('http://', 'https://')):
            invalid[name] = 'url must start with http:// or https://'
        elif not isinstance(v.get('api_key'), str) or not v['api_key'].strip():
            invalid[name] = 'api_key missing'
        else:
            clean[name] = {'url': v['url'].rstrip('/'), 'api_key': v['api_key'].strip()}
    return clean, invalid


def register(mcp):
    @mcp.tool()
    def portainer_alias_export(inline: bool = False) -> dict:
        '''Export all aliases. Default: writes a backup file (including API keys, chmod 600) to backups/ in the data volume and returns only its name and the alias names. inline=true additionally returns the full JSON with API keys in this response (sensitive!).'''
        with _lock:
            cur = _read_current()
            if not cur:
                return {'error': 'no aliases to export'}
            name, payload = _backup('export', cur)
        log.info('aliases exported to backups/%s (inline=%s)', name, inline)
        out = {'ok': True, 'file': f'backups/{name}', 'count': len(cur), 'aliases': sorted(cur)}
        if inline:
            out['data'] = payload
        return out

    @mcp.tool()
    def portainer_alias_import(file: str | None = None, data: str | None = None, mode: str = 'merge',
                               dry_run: bool = False) -> dict:
        '''Import aliases from a JSON file name (looked up in the data volume backups/ and in the optional import directory) or from inline JSON text (data). mode: merge = only add new aliases (default), overwrite = add and replace existing ones, replace = replace ALL aliases. dry_run=true only reports what would change. A backup of the current aliases is written before any change. API keys are never returned.'''
        if mode not in ('merge', 'overwrite', 'replace'):
            return {'error': 'mode must be merge, overwrite or replace'}
        if bool(file) == bool(data):
            return {'error': 'give exactly one of file or data'}
        if file:
            if not FILE_RE.match(file):
                return {'error': 'invalid file name (plain *.json name, no path)'}
            path = next((p for p in (os.path.join(BACKUP_DIR, file), os.path.join(IMPORT_DIR, file))
                         if os.path.isfile(p)), None)
            if not path:
                return {'error': f'file {file!r} not found in backups/ or in the import directory'}
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    raw = f.read()
            except OSError as e:
                return {'error': f'cannot read file: {e}'}
        else:
            raw = data
        try:
            obj = json.loads(raw)
        except ValueError:
            return {'error': 'invalid JSON'}
        wrapped = isinstance(obj, dict) and isinstance(obj.get('aliases'), dict) and 'url' not in obj['aliases']
        entries = obj['aliases'] if wrapped else obj
        if not isinstance(entries, dict):
            return {'error': 'expected an object of aliases'}
        clean, invalid = _validate(entries)
        with _lock:
            cur = _read_current()
            new = {} if mode == 'replace' else dict(cur)
            added, updated, skipped = [], [], []
            for n, v in clean.items():
                if n in new and mode == 'merge':
                    skipped.append(n)
                    continue
                (updated if n in new else added).append(n)
                new[n] = v
            removed = sorted(set(cur) - set(new))
            if len(new) > MAX_ALIASES:
                return {'error': f'result would exceed {MAX_ALIASES} aliases', 'would_have': len(new)}
            report = {'dry_run': dry_run, 'mode': mode, 'added': sorted(added), 'updated': sorted(updated),
                      'skipped_existing': sorted(skipped), 'removed': removed, 'invalid': invalid,
                      'total_after': len(new)}
            if dry_run:
                return report
            if not (added or updated or removed):
                return {**report, 'ok': True, 'note': 'nothing to change'}
            if cur:
                report['backup'] = 'backups/' + _backup('pre-import', cur)[0]
            _write_atomic(ALIASES_FILE, new)
        log.info('aliases imported: +%d ~%d -%d (mode=%s)', len(added), len(updated), len(removed), mode)
        return {**report, 'ok': True}


def install() -> None:
    '''Patch FastMCP so every instance created afterwards also gets the export/import tools.'''
    from mcp.server.fastmcp import FastMCP
    orig = FastMCP.__init__

    def patched(self, *args, **kwargs):
        orig(self, *args, **kwargs)
        if not getattr(self, '_backup_tools', False):
            self._backup_tools = True
            try:
                register(self)
                log.info('alias export/import tools registered')
            except Exception:  # noqa: BLE001 - never break the base server
                log.exception('could not register alias export/import tools')

    FastMCP.__init__ = patched
