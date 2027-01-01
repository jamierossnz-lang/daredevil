"""
apps.arr.deletions: shows and movies deleted in Plex get a Sonarr / Radarr
rescan. Plex, Sonarr and Radarr are mocked; the cache is a local one.

    python manage.py test apps.arr
"""
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.arr import deletions, tasks
from apps.arr.clients import ArrError

LOCAL_CACHE = override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
SECTIONS = {'PLEX_TV_SECTION': 'TV Shows', 'PLEX_MOVIE_SECTION': 'Movies'}


class FakePlex:
    """Answers a library listing the way Plex does, from .shows and .movies:
    (ratingKey, episodes, guids) for a show, (ratingKey, guids) for a movie."""

    def __init__(self):
        self.shows, self.movies = [], []
        self.library = SimpleNamespace(section=lambda name: SimpleNamespace(key={'TV Shows': '2', 'Movies': '1'}[name]))

    def query(self, path, params=None, timeout=None):
        root = ET.Element('MediaContainer')
        if params['type'] == 2:
            for key, episodes, guids in self.shows:
                self._add(ET.SubElement(root, 'Directory', ratingKey=str(key), leafCount=str(episodes)), guids)
        else:
            for key, guids in self.movies:
                self._add(ET.SubElement(root, 'Video', ratingKey=str(key)), guids)
        return root

    @staticmethod
    def _add(element, guids):
        for guid in guids:
            ET.SubElement(element, 'Guid', id=guid)


@LOCAL_CACHE
class NoticeTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.plex = FakePlex()
        self.plex.shows = [(1, 69, ['imdb://tt0397306', 'tvdb://73141']), (2, 10, ['tvdb://999'])]
        self.plex.movies = [(7, ['tmdb://438631']), (8, ['tmdb://1'])]
        self.sonarr, self.radarr = mock.Mock(), mock.Mock()
        self.sonarr.series_list.return_value = [{'id': 5, 'title': 'American Dad!', 'tvdbId': 73141},
                                                {'id': 6, 'title': 'Other', 'tvdbId': 999}]
        self.radarr.movies.return_value = [{'id': 9, 'title': 'Dune', 'tmdbId': 438631},
                                           {'id': 10, 'title': 'Kept', 'tmdbId': 1}]
        self.files = {}          # Sonarr's episode files by series, as a rescan left them
        self.rescan_status = ['completed']
        for app in (self.sonarr, self.radarr):
            app.command.return_value = {'id': 41}
            app.get.side_effect = self.answer
        for target, value in (('apps.plex.client.get_plex', mock.Mock(return_value=self.plex)),
                              ('apps.arr.deletions.sonarr', mock.Mock(return_value=self.sonarr)),
                              ('apps.arr.deletions.radarr', mock.Mock(return_value=self.radarr)),
                              ('apps.arr.deletions.is_configured', mock.Mock(return_value=True)),
                              ('apps.arr.deletions.env_file.setting', mock.Mock(side_effect=SECTIONS.get)),
                              ('apps.arr.deletions.time.sleep', mock.Mock())):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertEqual(deletions.notice(), {'first': True})   # the first look only remembers

    def answer(self, path, **params):
        if path.startswith('/command/'):
            return {'status': self.rescan_status.pop(0) if len(self.rescan_status) > 1 else self.rescan_status[0]}
        if path == '/episodefile':
            return self.files.get(params['seriesId'], [])
        raise AssertionError(path)

    def test_nothing_deleted(self):
        self.assertEqual(deletions.notice(), {'rescanned': [], 'samples': []})
        self.sonarr.command.assert_not_called()
        self.radarr.command.assert_not_called()

    def test_a_show_deleted_in_plex_is_rescanned_in_sonarr(self):
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        self.assertEqual(deletions.notice(), {'rescanned': ['American Dad!'], 'samples': []})
        self.sonarr.command.assert_called_once_with('RescanSeries', seriesId=5)

    def test_episodes_deleted_from_a_show(self):
        self.plex.shows = [(1, 12, ['imdb://tt0397306', 'tvdb://73141']), (2, 10, ['tvdb://999'])]
        deletions.notice()
        self.sonarr.command.assert_called_once_with('RescanSeries', seriesId=5)

    def test_new_episodes_and_shows_are_not_deletions(self):
        self.plex.shows = [(1, 70, ['tvdb://73141']), (2, 11, ['tvdb://999']), (3, 1, ['tvdb://5'])]
        deletions.notice()
        self.sonarr.command.assert_not_called()

    def test_a_movie_deleted_in_plex_is_rescanned_in_radarr(self):
        self.plex.movies = [(8, ['tmdb://1'])]
        self.assertEqual(deletions.notice(), {'rescanned': ['Dune'], 'samples': []})
        self.radarr.command.assert_called_once_with('RescanMovie', movieId=9)
        self.sonarr.command.assert_not_called()

    def test_an_empty_library_is_not_everything_deleted(self):
        self.plex.shows = []
        deletions.notice()
        self.sonarr.command.assert_not_called()
        # The last look is kept, so a deletion after that is still caught
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        deletions.notice()
        self.sonarr.command.assert_called_once_with('RescanSeries', seriesId=5)

    def test_a_rescan_that_failed_is_asked_for_again(self):
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        self.sonarr.command.side_effect = ArrError('Sonarr did not respond in time')
        with self.assertRaises(ArrError):
            deletions.notice()
        self.sonarr.command.side_effect = None
        deletions.notice()
        self.assertEqual(self.sonarr.command.call_count, 2)

    def test_plex_not_answering_changes_nothing(self):
        self.plex.query = mock.Mock(side_effect=ConnectionError('refused'))
        self.assertEqual(deletions.notice(), {'skipped': "Plex didn't answer"})
        self.plex.query = FakePlex.query.__get__(self.plex)
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        deletions.notice()
        self.sonarr.command.assert_called_once_with('RescanSeries', seriesId=5)

    def test_the_task_says_what_it_did(self):
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        self.assertEqual(tasks.notice_plex_deletions(), 'rescanned 1: American Dad!')
        self.assertEqual(tasks.notice_plex_deletions(), 'nothing deleted')

    # ── Sample clips a rescan took for episodes ───────────────────────────────

    def test_a_sample_the_rescan_picked_up_is_deleted(self):
        self.files[5] = [{'id': 70, 'size': 70_000_000, 'relativePath': 'Season 22/E02-Two Wolves/Sample/ad.s22e02-sample.mkv'},
                         {'id': 71, 'size': 900_000_000, 'relativePath': 'Season 22/American Dad! - S22E03.mkv'}]
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        result = deletions.notice()
        self.assertEqual(result['samples'], ['Season 22/E02-Two Wolves/Sample/ad.s22e02-sample.mkv'])
        self.sonarr.delete_episode_file.assert_called_once_with(70)
        self.assertEqual(tasks.notice_plex_deletions(), 'nothing deleted')

    def test_the_samples_are_looked_for_once_the_rescan_has_finished(self):
        self.rescan_status = ['queued', 'started', 'completed']
        self.files[5] = [{'id': 70, 'size': 1, 'relativePath': 'Season 1/E01-Pilot/Sample/x.sample.mkv'}]
        self.plex.shows = [(2, 10, ['tvdb://999'])]
        deletions.notice()
        status_checks = [c for c in self.sonarr.get.call_args_list if c.args[0].startswith('/command/')]
        self.assertEqual(len(status_checks), 3)
        self.sonarr.delete_episode_file.assert_called_once_with(70)

    def test_a_movie_sample_is_deleted(self):
        self.radarr.movies.return_value[0].update(hasFile=True, movieFile={
            'id': 80, 'size': 23_000_000, 'relativePath': 'Dune.2021.1080p.sample.mkv'})
        self.plex.movies = [(8, ['tmdb://1'])]
        self.assertEqual(deletions.notice()['samples'], ['Dune.2021.1080p.sample.mkv'])
        self.radarr.delete_movie_file.assert_called_once_with(80)

    def test_what_counts_as_a_sample(self):
        small, big = 50_000_000, deletions.SAMPLE_MAX
        for path, size, expected in (('Season 01/E02-Two Wolves/Sample/dune.s01e02-sample.mkv', small, True),
                                     ('Season 11/E04-x/Sample/lwt.s11e04.1080p.web.h264-edith.sample.mkv', small, True),
                                     ('Event.Horizon.1997.1080p.sample.mkv', small, True),
                                     ('Season 01/Show - S01E03 - Free Sample.mkv', small, False),
                                     ('Season 01/Sample/a-real-episode.mkv', big, False),
                                     ('Season 01/Show - S01E01 - Pilot.mkv', small, False)):
            self.assertEqual(deletions.is_sample({'relativePath': path, 'size': size}), expected, path)
