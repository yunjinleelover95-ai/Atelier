"""Read chosen installed mods on top of the game, so their assets can be browsed and edited.

Atelier normally reads only the game's own containers. Opening a mod in the Library's 1MOD folder
puts its assets in place of the game's (or beside them, when a mod adds new ones) everywhere
Atelier reads an asset.

Each distinct set of mods has its own cache folder, and switch() moves every module to it while
nothing else is running. Nothing decoded with a mod can therefore be served as a game original, or the reverse.
Every read uses a private copy of the container: the files in the mods folder are never written,
and never held open, so they can still be switched off or replaced while Atelier runs.

config imports this module, so anything that needs config is imported where it is used.
"""
from dataclasses import dataclass
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time

CACHE_FOLDER = 'mods'           # short: game paths nest deeply below it, and Windows limits length
_KEEP = 2                       # cache folders kept, including the current one
_COMPANIONS = ('.uasset', '.uexp', '.ubulk', '.uptnl')


@dataclass(frozen=True)
class Source:
    id: str                     # path in the mods folder without its extension, as the drawer lists it
    container: str              # absolute path of the .utoc, or of the .pak for a legacy mod
    stamp: tuple                # every container file's name, size and time when it was opened

    @property
    def key(self):
        return hashlib.sha256(repr((self.id, self.container, self.stamp)).encode('utf-8')).hexdigest()[:24]


class Unreadable(ValueError):
    """A mod whose assets Atelier cannot read. The message is shown to the user."""


_sources = ()                   # lowest priority first
_selected = ()                  # the ids this session was asked to read
_problems = {}                  # id -> why it is not being read
_overlaps = []                  # [(virtual path, losing id, winning id)] from the last index build
_assets = {}                    # id -> the virtual paths (no extension) of that mod's assets
_files = {}                     # Source.key -> {virtual path, lower case, no extension: {ext: path}}
_kinds = None                   # virtual path, lower case, no extension -> Library type; see kind()
_lock = threading.Lock()


# ── choosing mods ────────────────────────────────────────────────────────────────────────────────

def priority(name):
    """Unreal's patch order for a container name: Foo_P is a patch and Foo_9_P outranks it."""
    match = re.fullmatch(r'.*?(?:_(\d+))?_P', name, re.I)
    return 0 if not match else 100 * (int(match[1]) + 1 if match[1] and int(match[1]) >= 1 else 1)


def _stamp(container):
    stem = os.path.basename(container).rsplit('.', 1)[0].casefold()
    partition = re.compile(re.escape(stem) + r'_s[1-9]\d*\.ucas')
    rows = []
    with os.scandir(os.path.dirname(container)) as entries:
        for entry in entries:
            name = entry.name.casefold()
            if name in (stem + '.pak', stem + '.utoc', stem + '.ucas') or partition.fullmatch(name):
                info = os.stat(entry.path)
                rows.append((name, info.st_size, info.st_mtime_ns))
    return tuple(sorted(rows))


def locate(folder, mod_id):
    """The mod as a Source. Raises Unreadable when it is missing, switched off or incomplete."""
    parts = mod_id.split('/') if isinstance(mod_id, str) else []
    if not parts or any(p in ('', '.', '..') or ':' in p or '\\' in p or '\0' in p for p in parts):
        raise Unreadable('Choose an installed mod from the list.')
    root = os.path.realpath(folder)
    stem = os.path.join(root, *parts)
    parent = os.path.normcase(os.path.realpath(os.path.dirname(stem)))
    if parent != os.path.normcase(root) and not parent.startswith(os.path.normcase(root).rstrip(os.sep) + os.sep):
        raise Unreadable('This mod is outside your mods folder.')
    container = next((stem + ext for ext in ('.utoc', '.pak') if os.path.isfile(stem + ext)), None)
    if container is None:
        raise Unreadable('This mod is switched off or no longer installed.')
    if container.endswith('.utoc') and not os.path.isfile(stem + '.ucas'):
        raise Unreadable('The companion .ucas file is missing.')
    return Source('/'.join(parts), container, _stamp(container))


def saved_ids(saved, folder):
    """The chosen ids from the config value, or () when they belong to a different mods folder."""
    if not isinstance(saved, dict) or not folder or not isinstance(saved.get('ids'), list):
        return ()
    if not isinstance(saved.get('folder'), str) or _folder_key(saved['folder']) != _folder_key(folder):
        return ()
    return tuple(dict.fromkeys(i for i in saved['ids'] if isinstance(i, str) and i))


def _folder_key(folder):
    return os.path.normcase(os.path.realpath(folder))


def start(saved, folder, cache_root):
    """Fix this session's mods. Returns the cache folder to use: cache_root itself without any."""
    global _sources, _selected, _problems, _overlaps
    folder = folder if isinstance(folder, str) and '\0' not in folder else ''
    _selected, found, problems = saved_ids(saved, folder), [], {}
    for mod_id in _selected:
        try:
            found.append(locate(folder, mod_id))
        except (Unreadable, OSError) as error:
            problems[mod_id] = str(error)
    found.sort(key=lambda s: (priority(os.path.basename(s.id)), s.id.casefold(), s.id))
    _sources, _problems, _overlaps = tuple(found), problems, []
    _files.clear()
    _assets.clear()
    if not found:
        return cache_root
    digest = hashlib.sha256('\n'.join(s.key for s in found).encode('utf-8')).hexdigest()[:10]
    return os.path.join(cache_root, CACHE_FOLDER, digest)


def prune(cache_root, current):
    """Drop the caches of older selections. Without mods, the last one used is kept for next time."""
    root = os.path.join(cache_root, CACHE_FOLDER)
    if os.path.islink(root) or os.path.isjunction(root):
        return
    try:
        folders = [e.path for e in os.scandir(root) if e.is_dir(follow_symlinks=False)
                   and re.fullmatch(r'[0-9a-f]{10}', e.name)]
        others = [p for p in folders if os.path.normcase(p) != os.path.normcase(current)]
        others.sort(key=os.path.getmtime, reverse=True)
    except OSError:
        return
    for path in others[_KEEP - 1:]:
        shutil.rmtree(_long(path), ignore_errors=True)


def start_prune(cache_root, current):
    threading.Thread(target=prune, args=(cache_root, current), name='mod-cache-prune', daemon=True).start()


# ── state ────────────────────────────────────────────────────────────────────────────────────────

def active():
    """The mods being read this session, lowest priority first."""
    return _sources


def source_for(container):
    """The Source whose container this is, or None for one of the game's."""
    if not _sources or not container:
        return None
    return next((s for s in _sources if s.container.casefold() == str(container).casefold()), None)


def problem(source, message):
    with _lock:
        if _problems.get(source.id) != message:
            _problems[source.id] = message
            print(f"  [warn] installed mod {source.id}: {message}", file=sys.stderr, flush=True)


def problems():
    with _lock:
        return dict(_problems)


def set_assets(source, paths):
    _assets[source.id] = tuple(paths)


def assets(source):
    """The virtual paths of the mod's assets, spelled as the index spells them."""
    from atelier.index import ensure_index
    ensure_index()
    return _assets.get(source.id, ())


def set_overlaps(rows):
    global _overlaps
    _overlaps = list(rows)


def issues():
    """Warnings for the prerequisite check and the Mods drawer."""
    out = [f"Atelier isn't reading the installed mod {mod_id}. {why}" for mod_id, why in problems().items()]
    pairs = {}
    for path, loser, winner in _overlaps:
        pairs.setdefault((loser, winner), []).append(path)
    for (loser, winner), paths in pairs.items():
        out.append(f"{winner} and {loser} both change {os.path.basename(paths[0])}"
                   + (f" and {len(paths) - 1} more" if len(paths) > 1 else '')
                   + f". Atelier is reading {winner}.")
    return out


def describe(saved, folder):
    """What the Mods drawer shows: the saved choice, what this session reads, and any warnings."""
    selected = saved_ids(saved, folder)
    return {'selected': list(selected), 'active': [s.id for s in _sources],
            'restart': sorted(selected) != sorted(_selected), 'issues': issues()}


# Every module-level name derived from config._CACHE. tests/test_mod_sources.py fails when one is missing.
CACHE_NAMES = ('_CACHE', 'WORK_IMPORT_ROOT', 'CACHE_3DVIEW', 'THUMBS_DIR', '_CACHE_DYE', '_PATH')


def switch(folder, ids):
    """Read exactly these mods from now on. The caller holds operations.change_all()."""
    from atelier import asset_cache, config, import_server, index
    from atelier.handlers import mesh_toc
    old = config._CACHE
    new = start({'folder': folder, 'ids': list(ids)}, folder, config._CACHE_ROOT)
    import_server.reset()
    if new != old:
        for name, module in list(sys.modules.items()):
            if module is None or not name.startswith('atelier.'):
                continue
            for attribute in CACHE_NAMES:
                value = getattr(module, attribute, None)
                if isinstance(value, str) and (value == old or value.startswith(old + os.sep)):
                    setattr(module, attribute, new + value[len(old):])
        os.makedirs(new, exist_ok=True)
        asset_cache.reload()
    mesh_toc.clear_toc_cache()
    index.reload_mods()


def open_mods(folder, ids):
    """switch(), then unpack every mod. Goes back to the previous mods when one cannot be read."""
    from atelier import operations
    previous = _selected
    for attempt in range(60):       # thumbnails and previews that are already running finish first
        try:
            with operations.change_all():
                switch(folder, ids)
                try:
                    if missing := problems():
                        raise Unreadable(next(iter(missing.values())))
                    for source in _sources:
                        if not files(source):
                            raise Unreadable(problems().get(source.id) or 'It has no game assets to read.')
                except (OSError, ValueError, RuntimeError):
                    switch(folder, previous)
                    raise
                return
        except operations.BusyError:
            if attempt == 59:
                raise
            time.sleep(0.25)


def companions(folder, mod_id, installed):
    """The mod with its own repair packages: Skin_9999999_P and Skin!ModFixer_99999999_P."""
    def base(name):
        return re.sub(r'(_\d+)?_P$', '', name, flags=re.I).casefold()
    parent, _, name = mod_id.rpartition('/')
    found = [mod_id]
    for other in installed:
        where, _, label = other.rpartition('/')
        if where == parent and '!' in label[1:] and base(label.rsplit('!', 1)[0]) == base(name):
            try:
                check(locate(folder, other))
            except (Unreadable, OSError):
                continue            # an incomplete repair package must not stop the mod opening
            found.append(other)
    return found


_COSTUME = re.compile(r'characters/(\d{4})/(\1\d{3})/', re.I)


def costumes(source):
    """The costumes this mod changes, recolours included. A recolour has materials and textures but
    no model of its own: it wears the main costume's. Only files that replace the game's count,
    because authors also park their own additions in unrelated costume folders."""
    from atelier.index import game_lookup
    game = game_lookup()
    return sorted({m[2] for path in assets(source)
                   if (m := _COSTUME.match(path)) and path.lower() + '.uasset' in game})


def recolours(game_rel):
    """The costumes wearing this model that the opened mods change, the model's own costume first.
    Empty when there is nothing to switch between."""
    from atelier.handlers.meshstudio import skin_meshes
    model = _COSTUME.match(game_rel.replace('\\', '/'))
    if not model:
        return []
    owner, found = model[2], set()
    for skin in {skin for source in _sources for skin in costumes(source)} - {owner}:
        if skin[:4] != owner[:4]:
            continue
        try:
            bodies = [row['game_rel'] for row in skin_meshes(skin) if row.get('kind') == 'body']
        except (OSError, ValueError, RuntimeError) as error:
            print(f'[recolours] Could not read the model of costume {skin}: {error}', file=sys.stderr)
            continue
        if any((m := _COSTUME.match(body)) and m[2] == owner for body in bodies):
            found.add(skin)
    return [owner, *sorted(found)] if found else []


def _kinds_path():
    from atelier import config
    return os.path.join(config.DATA_ROOT, '_state', 'mod-asset-kinds.json')


def kind(game_rel):
    """The Library type of an asset seen in a mod, or None. Mods often ignore the game's naming.

    Kept on disk: a project can hold an edit of such an asset after its mod is closed."""
    global _kinds
    if _kinds is None:
        try:
            with open(_kinds_path(), encoding='utf-8') as stream:
                saved = json.load(stream)
            _kinds = saved if isinstance(saved, dict) else {}
        except (OSError, ValueError):
            _kinds = {}
    return _kinds.get(game_rel.replace('\\', '/').lower()) if _kinds else None


def _remember_kinds(found):
    from atelier.storage import atomic_json
    global _kinds
    kind('')
    if any(_kinds.get(key) != value for key, value in found.items()):
        _kinds = {**_kinds, **found}
        atomic_json(_kinds_path(), _kinds)


def require_game_only(action):
    """Repairs compare a mod with the game's own files, which an overlay would replace."""
    if _sources:
        raise ValueError(f"{action} needs the game's own files. Open Mods and choose "
                         "Use game files first.")


# ── reading ──────────────────────────────────────────────────────────────────────────────────────

def _long(path):
    from atelier.handlers.mod_open import _long as long_path
    return long_path(path)


def list_paths(source):
    """Every file the mod's directory names, as a path from its mount. Nothing is unpacked."""
    from atelier import legacy_pak
    import io_lib
    if source.container.lower().endswith('.pak'):
        names, why = legacy_pak.check(source.container)
        if why:
            raise Unreadable(why)
        mount = legacy_pak.Pak(source.container).mount
        return [_game_path(_joined(mount, name)) for name in names]
    toc = io_lib.parse_toc(source.container)
    names = [name for name, _index in io_lib.parse_dir_index(toc)]
    if not names and toc.entry_count:
        raise Unreadable('Its file list is missing or protected, so Atelier cannot read it.')
    return [_game_path(name) for name in names]


def _game_path(raw):
    """A mod cooked in its author's own project lists Their/Content/... for what the game mounts as
    Marvel/Content/... Both are /Game/ to the engine. Engine and plugin content is left alone."""
    clean = re.sub(r'^(?:\.\./)+', '', raw.replace('\\', '/')).lstrip('/')
    project, _, rest = clean.partition('/')
    if rest.lower().startswith('content/') and project.lower() not in ('engine', 'marvel'):
        return 'Marvel/' + rest
    return raw


def _joined(mount, name):
    return mount.replace('\\', '/').rstrip('/') + '/' + name.replace('\\', '/').lstrip('/')


def check(source):
    """Refuse a mod Atelier could not use before it is chosen. Author passwords still apply."""
    from atelier import mod_inputs
    from atelier.index import _virtual_path
    try:
        paths = list_paths(source)
    except Unreadable:
        raise
    except Exception as error:
        raise Unreadable(f'Atelier cannot read its file list. {error}') from error
    if not any(p.lower().endswith('.uasset') and _virtual_path(p)[0] for p in paths):
        raise Unreadable('It has no game assets to read. For audio or config mods, use Open a mod.')
    package, = mod_inputs.catalog(source.container)
    if mod_inputs.password_problem(package.files.values(), None):
        raise Unreadable('Its author locked it with a password. Use Open a mod and enter the password there.')


def _folder(source):
    from atelier import config
    return _long(os.path.join(config._CACHE, 'mod-sources', source.key))


def staged(source):
    """The path of a private copy of the mod's container. Copied once for each set of mods."""
    from atelier import mod_inputs
    from atelier.inflight import key_lock
    folder = os.path.join(_folder(source), 'src')
    target = os.path.join(folder, 'package' + os.path.splitext(source.container)[1].lower())
    with key_lock('mod-source-copy', source.key):
        if os.path.isfile(target):
            return target
        try:
            unchanged = _stamp(source.container) == source.stamp
        except OSError:
            unchanged = False
        if not unchanged:
            raise Unreadable(f'The installed mod {source.id} changed since you opened it. Open it again.')
        package, = mod_inputs.catalog(source.container)
        partial = folder + '.partial'
        shutil.rmtree(partial, ignore_errors=True)
        try:
            copies = mod_inputs.stage(package, partial)
            if mod_inputs.password_problem(copies, None):
                raise Unreadable('Its author locked it with a password.')
            # A folder without the container (an interrupted removal) must not block the rename.
            shutil.rmtree(folder, ignore_errors=True)
            os.rename(partial, folder)
        finally:
            shutil.rmtree(partial, ignore_errors=True)
        return target


def containers():
    """Private copies of every mod being read, lowest priority first, for the native reader."""
    return [_ordinary(staged(source)) for source in _sources]


def _ordinary(path):
    """Without the verbatim prefix from _long. .NET handles long paths itself, and a verbatim path
    stops working as soon as anything joins to it with a forward slash."""
    if path.startswith('\\\\?\\UNC\\'):
        return '\\\\' + path[8:]
    return path[4:] if path.startswith('\\\\?\\') else path


def files(source):
    """{virtual path, lower case, no extension: {ext: path}} for the mod's packages, unpacked once."""
    from atelier import legacy_pak, mod_inputs
    from atelier.handlers import mod_open
    from atelier.index import _virtual_path
    from atelier.inflight import key_lock
    from atelier.storage import atomic_json
    known = _files.get(source.key)
    if known is not None:
        return known
    work = _folder(source)
    manifest = os.path.join(work, 'files.json')
    with key_lock('mod-source-unpack', source.key):
        if source.key in _files:
            return _files[source.key]
        try:
            with open(manifest, encoding='utf-8') as stream:
                saved = json.load(stream)
        except (OSError, ValueError):
            container = staged(source)
            package, = mod_inputs.catalog(container)
            shutil.rmtree(os.path.join(work, 'unpacked'), ignore_errors=True)
            report, unpacked = mod_open._unpack_files(work, package, list(package.files.values()))
            why = ' '.join(row['problem'] for row in report if row.get('problem'))
            # Only an IoStore unpack starts at the game's root. A legacy pak leaves out its mount.
            mount = legacy_pak.Pak(container).mount if container.endswith('.pak') else ''
            saved = {'problem': why, 'files': {}}
            for raw, path in unpacked.values():
                stem, ext = os.path.splitext(raw)
                if ext.lower() not in _COMPANIONS:
                    continue
                virtual, _mount = _virtual_path(_game_path(_joined(mount, stem) if mount else stem) + '.uasset')
                if virtual:
                    saved['files'].setdefault(virtual[:-len('.uasset')].lower(), {})[ext.lower()] = (
                        os.path.relpath(path, work).replace('\\', '/'))
            from atelier.package_class import KINDS, main_class
            saved['kinds'] = {name: kind for name, parts in saved['files'].items() if '.uasset' in parts
                              and (kind := KINDS.get(main_class(os.path.join(work, *parts['.uasset'].split('/')))))}
            # A failed read may be temporary (a missing tool), so the next start tries it again.
            if not why:
                atomic_json(manifest, saved)
        if saved['problem']:
            problem(source, saved['problem'])
        result = {name: {ext: os.path.join(work, *rel.split('/')) for ext, rel in parts.items()}
                  for name, parts in saved['files'].items()}
        _remember_kinds(saved.get('kinds') or {})
        _files[source.key] = result
        return result


def package(source, virtual):
    """{ext: path} for one asset in the mod, or {} when it could not be unpacked."""
    parts = files(source).get(virtual.lower(), {})
    return parts if '.uasset' in parts else {}


# ── native reader ────────────────────────────────────────────────────────────────────────────────

_native = {}                    # tool identity -> bool


def native_supported():
    """Whether the installed AtelierNative can mount mods. Older builds would ignore them and
    return the game's asset without saying so, so they are asked first."""
    from atelier import hostos
    from atelier.tools import NATIVE
    tool = hostos.installed_tool(NATIVE)
    if not tool:
        return False
    info = os.stat(tool)
    key = (str(tool), info.st_size, info.st_mtime_ns)
    if key not in _native:
        try:
            result = hostos.run_exe([NATIVE, 'help'], capture_output=True, text=True, timeout=30)
            _native[key] = '--mods' in (result.stdout or '')
        except Exception:
            return False
    return _native[key]


NATIVE_TOO_OLD = ('This build of AtelierNative cannot read installed mods. Rebuild it with '
                  'scripts/toolchain.py build --only AtelierNative, then restart Atelier.')


def native_args():
    """Extra AtelierNative options, or [] when no mods are being read. '|' is not valid in a
    Windows filename, and the copies' own names never contain it."""
    if not _sources:
        return []
    if not native_supported():
        raise RuntimeError(NATIVE_TOO_OLD)
    return ['--mods', '|'.join(containers())]
