"""Installed mods read over the game: selection, index overlay, extraction and cache separation."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bottle import Bottle

from atelier import config, import_server, index, mod_sources, texture_history
from atelier.handlers import mod_open, texture
from atelier.web import routes_mods
import fake_paks

VANILLA = 'Characters/T_Test'
ADDED = 'Characters/T_Added'


class ModFixture:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='atelier-mod-sources-')))
        self.paks, self.mods, self.cache = self.root / 'Paks', self.root / 'Paks/~mods', self.root / '_cache'
        self.mods.mkdir(parents=True)
        self.container(self.paks / 'pakchunkTest-Windows', 'T_Test')
        self.addCleanup(mod_sources.start, None, '', str(self.cache))
        self.enterContext(patch.multiple(index, PAKS=str(self.paks), _CACHE_FILE=str(self.cache / 'index.json'),
                                         _INDEX=None, _GAME=None, _FAILED=[], _OPT_MIPS=set(), warm_views=lambda: None))
        self.enterContext(patch.object(texture_history, 'compare'))

    def container(self, stem, name):
        fake_paks.write(str(stem) + '.utoc', fake_paks.dir_index_blob(name=name + '.uasset'))
        Path(str(stem) + '.ucas').write_bytes(stem.name.encode())

    def start(self, *ids):
        cache = mod_sources.start({'folder': str(self.mods), 'ids': list(ids)}, str(self.mods), str(self.cache))
        self.enterContext(patch.object(config, '_CACHE', cache))
        index._INDEX = None
        return cache

    def unpack(self, calls):
        """Stand in for retoc: each container yields the asset its directory names."""
        def run(container, out):
            calls.append(container)
            for path, _ in index.io_lib.parse_dir_index(index.io_lib.parse_toc(container)):
                base = Path(out, path.replace('../', ''))
                base.parent.mkdir(parents=True, exist_ok=True)
                base.write_bytes(b'header')
                base.with_suffix('.uexp').write_bytes(Path(container).with_suffix('.ucas').read_bytes())
                base.with_suffix('.ubulk').write_bytes(b'')
            return mod_open._walk(out), None
        self.enterContext(patch.object(mod_open, '_unpack', side_effect=run))
        self.enterContext(patch.object(mod_open, '_manifest_package_count', return_value=None))


class ModSourcesTests(ModFixture, unittest.TestCase):
    def test_no_selection_leaves_the_cache_and_index_exactly_as_before(self):
        self.container(self.mods / 'Skin_9999999_P', 'T_Test')
        self.assertEqual(self.start(), str(self.cache))
        self.assertEqual(index.ensure_index(), [(VANILLA + '.uasset', 'pakchunkTest-Windows.utoc',
                                                 'Marvel/Content/Marvel/')])
        self.assertIs(index.game_lookup(), index.index_lookup())
        self.assertEqual(texture._extract_from_mods([VANILLA]), ({}, [VANILLA]))
        self.assertEqual(mod_sources.native_args(), [])

    def test_chosen_mods_replace_and_add_assets_without_entering_the_saved_game_index(self):
        self.container(self.mods / 'Skin_9999999_P', 't_test')
        self.container(self.mods / 'New_9999999_P', 'T_Added')
        self.container(self.mods / 'Ignored_9999999_P', 'T_Ignored')
        cache = self.start('Skin_9999999_P', 'New_9999999_P')
        self.assertNotEqual(cache, str(self.cache))
        lookup = index.index_lookup()
        # The game's spelling stays: saved project files are named after it.
        self.assertEqual(lookup['characters/t_test.uasset'][0], VANILLA + '.uasset')
        container = lookup['characters/t_test.uasset'][1]
        self.assertTrue(os.path.samefile(os.path.join(str(self.paks), container), self.mods / 'Skin_9999999_P.utoc'))
        self.assertIn('characters/t_added.uasset', lookup)
        self.assertNotIn('characters/t_ignored.uasset', lookup)
        self.assertEqual(list(index.game_lookup()), ['characters/t_test.uasset'])
        self.assertEqual(index.game_lookup()['characters/t_test.uasset'][1], 'pakchunkTest-Windows.utoc')
        saved = json.loads((self.cache / 'index.json').read_text())
        self.assertEqual([row[1] for row in saved['entries']], ['pakchunkTest-Windows.utoc'])
        # Reading it back from disk overlays the mods again.
        index._INDEX = None
        self.assertEqual(index.index_lookup()['characters/t_test.uasset'][1], container)

    def test_patch_number_then_name_decides_and_the_overlap_is_reported(self):
        self.assertLess(mod_sources.priority('Skin'), mod_sources.priority('Skin_P'))
        self.assertLess(mod_sources.priority('Skin_P'), mod_sources.priority('Skin_1_P'))
        self.assertLess(mod_sources.priority('Skin_9_P'), mod_sources.priority('Skin_10_P'))
        for name in ('Zebra_1_P', 'Apple_9999999_P', 'Berry_9999999_P'):
            self.container(self.mods / name, 'T_Test')
        self.start('Berry_9999999_P', 'Apple_9999999_P', 'Zebra_1_P')
        self.assertIn('Berry_9999999_P', index.index_lookup()['characters/t_test.uasset'][1])
        self.assertTrue(any('Atelier is reading Berry_9999999_P' in issue for issue in mod_sources.issues()))

    def test_extraction_publishes_the_mods_bytes_once_and_leaves_the_mod_alone(self):
        self.container(self.mods / 'Skin_9999999_P', 't_test')
        calls, original = [], mod_sources._stamp(str(self.mods / 'Skin_9999999_P.utoc'))
        cache = self.start('Skin_9999999_P')
        self.unpack(calls)
        work = os.path.join(cache, 'import')
        self.enterContext(patch.object(texture, 'WORK_IMPORT_ROOT', work))
        for _ in range(2):
            found, rest = texture._extract_from_mods([VANILLA, 'Characters/T_Game'])
            self.assertEqual(rest, ['Characters/T_Game'])
        stem, container, _mount = found[VANILLA]
        self.assertEqual(Path(stem + '.uexp').read_bytes(), b'Skin_9999999_P')
        self.assertEqual(Path(stem).name, 'T_Test')
        self.assertFalse(os.path.exists(stem + '.ubulk'))   # an empty companion is not an asset
        self.assertEqual(len(calls), 1)
        self.assertTrue(mod_sources._ordinary(calls[0]).startswith(cache))         # never the file in the mods folder
        self.assertEqual(mod_sources._stamp(container), original)
        self.assertEqual(len(list(self.mods.iterdir())), 2)

    def test_a_failed_unpack_is_reported_and_never_becomes_the_game_asset(self):
        self.container(self.mods / 'Skin_9999999_P', 'T_Test')
        self.start('Skin_9999999_P')
        with patch.object(mod_open, '_unpack', return_value=([], 'retoc could not unpack it')), \
                patch.object(mod_open, '_manifest_package_count', return_value=None), \
                patch.object(texture, '_extract_game_legacy') as game:
            self.assertEqual(texture._extract_legacy([VANILLA]), {})
            game.assert_not_called()
        self.assertIn('retoc could not unpack it', ' '.join(mod_sources.issues()))

    def test_legacy_pak_paths_include_their_mount(self):
        (self.mods / 'Old.pak').write_bytes(b'pak')
        self.start('Old')
        pak = SimpleNamespace(mount='../../../Marvel/Content/Marvel/')

        def unpack(_container, out):
            path = Path(out, 'Characters/T_Added.uasset')
            path.parent.mkdir(parents=True)
            path.write_bytes(b'old')
            return [str(path)], None
        with patch('atelier.legacy_pak.check', return_value=(['Characters/T_Added.uasset'], None)), \
                patch('atelier.legacy_pak.Pak', return_value=pak), \
                patch.object(mod_open, '_unpack', side_effect=unpack):
            self.assertIn('characters/t_added.uasset', index.index_lookup())
            source, = mod_sources.active()
            self.assertEqual(Path(mod_sources.package(source, ADDED)['.uasset']).read_bytes(), b'old')

    def test_a_mod_changed_after_start_is_not_mixed_into_this_session(self):
        self.container(self.mods / 'Skin_9999999_P', 'T_Test')
        self.start('Skin_9999999_P')
        (self.mods / 'Skin_9999999_P.ucas').write_bytes(b'a newer version')
        with self.assertRaisesRegex(mod_sources.Unreadable, 'Open it again'):
            mod_sources.containers()

    def test_each_selection_has_its_own_cache_and_old_ones_are_pruned(self):
        for name in ('A_P', 'B_P', 'C_P'):
            self.container(self.mods / name, 'T_Test')
        folders = [self.start(name) for name in ('A_P', 'B_P', 'C_P')]
        self.assertEqual(len(set(folders)), 3)
        for n, folder in enumerate(folders):
            os.makedirs(folder)
            os.utime(folder, (n, n))
        keep = self.cache / 'mods/notes'
        keep.mkdir()
        mod_sources.prune(str(self.cache), folders[0])
        self.assertEqual([os.path.isdir(f) for f in folders], [True, False, True])
        self.assertTrue(keep.is_dir())

    def test_missing_disabled_and_escaping_choices_are_refused(self):
        (self.mods / 'Off_P.utoc.disabled').write_bytes(b'')
        (self.mods / 'Half_P.utoc').write_bytes(b'')
        for mod_id in ('Off_P', 'Half_P', '../pakchunkTest-Windows', 'C:/x', '', None):
            with self.subTest(mod_id), self.assertRaises(mod_sources.Unreadable):
                mod_sources.locate(str(self.mods), mod_id)
        self.assertEqual(self.start('Off_P'), str(self.cache))
        self.assertIn('switched off', ' '.join(mod_sources.issues()))

    def test_a_choice_for_another_mods_folder_is_ignored(self):
        self.assertEqual(mod_sources.saved_ids({'folder': str(self.root), 'ids': ['A']}, str(self.mods)), ())

    def test_a_locked_or_audio_mod_cannot_be_chosen(self):
        self.container(self.mods / 'Skin_P', 'T_Test')
        source = mod_sources.locate(str(self.mods), 'Skin_P')
        with patch('atelier.mod_inputs.password_problem', return_value='locked'), \
                self.assertRaisesRegex(mod_sources.Unreadable, 'password'):
            mod_sources.check(source)
        with patch.object(mod_sources, 'list_paths', return_value=['../../../Marvel/Content/WwiseAudio/1.wem']), \
                self.assertRaisesRegex(mod_sources.Unreadable, 'no game assets'):
            mod_sources.check(source)

    def test_repairs_and_history_keep_to_the_game(self):
        mod_sources.require_game_only('Repatch')
        self.container(self.mods / 'Skin_P', 'T_Test')
        self.start('Skin_P')
        with self.assertRaisesRegex(ValueError, 'Repatch'):
            mod_sources.require_game_only('Repatch')
        with patch.object(texture_history, '_remember') as remember:
            texture_history.observe('Marvel/Content/Marvel/Characters/1011/MI_A', {
                'textures': {'D': 'Characters/T_A'}, 'texture_classes': {'D': 'Texture2D'}})
            remember.assert_not_called()

    def test_native_reader_gets_copies_and_an_old_build_is_refused(self):
        self.container(self.mods / 'Skin_P', 'T_Test')
        cache = self.start('Skin_P')
        with patch.object(mod_sources, 'native_supported', return_value=True):
            flag, value = mod_sources.native_args()
            self.assertEqual(flag, '--mods')
            self.assertTrue(value.startswith(cache) and os.path.isfile(value))
            self.assertEqual(mod_sources._ordinary('\\\\?\\C:\\a\\b.utoc'), 'C:\\a\\b.utoc')
            self.assertEqual(mod_sources._ordinary('\\\\?\\UNC\\nas\\mods\\b.utoc'), '\\\\nas\\mods\\b.utoc')
        with patch.object(mod_sources, 'native_supported', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'AtelierNative'):
                mod_sources.native_args()
            tool = self.root / 'tool'
            tool.write_bytes(b'')
            with patch.object(import_server.hostos, 'installed_tool', return_value=str(tool)), \
                    patch.object(config, 'get_aes_key', return_value='ab' * 32), \
                    self.assertRaisesRegex(import_server.ImportError, 'AtelierNative'):
                import_server._source()


class LibraryFolderTests(ModFixture, unittest.TestCase):
    def browse(self, path=''):
        from atelier.web import browse
        with patch.object(config, 'get_mods_folder', return_value=str(self.mods)), \
                patch.object(config, 'get_read_mods', return_value={'folder': str(self.mods), 'ids': ['Later_P']}):
            return browse._browse_game_dispatch(path)

    def test_folder_lists_mods_and_opens_their_assets_at_the_real_path(self):
        (self.mods / 'Skins').mkdir()
        self.container(self.mods / 'Skins/Skin_P', 'T_Test')
        self.container(self.mods / 'Later_P', 'T_Test')
        self.container(self.mods / 'Plain_P', 'T_Test')
        (self.mods / 'Off_P.pak.disabled').write_bytes(b'')
        self.start('Skins/Skin_P')
        self.assertEqual(self.browse()[0]['rel_path'], '1MOD')
        rows = self.browse('1MOD')
        self.assertEqual([r['rel_path'] for r in rows],
                         ['1MOD/Skins/Skin_P', '1MOD/Later_P', '1MOD/Plain_P'])
        self.assertEqual([r.get('mod_id') for r in rows], [None, 'Later_P', 'Plain_P'])
        self.assertEqual(self.browse('1MOD/Skins'), rows[:1])
        asset, = self.browse('1MOD/Skins/Skin_P')
        self.assertEqual((asset['file_type'], asset['game_rel']), ('texture', VANILLA))
        self.assertEqual(self.browse('1MOD/Plain_P'), [])

    def test_an_asset_read_from_another_mod_says_so(self):
        self.container(self.mods / 'A_P', 'T_Test')
        self.container(self.mods / 'B_P', 'T_Test')
        self.start('A_P', 'B_P')
        self.assertEqual(self.browse('1MOD/A_P')[0]['mod_note'], 'Read from B_P')
        self.assertNotIn('mod_note', self.browse('1MOD/B_P')[0])


class RecolourTests(ModFixture, unittest.TestCase):
    """A recolour wears another costume's model, so only its textures and materials are in a mod."""
    GAME = ('1033001/Meshes/SK_1033_1033001', '1033001/Texture/T_1033001_Body_D',
            '1033006/Textures/T_1033006_Body_D', '1033100/Texture/T_1033100_Body_D',
            '1033504/Meshes/SK_1033_1033504', '1033504/Texture/T_1033504_Body_D')
    BODIES = {'1033001': '1033001', '1033006': '1033001', '1033100': '1033001', '1033504': '1033504'}

    def open(self, *changed):
        self.start()
        source = SimpleNamespace(id='Skin_P')
        game = {f'characters/1033/{p.lower()}.uasset': (f'Characters/1033/{p}.uasset', 'game.utoc', 'Marvel/Content/Marvel/')
                for p in self.GAME}
        self.enterContext(patch.object(index, 'game_lookup', return_value=game))
        self.enterContext(patch.object(mod_sources, 'assets', return_value=['Characters/1033/' + p for p in changed]))
        self.enterContext(patch.object(mod_sources, '_sources', (source,)))
        from atelier.handlers import meshstudio
        self.enterContext(patch.object(meshstudio, 'skin_meshes', side_effect=lambda skin: [
            {'kind': 'body', 'game_rel': 'Characters/1033/{0}/Meshes/SK_1033_{0}'.format(self.BODIES[skin])}]))
        return source

    def test_costumes_are_those_whose_game_files_the_mod_replaces(self):
        source = self.open(*self.GAME[:4], '1033504/Materials/AuthorsOwn')
        self.assertEqual(mod_sources.costumes(source), ['1033001', '1033006', '1033100'])

    def test_recolours_share_the_model_and_list_its_own_costume_first(self):
        self.open(*self.GAME)
        self.assertEqual(mod_sources.recolours('Characters/1033/1033001/Meshes/SK_1033_1033001_Lobby'),
                         ['1033001', '1033006', '1033100'])
        self.assertEqual(mod_sources.recolours('Characters/1033/1033504/Meshes/SK_1033_1033504'), [])
        self.assertEqual(mod_sources.recolours('Environment/SM_Crate'), [])

    def test_an_unreadable_costume_does_not_hide_the_others(self):
        self.open(*self.GAME[:4])
        from atelier.handlers import meshstudio
        read = meshstudio.skin_meshes.side_effect
        def unreadable(skin):
            if skin == '1033006':
                raise RuntimeError('unreadable')
            return read(skin)
        with patch.object(meshstudio, 'skin_meshes', side_effect=unreadable):
            self.assertEqual(mod_sources.recolours(self.GAME[0].join(('Characters/1033/', ''))), ['1033001', '1033100'])

    def test_route_names_each_recolour(self):
        self.open(*self.GAME[:4])
        app = Bottle()
        routes_mods.register(app, lambda: str(self.mods))
        route = next(r for r in app.routes if r.rule == '/api/mods/recolours')
        with patch.object(routes_mods, 'request', SimpleNamespace(query={'game_rel': 'Characters/1033/' + self.GAME[0]})):
            result = json.loads(route.callback())
        self.assertEqual([r['skin_id'] for r in result['recolours']], ['1033001', '1033006', '1033100'])
        self.assertTrue(all(r['label'] for r in result['recolours']))


class SwitchTests(ModFixture, unittest.TestCase):
    """Opening a mod while Atelier runs."""
    def setUp(self):
        super().setUp()
        from atelier import asset_cache
        from atelier.handlers import dye  # noqa: F401  (modules that keep paths into the cache)
        from atelier.web import routes  # noqa: F401
        self.enterContext(patch.object(config, 'DATA_ROOT', str(self.root)))
        self.enterContext(patch.object(mod_sources, '_kinds', None))
        self.enterContext(patch.object(config, '_CACHE_ROOT', str(self.cache)))
        self.enterContext(patch.object(import_server, 'reset'))
        self.before = config._CACHE
        for name, module in list(sys.modules.items()):
            if name.startswith('atelier.') and module is not None:
                for attribute in mod_sources.CACHE_NAMES:
                    value = getattr(module, attribute, None)
                    if isinstance(value, str) and value.startswith(self.before):
                        self.enterContext(patch.object(module, attribute, str(self.cache) + value[len(self.before):]))
        self.addCleanup(asset_cache.reload)
        self.container(self.mods / 'Skin_P', 'T_Test')

    def test_no_module_keeps_a_path_into_the_previous_cache(self):
        index.ensure_index()
        self.unpack([])
        mod_sources.open_mods(str(self.mods), ['Skin_P'])
        self.assertIn('Skin_P', index.index_lookup()['characters/t_test.uasset'][1])
        inside = str(self.cache) + os.sep
        allowed = {('atelier.config', '_CACHE_ROOT'), ('atelier.index', '_CACHE_ROOT'), ('atelier.index', '_CACHE_FILE')}
        stale = [(name, attribute) for name, module in list(sys.modules.items())
                 if name.startswith('atelier.') and module is not None
                 for attribute, value in list(vars(module).items())
                 if isinstance(value, (str, Path)) and (str(value) + os.sep).startswith(inside)
                 and not str(value).startswith(config._CACHE) and (name, attribute) not in allowed]
        self.assertEqual(stale, [])
        mod_sources.open_mods(str(self.mods), [])
        self.assertEqual(config._CACHE, str(self.cache))
        self.assertEqual(index.index_lookup()['characters/t_test.uasset'][1], 'pakchunkTest-Windows.utoc')

    def test_a_mod_that_cannot_be_unpacked_leaves_the_previous_one_open(self):
        self.unpack([])
        mod_sources.open_mods(str(self.mods), ['Skin_P'])
        self.container(self.mods / 'Bad_P', 'T_Test')
        with patch.object(mod_open, '_unpack', return_value=([], 'no')), self.assertRaises(ValueError):
            mod_sources.open_mods(str(self.mods), ['Bad_P'])
        self.assertEqual([s.id for s in mod_sources.active()], ['Skin_P'])

    def test_a_repair_package_opens_with_its_mod(self):
        for name in ('Bear_9999999_P', 'Bear!ModFixer_99999999_P', 'Bear_Cub_9999999_P'):
            self.container(self.mods / name, 'T_Test')
        (self.mods / 'Skin!ModFixer_99999999_P.utoc').write_bytes(b'')   # its .ucas is missing
        installed = ['Bear!ModFixer_99999999_P', 'Bear_9999999_P', 'Bear_Cub_9999999_P', 'Skin!ModFixer_99999999_P']
        self.assertEqual(mod_sources.companions(str(self.mods), 'Bear_9999999_P', installed),
                         ['Bear_9999999_P', 'Bear!ModFixer_99999999_P'])
        self.assertEqual(mod_sources.companions(str(self.mods), 'Skin_P', installed), ['Skin_P'])

    def test_content_from_another_project_name_belongs_to_the_game(self):
        path = mod_sources._game_path
        self.assertEqual(path('../../../BeardedBeachCy/Content/Marvel/A'), 'Marvel/Content/Marvel/A')
        for kept in ('../../../Marvel/Content/Marvel/A', '../../../Engine/Content/A', 'Marvel/Plugins/X/Content/A'):
            self.assertEqual(path(kept), kept)

    def test_assets_are_listed_by_class_when_the_name_says_nothing(self):
        from atelier.web import browse
        self.assertEqual(browse._indexed_file_type('0000076B9F', 'Characters/1031', None), None)
        mod_sources._remember_kinds({'characters/1031/0000076b9f': 'texture', 'characters/1031/glasses': 'material'})
        mod_sources._kinds = None                           # a later session reads it back
        self.assertEqual(browse._indexed_file_type('0000076B9F', 'Characters/1031', None), 'texture')
        self.assertEqual(browse.project_file_type('Characters/1031/Glasses'), 'material')


class TaggedMaterialTests(unittest.TestCase):
    def test_named_parameter_association_is_read_like_the_games_numbered_one(self):
        from atelier.handlers.material_rebuild import _parameter_key

        def fields(**association):
            return [{'Name': 'ParameterInfo', 'Value': [
                {'Name': 'Name', 'Value': 'Roughness'}, {'Name': 'Association', **association},
                {'Name': 'Index', 'Value': -1}]}]
        named = _parameter_key('scalar', fields(ByteType='FName', EnumValue='GlobalParameter'))
        self.assertEqual(named, ('scalar', 'Roughness', 'GlobalParameter', -1))
        self.assertEqual(named, _parameter_key('scalar', fields(ByteType='Byte', Value=2)))


class ReadRouteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='atelier-read-route-')))
        self.saved = None
        self.enterContext(patch.object(config, 'get_read_mods', side_effect=lambda: self.saved))
        self.enterContext(patch.object(config, 'save_read_mods', side_effect=self.save))
        self.enterContext(patch.object(mod_sources, 'check'))
        self.opened = self.enterContext(patch.object(mod_sources, 'open_mods'))
        for name in ('One_P', 'Two_P'):
            for ext in ('.utoc', '.ucas'):
                (self.root / (name + ext)).write_bytes(b'mod')
        self.app = Bottle()
        routes_mods.register(self.app, lambda: str(self.root), state_path=self.root / 'state.json')

    def save(self, folder, ids):
        self.saved = {'folder': folder, 'ids': list(ids)} if ids else None

    def post(self, **body):
        data = json.dumps(body).encode()
        status = []
        out = self.app({'REQUEST_METHOD': 'POST', 'PATH_INFO': '/api/mods/read', 'CONTENT_TYPE': 'application/json',
                        'CONTENT_LENGTH': str(len(data)), 'wsgi.input': io.BytesIO(data), 'wsgi.errors': io.StringIO()},
                       lambda code, headers, exc=None: status.append(code))
        return int(status[0][:3]), json.loads(b''.join(out))

    def test_open_add_and_return_to_the_game(self):
        self.assertEqual(self.post(id='One_P')[0], 200)
        # Opening again changes nothing: a second click must never close the mod.
        self.assertEqual(self.post(id='One_P')[1]['selected'], ['One_P'])
        with patch.object(mod_sources, 'active', return_value=[SimpleNamespace(id='One_P')]):
            self.assertEqual(self.post(id='Two_P', add=True)[1]['selected'], ['One_P', 'Two_P'])
        self.assertEqual(self.post(id='Two_P')[1]['selected'], ['Two_P'])
        self.assertEqual(self.post(id='Gone_P')[0], 400)
        self.assertEqual(self.post()[0], 400)
        self.assertEqual(self.saved['ids'], ['Two_P'])
        self.assertEqual(self.post(none=True)[1]['selected'], [])
        self.opened.assert_called_with(str(self.root), [])

    def test_a_failed_open_does_not_change_the_saved_choice(self):
        self.post(id='One_P')
        self.opened.side_effect = ValueError('broken')
        self.assertEqual(self.post(id='Two_P')[0], 400)
        self.assertEqual(self.saved['ids'], ['One_P'])


if __name__ == '__main__':
    unittest.main()
