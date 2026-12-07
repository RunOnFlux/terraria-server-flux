import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import fluxterraria as ft  # noqa: E402

TSHOCK_ARGS = ['-world', '/tshock/FluxWorld.wld', '-autocreate', '2', '-worldname', 'FluxWorld', '-maxplayers', '255']


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / 'data'
        self.data.mkdir()
        env = {'FLUX_DATA_DIR': str(self.data), 'FLUX_LOG_DIR': self.tmp.name,
               'FLUX_PLUGINS_DIR': str(Path(self.tmp.name) / 'plugins')}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def world(self, version, name='FluxWorld.wld'):
        path = self.data / name
        path.write_bytes(struct.pack('<i', version) + b'relogic')
        return path


class Settings(Base):
    def test_a_tshock_spec_keeps_working(self):
        s = ft.settings_from({}, TSHOCK_ARGS)
        self.assertEqual((s['edition'], s['version'], s['world'], s['size'], s['maxplayers']),
                         ('vanilla', 'latest', 'FluxWorld.wld', '2', 255))

    def test_environment_wins_over_arguments(self):
        s = ft.settings_from({'WORLD_FILENAME': 'Other.wld', 'WORLD_SIZE': 'Large', 'WORLD_EVIL': 'Crimson',
                              'WORLD_DIFFICULTY': 'Journey', 'TERRARIA_EDITION': 'TShock'}, TSHOCK_ARGS)
        self.assertEqual((s['world'], s['size'], s['evil'], s['difficulty'], s['edition']),
                         ('Other.wld', '3', 'crimson', '3', 'tshock'))

    def test_a_large_vanilla_world_is_made_medium_on_a_small_plan(self):
        with mock.patch.object(ft, 'memory_limit_mb', return_value=1000):
            self.assertEqual(ft.settings_from({'WORLD_SIZE': 'Large'}, [])['size'], '2')
            self.assertEqual(ft.settings_from({'WORLD_SIZE': 'Large', 'TERRARIA_EDITION': 'TShock'}, [])['size'], '3')
        with mock.patch.object(ft, 'memory_limit_mb', return_value=2000):
            self.assertEqual(ft.settings_from({'WORLD_SIZE': 'Large'}, [])['size'], '3')

    def test_world_size_follows_the_memory_when_nobody_chose(self):
        with mock.patch.object(ft, 'memory_limit_mb', return_value=1000):
            self.assertEqual(ft.settings_from({}, [])['size'], '1')
        with mock.patch.object(ft, 'memory_limit_mb', return_value=2000):
            self.assertEqual(ft.settings_from({}, [])['size'], '2')

    def test_bad_values_block(self):
        for env in ({'TERRARIA_EDITION': 'tmodloader'}, {'WORLD_FILENAME': '../x.wld'},
                    {'WORLD_FILENAME': 'x.txt'}):
            with self.assertRaises(ft.Blocked):
                ft.settings_from(env, [])

    def test_line_breaks_cannot_add_serverconfig_lines(self):
        s = ft.settings_from({'WORLD_SEED': 'a\npassword=', 'MOTD': 'hi\nsecure=0'}, [])
        text = ft.vanilla_serverconfig(s, {'Settings': {'ServerPassword': 'p\nport=1'}})
        self.assertNotIn('\npassword=\n', text)
        self.assertNotIn('\nsecure=0', text)
        self.assertNotIn('\nport=1\n', text)


class Memory(Base):
    def test_old_arguments_do_not_make_a_medium_world_on_a_small_plan(self):
        with mock.patch.object(ft, 'memory_limit_mb', return_value=1000):
            self.assertEqual(ft.settings_from({}, TSHOCK_ARGS)['size'], '1')
            self.assertEqual(ft.settings_from({'WORLD_SIZE': 'Medium'}, TSHOCK_ARGS)['size'], '2')

    def test_a_password_keeps_its_spaces(self):
        text = ft.vanilla_serverconfig(ft.settings_from({}, []), {'Settings': {'ServerPassword': ' p w '}})
        self.assertIn('\npassword= p w \n', text)

    def test_a_config_without_settings_blocks(self):
        (self.data / 'config.json').write_text('{"ServerPassword": "x"}')
        with self.assertRaises(ft.Blocked):
            ft.read_config()


class Config(Base):
    def test_unreadable_config_blocks_instead_of_dropping_the_password(self):
        (self.data / 'config.json').write_text('{ "Settings": {')
        with self.assertRaises(ft.Blocked):
            ft.read_config()

    def test_the_skeleton_is_what_the_panel_can_edit_by_line(self):
        ft.ensure_vanilla_config()
        text = (self.data / 'config.json').read_text()
        self.assertIn('"RestApiEnabled": false', text)
        self.assertIn('"ApplicationRestTokens": {}', text)

    def test_only_a_superadmin_token_opens_the_console(self):
        (self.data / 'config.json').write_text(json.dumps({'Settings': {'ApplicationRestTokens': {
            'abcdef123456': {'Username': 'flux-panel', 'UserGroupName': 'superadmin'},
            'guest1234567': {'Username': 'x', 'UserGroupName': 'default'}}}}))
        self.assertTrue(ft.token_ok('abcdef123456'))
        self.assertFalse(ft.token_ok('guest1234567'))
        self.assertFalse(ft.token_ok(''))
        self.assertFalse(ft.token_ok('nope'))


class Worlds(Base):
    def test_a_newer_world_is_refused(self):
        build = {'edition': 'tshock', 'version': '6.2.1', 'terraria': '1.4.5.8'}
        ft.check_world(self.world(326), build)
        with self.assertRaises(ft.Blocked):
            ft.check_world(self.world(329), build)

    def test_unlisted_releases(self):
        self.assertIsNone(ft.max_format('1.4.7.0'))
        self.assertEqual(ft.max_format('1.4.5.7'), 325)

    def test_backup_once_per_build_change(self):
        world = self.world(326)
        build = {'edition': 'vanilla', 'version': '1.4.6.2', 'terraria': '1.4.6.2'}
        self.assertIsNotNone(ft.backup_before_change(world, build))
        ft.flux_dir().mkdir()
        ft.state_path().write_text(json.dumps({'build': 'vanilla-1.4.6.2'}))
        self.assertIsNone(ft.backup_before_change(world, build))


class Hourly(Base):
    def test_copies_a_changed_world_and_keeps_three_days(self):
        world = self.world(329)
        os.utime(world, (1_000_000, 1_000_000))
        self.assertIsNotNone(ft.hourly_backup(world))
        self.assertIsNone(ft.hourly_backup(world), 'unchanged worlds are not copied again')
        folder = self.data / 'backups'
        for hour in range(80):
            (folder / f'flux-20200101-{hour:06}-hourly-FluxWorld.wld').write_bytes(b'x')
        os.utime(world, (2_000_000, 2_000_000))
        ft.hourly_backup(world)
        self.assertEqual(len(list(folder.glob('flux-*-hourly-*'))), 72)

    def test_brackets_in_the_world_name(self):
        world = self.world(329, 'My[1].wld')
        os.utime(world, (1_000_000, 1_000_000))
        self.assertIsNotNone(ft.hourly_backup(world))
        self.assertIsNone(ft.hourly_backup(world))

    def test_not_while_it_is_being_written(self):
        self.assertIsNone(ft.hourly_backup(self.world(329)))


class Versions(Base):
    def test_vanilla_file_names(self):
        self.assertEqual(ft.vanilla_version('terraria-server-1462.zip'), '1.4.6.2')
        self.assertIsNone(ft.vanilla_version('terraria-server-../.zip'))

    def test_old_vanilla_cannot_be_pinned(self):
        with self.assertRaises(ft.Blocked):
            ft.resolve({'edition': 'vanilla', 'version': '1.4.5.8'})

    def test_a_failed_lookup_keeps_the_installed_build(self):
        self.fake_install('1.4.6.1')
        with mock.patch.object(ft, 'http_get', side_effect=OSError('down')):
            self.assertEqual(ft.resolve({'edition': 'vanilla', 'version': 'latest'})['version'], '1.4.6.1')

    def fake_install(self, version):
        folder = ft.install_dir('vanilla', version)
        folder.mkdir(parents=True)
        (folder / 'bin').write_bytes(b'server')
        (folder / '.flux.json').write_text(json.dumps(
            {'edition': 'vanilla', 'version': version, 'terraria': version, 'url': '', 'files': {'bin': 6}}))
        return folder

    def test_a_half_synced_install_does_not_count(self):
        folder = self.fake_install('1.4.6.1')
        (folder / 'bin').write_bytes(b'se')
        self.assertEqual(ft.installed('vanilla'), [])

    def test_a_release_that_cannot_be_fetched_runs_the_installed_one(self):
        self.fake_install('1.4.6.1')
        new = {'edition': 'vanilla', 'version': '1.4.6.2', 'terraria': '1.4.6.2', 'url': 'http://127.0.0.1:1/x'}
        build, folder = ft.install_or_fall_back(
            {'edition': 'vanilla', 'version': 'latest', 'world': 'FluxWorld.wld'}, new)
        self.assertEqual(build['version'], '1.4.6.1')
        self.assertTrue((folder / 'bin').exists())

    def test_tshock_releases_carry_their_terraria_version(self):
        asset = lambda name: {'name': name, 'browser_download_url': 'u/' + name}
        releases = [
            {'prerelease': True, 'assets': [asset('TShock-9.0.0-for-Terraria-9.9.9.9-linux-x64-Release.zip')]},
            {'assets': [asset('TShock-6.2.1-for-Terraria-1.4.5.8-linux-arm64-Release.zip'),
                        asset('TShock-6.2.1-for-Terraria-1.4.5.8-linux-x64-Release.zip')]},
            {'assets': [asset('TShock-6.1.0-for-Terraria-1.4.5.6-linux-x64-Release.zip')]},
        ]
        with mock.patch.object(ft, 'http_get', return_value=json.dumps(releases).encode()):
            found = ft.tshock_releases()
        self.assertEqual([(r['version'], r['terraria']) for r in found], [('6.2.1', '1.4.5.8')])


class Console(Base):
    def test_the_panels_commands_in_vanilla_words(self):
        self.assertEqual(ft.translate('/kick "Bob the Builder" "spam"'), ('send', 'kick Bob the Builder'))
        self.assertEqual(ft.translate('/ban add "Bob" ""'), ('send', 'ban Bob'))
        self.assertEqual(ft.translate('/broadcast hello there'), ('send', 'say hello there'))
        self.assertEqual(ft.translate('/off'), ('send', 'exit'))
        self.assertEqual(ft.translate('/save'), ('send', 'save'))
        self.assertEqual(ft.translate('/mute "Bob"')[0], 'reply')

    def test_bans_can_be_listed_and_removed(self):
        (self.data / 'banlist.txt').write_text('//Bob\n1.2.3.4\n//Al\nsteam:1\n')
        self.assertEqual([b['name'] for b in ft.read_bans()], ['Bob', 'Al'])
        bans = ft.read_bans()
        bans.pop(0)
        ft.write_bans(bans)
        self.assertEqual((self.data / 'banlist.txt').read_text(), '//Al\nsteam:1\n')

    def test_roster(self):
        lines = [': Bob (1.2.3.4:5)', 'Al (X) (steam:99)', '<Eve> hi (there)', '2 players connected.']
        self.assertEqual(ft.parse_playing(lines), ['Bob', 'Al (X)'])
        self.assertEqual(ft.parse_playing([': No players connected.']), [])


if __name__ == '__main__':
    unittest.main()
