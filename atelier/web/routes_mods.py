"""Installed mods drawer and Clean-Test sandbox routes."""
import json
import os
from bottle import request, response

from atelier import config, mod_sandbox, mod_sources


def register(app, get_mods_folder, *, game_running_fn=None, state_path=None, open_folder_fn=None, push_sse=None):
    def _is_game_running():
        if not callable(game_running_fn):
            return False
        try:
            return bool(game_running_fn())
        except Exception:
            return False

    @app.get('/api/mods/installed', skip=['project_scope'])
    def api_mods_installed():
        response.content_type = 'application/json'
        mods_dir = get_mods_folder() or ''
        current_mod = request.query.get('current_mod', '')
        data = mod_sandbox.scan_installed_mods(mods_dir, current_mod_name=current_mod, state_path=state_path)
        data['game_running'] = _is_game_running()
        data['configured'] = bool(mods_dir)
        data['reading'] = mod_sources.describe(config.get_read_mods(), mods_dir)
        return json.dumps(data)

    @app.post('/api/mods/read', skip=['project_scope'])
    def api_mods_read():
        """Choose whether Atelier reads an installed mod's assets. Applies at the next start."""
        response.content_type = 'application/json'
        body = request.json or {}
        mods_dir, mod_id = get_mods_folder() or '', body.get('id')
        try:
            clear = body.get('all') is True and body.get('read') is False
            if not clear and (type(body.get('read')) is not bool or not isinstance(mod_id, str) or not mod_id):
                raise ValueError('Choose an installed mod from the list.')
            ids = [i for i in mod_sources.saved_ids(config.get_read_mods(), mods_dir)
                   if not clear and i != mod_id]
            if body['read']:
                if not mods_dir or not os.path.isdir(mods_dir):
                    raise ValueError('No mods folder is configured in Settings.')
                current = mod_sandbox.scan_installed_mods(
                    mods_dir, current_mod_name=str(body.get('current_mod') or ''), state_path=state_path)['mods']
                if any(mod['id'] == mod_id and mod['is_current'] for mod in current):
                    raise ValueError("This is the open project's own mod. Reading it would apply your saved edits twice.")
                mod_sources.check(mod_sources.locate(mods_dir, mod_id))
                ids.append(mod_id)
            config.save_read_mods(mods_dir, ids)
            return json.dumps({'ok': True, **mod_sources.describe(config.get_read_mods(), mods_dir)})
        except (ValueError, RuntimeError, OSError) as exc:
            response.status = 400
            return json.dumps({'ok': False, 'error': str(exc)})

    @app.post('/api/mods/toggle', skip=['project_scope'])
    def api_mods_toggle():
        response.content_type = 'application/json'
        body = request.json or {}
        mods_dir = get_mods_folder() or ''
        try:
            res = mod_sandbox.toggle_mod(
                mods_dir,
                body.get('id', ''),
                bool(body.get('enabled')),
                game_running_check=_is_game_running,
            )
            if callable(push_sse):
                push_sse({'mods_changed': True})
            return json.dumps(res)
        except (ValueError, FileNotFoundError, FileExistsError, RuntimeError, OSError) as exc:
            response.status = 409 if isinstance(exc, (RuntimeError, FileExistsError)) else 400
            return json.dumps({'ok': False, 'error': str(exc)})

    @app.post('/api/mods/clean_test', skip=['project_scope'])
    def api_mods_clean_test():
        response.content_type = 'application/json'
        body = request.json or {}
        mods_dir = get_mods_folder() or ''
        try:
            res = mod_sandbox.set_clean_test(
                mods_dir,
                enable=bool(body.get('enable')),
                keep_mod=body.get('keep_mod', ''),
                state_path=state_path,
                game_running_check=_is_game_running,
            )
            if callable(push_sse):
                push_sse({'mods_changed': True})
            return json.dumps(res)
        except (ValueError, FileNotFoundError, FileExistsError, RuntimeError, OSError) as exc:
            response.status = 409 if isinstance(exc, (RuntimeError, FileExistsError)) else 400
            return json.dumps({'ok': False, 'error': str(exc)})

    @app.post('/api/mods/open_folder', skip=['project_scope'])
    def api_mods_open_folder():
        response.content_type = 'application/json'
        mods_dir = get_mods_folder() or ''
        if not mods_dir or not os.path.isdir(mods_dir):
            response.status = 400
            return json.dumps({'ok': False, 'error': 'No mods folder is configured in Settings.'})
        try:
            if callable(open_folder_fn):
                open_folder_fn(mods_dir)
            return json.dumps({'ok': True})
        except Exception as exc:
            response.status = 500
            return json.dumps({'ok': False, 'error': str(exc)})

    return {
        'api_mods_installed': api_mods_installed,
        'api_mods_read': api_mods_read,
        'api_mods_toggle': api_mods_toggle,
        'api_mods_clean_test': api_mods_clean_test,
        'api_mods_open_folder': api_mods_open_folder,
    }
