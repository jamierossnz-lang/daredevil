"""
config.env_file: what update() accepts, and that python-dotenv (the app) and
Docker Compose both read back exactly what was saved. Each test works on its
own .env in a temp folder.

    python manage.py test config
"""
import errno
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock, skipUnless

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase

from config import env_file

ORIGINAL = 'SECRET_KEY=s3cret\nDOWNLOADS_DIR=/srv/downloads\nNTFY_TOPIC=old\n'

# Fine to save, but each needs care in how it's written: it must read back
# exactly, and must not set any other key
AWKWARD = [
    '"http://plex:32400" DOWNLOADS_DIR=/',  # a quoted value with a second key after it
    'pa ss #word',                           # unquoted, ' #' starts a comment
    '"quoted"',
    'cost$5 and $SECRET_KEY',                # Compose expands $NAME outside single quotes
    ' padded ',
    'TV Shows',
    'unicode ✓ ünï',
    '',
]

# Keys whose values are any single line of text
FREE_TEXT = [key for key, check in env_file.WRITABLE.items() if check is None]


class EnvFileCase(SimpleTestCase):
    def setUp(self):
        logging.disable(logging.INFO)  # '.env updated: …' on every save
        self.addCleanup(logging.disable, logging.NOTSET)
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.env = self.folder / '.env'
        self.env.write_text(ORIGINAL)
        patch = mock.patch.dict(os.environ, {'DAREDEVIL_ENV_FILE': str(self.env)})
        patch.start()
        self.addCleanup(patch.stop)

    def files(self):
        return sorted(p.name for p in self.folder.iterdir())


class UpdateTests(EnvFileCase):
    def test_awkward_values_read_back_exactly(self):
        for value in AWKWARD:
            with self.subTest(value=value):
                env_file.update({'NTFY_TOPIC': value})
                env = env_file.read()
                self.assertEqual(env['NTFY_TOPIC'], value)
                self.assertEqual(env_file.setting('NTFY_TOPIC'), value)
                self.assertEqual(env['DOWNLOADS_DIR'], '/srv/downloads')
                self.assertEqual(set(env), {'SECRET_KEY', 'DOWNLOADS_DIR', 'NTFY_TOPIC'})

    def test_plain_values_are_written_without_quotes(self):
        # `docker run --env-file` would keep quotes as part of the value
        env_file.update({'PLEX_TV_SECTION': 'TV Shows', 'PLEX_URL': 'http://192.168.1.10:32400', 'NTFY_TOKEN': ''})
        lines = self.env.read_text().splitlines()
        self.assertIn('PLEX_TV_SECTION=TV Shows', lines)
        self.assertIn('PLEX_URL=http://192.168.1.10:32400', lines)
        self.assertIn('NTFY_TOKEN=', lines)

    def test_replaces_existing_lines_and_appends_new_keys(self):
        env_file.update({'NTFY_TOPIC': 'new', 'NTFY_TOKEN': 'tk_1'})
        self.assertEqual(self.env.read_text(),
                         'SECRET_KEY=s3cret\nDOWNLOADS_DIR=/srv/downloads\nNTFY_TOPIC=new\nNTFY_TOKEN=tk_1\n')

    def test_refuses_bad_values_and_writes_nothing(self):
        refused = {
            'NTFY_TOPIC': ['a\nDOWNLOADS_DIR=/', 'a\rb', 'a\x00b', 'a\tb', 'a b',
                           "it's", 'back\\slash', '${SECRET_KEY}', 5],
            'PUID': ['0', '00', '-1', '1.5', 'abc', '99999999999'],
            'PGID': ['0'],
            'TZ': ['Not/A_Zone', 'UTC; rm -rf /'],
            'PLEX_CLAIM': ['abc', 'claim-'],
            'PLEX_URL': ['ftp://plex:32400', 'http://', 'plex:notaport'],
            'NTFY_URL': ['ntfy.sh', 'javascript:alert(1)'],
            'FLARESOLVERR_URL': ['flaresolverr:8191'],
            'REDIS_URL': ['http://redis:6379'],
            'QBITTORRENT_PORT': ['0', '65536', 'eighty'],
            'DEBUG': ['yes'],
            # Not settings the app may write at all
            'DOWNLOADS_DIR': ['/'],
            'COMPOSE_FILE': ['other.yml'],
            'NTFY_TOPIC\n': ['x'],
        }
        for key, values in refused.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(env_file.NotSaved):
                    env_file.update({key: value})
        self.assertEqual(self.env.read_text(), ORIGINAL)

    def test_accepts_good_values_and_blank_clears_them(self):
        good = {
            'PUID': '99', 'PGID': '100', 'TZ': 'Pacific/Auckland', 'PLEX_CLAIM': 'claim-AbC_12-xyz',
            'PLEX_URL': '192.168.1.10:32400', 'NTFY_URL': 'https://ntfy.sh',
            'FLARESOLVERR_URL': 'http://flaresolverr:8191', 'REDIS_URL': 'redis://redis:6379/0',
            'QBITTORRENT_PORT': '8080', 'DEBUG': 'False',
        }
        env_file.update(good)
        env = env_file.read()
        self.assertEqual({key: env[key] for key in good}, good)
        env_file.update(dict.fromkeys(good, ''))
        env = env_file.read()
        self.assertEqual({key: env[key] for key in good}, dict.fromkeys(good, ''))

    def test_one_bad_value_saves_none_of_them(self):
        with self.assertRaises(env_file.NotSaved):
            env_file.update({'NTFY_TOPIC': 'fine', 'PUID': '0'})
        self.assertEqual(self.env.read_text(), ORIGINAL)

    def test_the_message_names_the_setting_but_not_the_value(self):
        with self.assertRaises(env_file.NotSaved) as caught:
            env_file.update({'QBITTORRENT_PASSWORD': "hunter2's"})
        self.assertIn('QBITTORRENT_PASSWORD', str(caught.exception))
        self.assertNotIn('hunter2', str(caught.exception))

    def test_a_missing_env_file_is_an_error(self):
        self.env.unlink()
        with self.assertRaises(env_file.NotSaved):
            env_file.update({'NTFY_TOPIC': 'new'})
        self.assertEqual(self.files(), [])


class WriteTests(EnvFileCase):
    def test_keeps_the_file_mode_and_leaves_no_temp_file(self):
        self.env.chmod(0o640)
        env_file.update({'NTFY_TOPIC': 'new'})
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o640)
        self.assertEqual(self.files(), ['.env'])

    def test_rewrites_in_place_when_env_is_a_mount_point(self):
        # A rename can't replace a file that's bind-mounted on its own
        self.env.write_text(ORIGINAL + 'NTFY_TOKEN=a-long-token-that-goes-away\n')
        inode = self.env.stat().st_ino
        with mock.patch('config.env_file.os.replace', side_effect=OSError(errno.EBUSY, 'Device or resource busy')):
            env_file.update({'NTFY_TOKEN': ''})
        self.assertEqual(self.env.stat().st_ino, inode)
        self.assertEqual(self.env.read_text(), ORIGINAL + 'NTFY_TOKEN=\n')
        self.assertEqual(self.files(), ['.env'])

    def test_a_write_error_is_reported_and_changes_nothing(self):
        with mock.patch('config.env_file.os.replace', side_effect=OSError(errno.EACCES, 'Permission denied')):
            with self.assertRaises(env_file.NotSaved):
                env_file.update({'NTFY_TOPIC': 'new'})
        self.assertEqual(self.env.read_text(), ORIGINAL)
        self.assertEqual(self.files(), ['.env'])

    def test_saves_at_the_same_time_all_land(self):
        with ThreadPoolExecutor(len(FREE_TEXT)) as pool:
            list(pool.map(lambda key: env_file.update({key: f'value-of-{key}'}), FREE_TEXT))
        env = env_file.read()
        self.assertEqual({key: env.get(key) for key in FREE_TEXT}, {key: f'value-of-{key}' for key in FREE_TEXT})

    def test_a_reader_never_sees_a_half_written_file(self):
        seen = []
        done = threading.Event()

        def read_until_done():
            while not done.is_set():
                seen.append(env_file.read().get('DOWNLOADS_DIR'))

        reader = threading.Thread(target=read_until_done)
        reader.start()
        try:
            for n in range(100):
                env_file.update({'NTFY_TOPIC': f'topic-{n}'})
        finally:
            done.set()
            reader.join()
        self.assertTrue(seen)
        self.assertEqual(set(seen), {'/srv/downloads'})


@skipUnless(shutil.which('docker'), 'needs the docker CLI')
class ComposeReadsTheSameTests(EnvFileCase):
    """Docker Compose parses .env with its own rules, as root, on every `up`."""

    def test_compose_reads_back_what_was_saved(self):
        saved = dict(zip(FREE_TEXT, AWKWARD))
        env_file.update(saved)
        (self.folder / 'compose.yml').write_text(
            'services:\n'
            '  app:\n'
            '    image: alpine\n'
            '    env_file: .env\n'
            '    environment:\n'
            '      DOWNLOADS: ${DOWNLOADS_DIR}\n'
        )
        # Only what the docker CLI needs: Compose lets the environment override
        # .env, and this process has the real .env loaded into it
        keep = ('PATH', 'HOME', 'TMPDIR', 'DOCKER_HOST', 'DOCKER_CONFIG', 'DOCKER_CONTEXT')
        result = subprocess.run(
            ['docker', 'compose', 'config', '--format', 'json'], cwd=self.folder, capture_output=True,
            text=True, timeout=60, env={k: v for k, v in os.environ.items() if k in keep})
        if result.returncode:
            self.skipTest(f'docker compose config failed: {result.stderr.strip()}')
        environment = json.loads(result.stdout)['services']['app']['environment']
        # `config` writes a literal $ as $$
        read = {key: (value or '').replace('$$', '$') for key, value in environment.items()}
        self.assertEqual({key: read.get(key) for key in saved}, saved)
        self.assertEqual(read['DOWNLOADS_DIR'], '/srv/downloads')
        self.assertEqual(read['DOWNLOADS'], '/srv/downloads')


class RefusedSaveTests(EnvFileCase):
    """A refused save answers with JSON the page can show, and changes nothing."""

    def post(self, view, data):
        response = view(RequestFactory().post('/', data=json.dumps(data), content_type='application/json'))
        return response.status_code, json.loads(response.content)

    def test_app_settings(self):
        from apps.media_tracker.views import app_settings_save
        with self.settings():  # the view sets django.conf.settings; keep that inside the test
            plex_url = settings.PLEX_URL
            status, body = self.post(app_settings_save, {'PLEX_URL': 'http://elsewhere:32400', 'PUID': '0'})
            self.assertEqual((status, body['ok']), (400, False))
            self.assertIn('PUID', body['error'])
            self.assertEqual(settings.PLEX_URL, plex_url)
        self.assertEqual(self.env.read_text(), ORIGINAL)

    def test_app_settings_applies_a_good_save(self):
        from apps.media_tracker.views import app_settings_save
        with self.settings():
            status, body = self.post(app_settings_save, {'PLEX_URL': 'http://elsewhere:32400', 'PUID': '99'})
            self.assertEqual((status, body['ok']), (200, True))
            self.assertEqual(settings.PLEX_URL, 'http://elsewhere:32400')
        self.assertEqual(env_file.read()['PUID'], '99')

    def test_qbittorrent_connection(self):
        from apps.qbt.views import connection_save
        status, body = self.post(connection_save, {'host': 'qbittorrent', 'port': 8080, 'username': 'admin',
                                                   'password': "it's"})
        self.assertEqual(status, 400)
        self.assertIn('QBITTORRENT_PASSWORD', body['error'])
        self.assertEqual(self.env.read_text(), ORIGINAL)

    def test_flaresolverr_address(self):
        from apps.arr.views import prowlarr_flaresolverr
        status, body = self.post(prowlarr_flaresolverr, {'url': 'not an address'})
        self.assertEqual((status, body['ok']), (400, False))
        self.assertIn('FLARESOLVERR_URL', body['error'])
        self.assertEqual(self.env.read_text(), ORIGINAL)
