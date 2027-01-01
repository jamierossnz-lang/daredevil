"""
apps.arr.dynamic: which episodes a Dynamic show downloads as you watch.
Sonarr and Plex are mocked; the cache is a local one, never the live Redis.

    python manage.py test apps.arr
"""
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TestCase, override_settings

from apps.arr import dynamic, tasks
from apps.arr.clients import ArrError
from apps.arr.models import DynamicShow

NOW = datetime(2026, 12, 31, 12, tzinfo=dt_timezone.utc)
AIRED = '2024-01-01T00:00:00Z'
UNAIRED = '2027-03-01T00:00:00Z'
LOCAL_CACHE = override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})


def ep(season, number, has_file=False, air=AIRED, monitored=False):
    return {'id': season * 100 + number, 'seasonNumber': season, 'episodeNumber': number,
            'hasFile': has_file, 'airDateUtc': air, 'monitored': monitored}


def season(n, count, files=0, **kw):
    """Episodes 1…count of season n, the first `files` of them downloaded."""
    return [ep(n, i, has_file=i <= files, **kw) for i in range(1, count + 1)]


def plex(episodes, watched=()):
    """What Plex reports: every downloaded episode, `watched` being (season, episode) pairs."""
    return {(e['seasonNumber'], e['episodeNumber']): {'watched': (e['seasonNumber'], e['episodeNumber']) in watched,
                                                      'rating_key': str(e['id'])}
            for e in episodes if e['hasFile']}


def codes(eps):
    return [dynamic.code(e) for e in eps]


def watched_up_to(season_number, last):
    return {(season_number, i) for i in range(1, last + 1)}


@LOCAL_CACHE
class PlanTests(SimpleTestCase):
    def plan(self, episodes, states, queued=(), start=(1, 1), initial=3, mark=None):
        return dynamic.plan(episodes, states, set(queued), NOW, start, initial, mark)

    # Starting
    def test_from_the_pilot_gets_only_the_pilot(self):
        p = self.plan(season(1, 10), {}, initial=1)
        self.assertEqual(codes(p['window']), ['S01E01'])
        self.assertEqual(codes(p['search']), ['S01E01'])

    def test_from_a_chosen_episode_gets_it_and_the_two_after(self):
        p = self.plan(season(1, 10), {}, start=(1, 5))
        self.assertIsNone(p['last_watched'])
        self.assertEqual(codes(p['search']), ['S01E05', 'S01E06', 'S01E07'])

    def test_watched_before_the_start_doesnt_count(self):
        eps = season(1, 10, files=4)
        p = self.plan(eps, plex(eps, watched_up_to(1, 4)), start=(1, 6))
        self.assertIsNone(p['last_watched'])
        self.assertEqual(codes(p['window']), ['S01E06', 'S01E07', 'S01E08'])

    def test_a_start_past_the_end_has_nothing_to_get(self):
        p = self.plan(season(1, 4, files=4), plex(season(1, 4, files=4)), start=(1, 5))
        self.assertEqual((p['window'], p['search']), ([], []))

    # Watching
    def test_the_three_after_the_last_watched(self):
        eps = season(1, 10, files=6)
        p = self.plan(eps, plex(eps, watched_up_to(1, 5)))
        self.assertEqual(dynamic.code(p['last_watched']), 'S01E05')
        self.assertEqual(codes(p['window']), ['S01E06', 'S01E07', 'S01E08'])
        self.assertEqual(codes(p['search']), ['S01E07', 'S01E08'])
        self.assertEqual(p['mark'], (1, 5))

    def test_once_the_pilot_is_watched_the_next_three(self):
        eps = season(1, 10, files=1)
        p = self.plan(eps, plex(eps, {(1, 1)}), initial=1)
        self.assertEqual(codes(p['search']), ['S01E02', 'S01E03', 'S01E04'])

    def test_the_next_three_run_on_into_the_next_season(self):
        eps = season(1, 10, files=10) + season(2, 8)
        p = self.plan(eps, plex(eps, watched_up_to(1, 9)))
        self.assertEqual(codes(p['window']), ['S01E10', 'S02E01', 'S02E02'])
        self.assertEqual(codes(p['search']), ['S02E01', 'S02E02'])

    def test_last_watched_is_the_furthest_one(self):
        eps = season(1, 12, files=8)
        p = self.plan(eps, plex(eps, {(1, 1), (1, 2), (1, 8)}))
        self.assertEqual(dynamic.code(p['last_watched']), 'S01E08')

    def test_specials_are_left_out(self):
        eps = [ep(0, 1, has_file=True), ep(0, 2)] + season(1, 5)
        p = self.plan(eps, plex(eps, {(0, 1)}))
        self.assertIsNone(p['last_watched'])
        self.assertEqual(codes(p['window']), ['S01E01', 'S01E02', 'S01E03'])

    def test_all_watched(self):
        eps = season(1, 4, files=4)
        p = self.plan(eps, plex(eps, watched_up_to(1, 4)))
        self.assertEqual((p['window'], p['search'], p['monitor']), ([], [], []))

    # Never downloading what's there
    def test_nothing_to_do_when_the_next_three_are_there(self):
        eps = season(1, 10, files=8)
        p = self.plan(eps, plex(eps, watched_up_to(1, 5)))
        self.assertEqual((p['search'], p['monitor']), ([], []))

    def test_one_downloading_is_not_searched_again(self):
        eps = season(1, 10, files=6)
        p = self.plan(eps, plex(eps, watched_up_to(1, 5)), queued=[107])
        self.assertEqual(codes(p['search']), ['S01E08'])

    def test_one_plex_has_is_not_downloaded_again(self):
        """On the server without Sonarr knowing (copied in by hand, say)."""
        eps = season(1, 10, files=5)
        states = {**plex(eps, watched_up_to(1, 5)), (1, 6): {'watched': False, 'rating_key': '906'}}
        p = self.plan(eps, states)
        self.assertEqual(codes(p['search']), ['S01E07', 'S01E08'])

    def test_a_watched_episode_deleted_afterwards_isnt_downloaded_again(self):
        """Plex forgets an episode whose file is deleted; the mark remembers it was watched."""
        eps = season(1, 10, files=8)
        for e in eps[:5]:
            e['hasFile'] = False  # S01E01–E05 watched, then deleted
        states = plex(eps)       # Plex now only has S01E06–E08, unwatched
        p = self.plan(eps, states, mark=(1, 5))
        self.assertEqual(dynamic.code(p['last_watched']), 'S01E05')
        self.assertEqual(p['search'], [])
        self.assertEqual(p['mark'], (1, 5))

    def test_unwatching_the_mark_steps_back_past_deleted_episodes(self):
        """S01E01–E05 watched and deleted, S01E06 (the mark) marked unwatched to rewatch it."""
        eps = season(1, 10, files=8)
        for e in eps[:5]:
            e['hasFile'] = False
        p = self.plan(eps, plex(eps), mark=(1, 6))
        self.assertEqual(dynamic.code(p['last_watched']), 'S01E05')
        self.assertEqual(codes(p['window']), ['S01E06', 'S01E07', 'S01E08'])
        self.assertEqual(p['search'], [])

    def test_marking_unwatched_still_moves_it_back(self):
        eps = season(1, 12, files=9)
        p = self.plan(eps, plex(eps, watched_up_to(1, 2)), mark=(1, 9))
        self.assertEqual(dynamic.code(p['last_watched']), 'S01E02')
        self.assertEqual(codes(p['window']), ['S01E03', 'S01E04', 'S01E05'])
        self.assertEqual(p['mark'], (1, 2))

    def test_unwatching_everything_goes_back_to_the_start(self):
        eps = season(1, 12, files=9)
        p = self.plan(eps, plex(eps), start=(1, 1), initial=1, mark=(1, 9))
        self.assertIsNone(p['last_watched'])
        self.assertEqual(codes(p['window']), ['S01E01'])
        self.assertIsNone(p['mark'])

    def test_one_not_aired_yet_is_monitored_not_searched(self):
        eps = season(1, 6, files=5) + [ep(1, 7, air=UNAIRED), ep(1, 8, air=None), ep(1, 9, air=UNAIRED, monitored=True)]
        p = self.plan(eps, plex(eps, watched_up_to(1, 5)))
        self.assertEqual(codes(p['search']), ['S01E06'])
        self.assertEqual(codes(p['monitor']), ['S01E07', 'S01E08'])  # S01E09 is monitored already

    # Not acting on a bad read
    def test_does_nothing_when_plex_did_not_answer(self):
        p = self.plan(season(1, 10, files=3), None)
        self.assertEqual(p['skipped'], "Plex didn't answer")
        self.assertEqual((p['search'], p['monitor']), ([], []))

    def test_does_nothing_when_plex_cant_find_a_show_that_has_files(self):
        p = self.plan(season(1, 10, files=3), {})
        self.assertEqual(p['skipped'], "Can't find this show in Plex")

    def test_summary(self):
        eps = season(1, 10, files=6)
        show = DynamicShow(series_id=1, mode='manual', start_season=1, start_episode=1)
        s = dynamic.status(show, eps, plex(eps, watched_up_to(1, 5)), set(), NOW)
        self.assertEqual(s, {'skipped': '', 'last_watched': 'S01E05', 'next': 'S01E06–E08', 'search': 'S01E07–E08',
                             'monitor': '', 'start': 'S01E01', 'mode': 'manual'})

    def test_span(self):
        self.assertEqual(dynamic.span([ep(1, 4)]), 'S01E04')
        self.assertEqual(dynamic.span([ep(1, 4), ep(1, 5), ep(1, 6)]), 'S01E04–E06')
        self.assertEqual(dynamic.span([ep(1, 9), ep(2, 1)]), 'S01E09–S02E01')
        self.assertEqual(dynamic.span([]), '')


def box(*watched, seasons=((1, 10), (2, 10))):
    """The Dynamic box's episode list; watched = ((season, episode, last_viewed), …)."""
    seen = {(s, e): t for s, e, t in watched}
    return [{'season': s, 'episode': e, 'title': '', 'id': f'{s:012d}{e:012d}',
             'watched': (s, e) in seen, 'last_viewed': seen.get((s, e))}
            for s, n in seasons for e in range(1, n + 1)]


class FromWhereIAmTests(SimpleTestCase):
    def latest(self, episodes):
        e = dynamic.latest_watched(episodes)
        return e and (e['season'], e['episode'])

    def test_the_most_recently_watched_not_the_furthest(self):
        """Finished season 2 last year, rewatched S01E03 last week: carry on from S01E04."""
        eps = box(*[(2, e, 1000 + e) for e in range(1, 11)], (1, 3, 9000))
        self.assertEqual(self.latest(eps), (1, 3))
        self.assertEqual(dynamic.first_after(eps, (1, 3)), (1, 4))

    def test_a_season_marked_watched_at_once_counts_from_its_end(self):
        eps = box(*[(1, e, 5000) for e in range(1, 11)])
        self.assertEqual(self.latest(eps), (1, 10))
        self.assertEqual(dynamic.first_after(eps, (1, 10)), (2, 1))

    def test_without_dates_the_furthest(self):
        eps = box((1, 2, None), (1, 7, None))
        self.assertEqual(self.latest(eps), (1, 7))

    def test_nothing_watched(self):
        self.assertIsNone(dynamic.latest_watched(box()))

    def test_after_the_last_episode_there_is_no_start(self):
        eps = box((2, 10, 5))
        self.assertIsNone(dynamic.first_after(eps, (2, 10)))


class DescribeTests(SimpleTestCase):
    def result(self, **kw):
        return {'skipped': '', 'window': [], 'search': [], 'monitor': [], 'searched': [], **kw}

    def test_searching(self):
        e = [ep(1, 5), ep(1, 6)]
        self.assertEqual(dynamic.describe(self.result(window=e, search=e, searched=e)), 'Dynamic is on — searching for S01E05–E06')

    def test_searched_in_the_last_hour(self):
        e = [ep(1, 5)]
        self.assertEqual(dynamic.describe(self.result(window=e, search=e)), 'Dynamic is on — still looking for S01E05 (searched recently)')

    def test_not_aired_yet(self):
        e = [ep(1, 9, air=UNAIRED, monitored=True)]
        self.assertEqual(dynamic.describe(self.result(window=e)), 'Dynamic is on — S01E09 downloads when it airs')

    def test_already_here(self):
        e = [ep(1, 5, has_file=True)]
        self.assertEqual(dynamic.describe(self.result(window=e)), 'Dynamic is on — the next episodes are already here')


@LOCAL_CACHE
class SwitchOnTests(TestCase):
    def test_marks_unwatched_on_the_account_and_this_server(self):
        series = {'id': 7, 'title': 'Show'}
        states = {(1, 1): {'watched': True, 'rating_key': 'a'}, (1, 5): {'watched': True, 'rating_key': 'b'},
                  (1, 6): {'watched': False, 'rating_key': 'c'}}
        with mock.patch('apps.plex.account.mark_unwatched') as account, \
                mock.patch('apps.plex.watched.episode_states', return_value=states), \
                mock.patch('apps.plex.watched.set_watched') as server:
            show, created = dynamic.switch_on(7, 'Show', 'manual', (1, 5), True, ['x' * 24], series)
        account.assert_called_once_with(['x' * 24])
        server.assert_called_once_with(['b'], False)   # S01E05 on; S01E01 is before the start
        self.assertTrue(created)
        self.assertEqual((show.mode, show.start, show.mark), ('manual', (1, 5), None))

    def test_plex_down_changes_nothing(self):
        from apps.plex.watched import PlexUnavailable
        with mock.patch('apps.plex.account.mark_unwatched') as account, \
                mock.patch('apps.plex.watched.episode_states', return_value=None):
            with self.assertRaises(PlexUnavailable):
                dynamic.switch_on(7, 'Show', 'manual', (1, 5), True, ['x' * 24], {'id': 7})
        account.assert_not_called()
        self.assertFalse(DynamicShow.objects.exists())

    def test_plex_tv_not_answering_leaves_it_off(self):
        from apps.plex.account import AccountUnavailable
        with mock.patch('apps.plex.account.mark_unwatched', side_effect=AccountUnavailable('down')):
            with self.assertRaises(AccountUnavailable):
                dynamic.switch_on(7, 'Show', 'pilot', (1, 1), True, ['x' * 24])
        self.assertFalse(DynamicShow.objects.exists())

    def test_switching_on_again_starts_afresh(self):
        DynamicShow.objects.create(series_id=7, mode='manual', start_season=3, start_episode=1, mark_season=3, mark_episode=4)
        show, created = dynamic.switch_on(7, 'Show', 'pilot', (1, 1))
        self.assertFalse(created)
        self.assertEqual((show.mode, show.start, show.mark, show.initial), ('pilot', (1, 1), None, 1))


@LOCAL_CACHE
class SyncTests(TestCase):
    def setUp(self):
        cache.clear()
        self.show = DynamicShow.objects.create(series_id=7, title='Old name')
        self.episodes = season(1, 10, files=5)
        self.states = plex(self.episodes, watched_up_to(1, 4))
        self.api = mock.Mock()  # the Sonarr client
        self.api.series.return_value = {'id': 7, 'title': 'Show'}
        self.api.episodes.return_value = self.episodes
        self.api.queue_details.return_value = []
        for target, value in (('apps.arr.dynamic.sonarr', mock.Mock(return_value=self.api)),
                              ('apps.plex.watched.episode_states', mock.Mock(side_effect=lambda *a: self.states)),
                              ('apps.arr.dynamic.download_episodes', mock.Mock()),
                              ('apps.arr.dynamic.set_episodes_monitored', mock.Mock())):
            patcher = mock.patch(target, value)
            setattr(self, target.rsplit('.', 1)[1], patcher.start())
            self.addCleanup(patcher.stop)

    def test_searches_the_next_three(self):
        result = dynamic.sync(7)
        self.download_episodes.assert_called_once_with([106, 107])
        self.assertEqual(codes(result['searched']), ['S01E06', 'S01E07'])
        self.assertEqual(dynamic.describe(result), 'Dynamic is on — searching for S01E06–E07')

    def test_remembers_the_furthest_watched(self):
        dynamic.sync(7)
        self.assertEqual(DynamicShow.objects.get(series_id=7).mark, (1, 4))

    def test_searches_an_episode_at_most_hourly(self):
        dynamic.sync(7)
        dynamic.sync(7)
        self.download_episodes.assert_called_once()

    def test_an_episode_never_found_is_searched_less_and_less(self):
        waits = []
        real_add = cache.add

        def add(key, value, timeout=None):
            if key.startswith('dynamic_search_106'):
                waits.append(timeout)
                return True
            return real_add(key, value, timeout)
        with mock.patch.object(cache, 'add', side_effect=add):
            for _ in range(7):
                dynamic.sync(7)
        self.assertEqual(waits, [3600, 7200, 14400, 28800, 57600, 86400, 86400])

    def test_a_failed_search_is_tried_again_next_time(self):
        self.download_episodes.side_effect = ArrError('Sonarr did not respond in time')
        with self.assertRaises(ArrError):
            dynamic.sync(7)
        self.download_episodes.side_effect = None
        dynamic.sync(7)
        self.assertEqual(self.download_episodes.call_count, 2)

    def test_monitors_one_not_aired_yet(self):
        self.episodes[6]['airDateUtc'] = UNAIRED
        dynamic.sync(7)
        self.set_episodes_monitored.assert_called_once_with([107], True)
        self.download_episodes.assert_called_once_with([106])

    def test_never_deletes_or_unmonitors(self):
        self.states = plex(self.episodes, watched_up_to(1, 5))
        dynamic.sync(7)
        self.api.delete_episode_file.assert_not_called()
        for call in self.set_episodes_monitored.call_args_list:
            self.assertTrue(call.args[1])

    def test_does_nothing_when_plex_did_not_answer(self):
        self.states = None
        result = dynamic.sync(7)
        self.assertEqual(result['skipped'], "Plex didn't answer")
        self.download_episodes.assert_not_called()
        self.assertIsNone(DynamicShow.objects.get(series_id=7).mark)

    def test_a_show_that_is_not_dynamic(self):
        self.assertIsNone(dynamic.sync(8))
        self.api.series.assert_not_called()

    def test_one_sync_of_a_show_at_a_time(self):
        cache.add('dynamic_sync_7', 1)
        self.assertEqual(dynamic.sync(7), {'busy': True})
        self.download_episodes.assert_not_called()

    def test_waits_for_a_new_show_to_have_episodes(self):
        self.api.episodes.return_value = []
        self.assertEqual(dynamic.sync(7), {'no_episodes': True})

    def test_keeps_the_title_up_to_date(self):
        dynamic.sync(7)
        self.assertEqual(DynamicShow.objects.get(series_id=7).title, 'Show')

    def test_knows_which_downloads_are_the_windows(self):
        self.api.queue_details.return_value = [{'episodeId': 106, 'downloadId': 'ABC'},
                                               {'episodeId': 301, 'downloadId': 'NOT-IN-THE-WINDOW'}]
        self.assertEqual(dynamic.sync(7)['downloads'], ['ABC'])


class QueueTests(SimpleTestCase):
    """dynamic.to_the_top: Dynamic downloads first in qBittorrent's queue."""

    def setUp(self):
        self.torrents = []
        self.qbt = mock.Mock()
        self.qbt.torrents_info.side_effect = lambda torrent_hashes: [t for t in self.torrents if t.hash in torrent_hashes]
        patcher = mock.patch('apps.qbt.client.get_client', return_value=self.qbt)
        patcher.start()
        self.addCleanup(patcher.stop)

    def torrent(self, hash_, position, progress=0.2, state='queuedDL'):
        self.torrents.append(SimpleNamespace(hash=hash_, priority=position, progress=progress, state=state))

    def moved(self):
        return [c.kwargs['torrent_hashes'] for c in self.qbt.torrents_top_priority.call_args_list]

    def test_each_shows_next_episode_goes_first(self):
        for hash_, position in (('other', 1), ('a1', 2), ('a2', 3), ('b1', 4)):
            self.torrent(hash_, position)
        self.assertEqual(dynamic.to_the_top([['A1', 'A2'], ['B1']]), ['a1', 'b1', 'a2'])
        self.assertEqual(self.moved(), ['a2', 'b1', 'a1'])   # the last one moved ends up first

    def test_already_at_the_top_in_that_order(self):
        for hash_, position in (('a1', 1), ('b1', 2), ('a2', 3), ('other', 4)):
            self.torrent(hash_, position)
        self.assertEqual(dynamic.to_the_top([['a1', 'a2'], ['b1']]), [])
        self.qbt.torrents_top_priority.assert_not_called()

    def test_paused_and_finished_downloads_stay_where_they_are(self):
        self.torrent('a1', 3, state='stoppedDL')
        self.torrent('a2', 0, progress=1, state='uploading')
        self.torrent('a3', 5)
        self.assertEqual(dynamic.to_the_top([['a1', 'a2', 'a3']]), ['a3'])

    def test_a_pack_of_two_window_episodes_moves_once(self):
        self.torrent('pack', 4)
        dynamic.to_the_top([['PACK', 'PACK', 'gone-from-qbittorrent']])
        self.assertEqual(self.moved(), ['pack'])

    def test_nothing_downloading_leaves_qbittorrent_alone(self):
        self.assertEqual(dynamic.to_the_top([[], []]), [])
        self.qbt.torrents_info.assert_not_called()


@LOCAL_CACHE
class OutOfDateTests(TestCase):
    """Code that doesn't match the database leaves Dynamic shows alone."""
    RESTART = 'Daredevil needs restarting to finish an update'

    def setUp(self):
        cache.clear()
        self.show = DynamicShow.objects.create(series_id=7, title='Show', mode='existing', start_season=10)
        patcher = mock.patch('apps.arr.dynamic.sonarr')
        self.sonarr = patcher.start()
        self.addCleanup(patcher.stop)

    def update_the_database(self):
        """As newer code's migrate would, leaving this code behind it."""
        MigrationRecorder.Migration.objects.create(app='arr', name='9999_from_newer_code')

    def test_code_matching_the_database_carries_on(self):
        self.assertEqual(dynamic.out_of_date(), '')

    def test_older_code_than_the_database_does_nothing(self):
        self.update_the_database()
        result = dynamic.sync(7)
        self.assertEqual(result, {'skipped': self.RESTART})
        self.sonarr.assert_not_called()
        self.assertEqual(dynamic.describe(result), f'Dynamic is on, waiting: {self.RESTART}')

    def test_newer_code_than_the_database_does_nothing(self):
        MigrationRecorder.Migration.objects.filter(app='arr', name='0004_dynamicshow_start_and_mark').delete()
        self.assertEqual(dynamic.sync(7), {'skipped': "Daredevil's database hasn't been updated yet"})
        self.sonarr.assert_not_called()

    def test_the_show_page_says_why(self):
        self.update_the_database()
        dynamic.out_of_date()
        s = dynamic.status(self.show, season(10, 5), {}, set(), NOW)
        self.assertEqual(s['skipped'], self.RESTART)

    def test_the_minute_check_waits_until_the_worker_is_restarted(self):
        self.update_the_database()
        with mock.patch('apps.arr.services.is_configured', return_value=True), \
                mock.patch('apps.arr.dynamic.sync') as synced:
            tasks.sync_dynamic_shows()
            synced.assert_not_called()
            self.assertEqual(cache.get(dynamic.OUT_OF_DATE), self.RESTART)
            # Restarted on the new code, which knows every migration
            with mock.patch('apps.arr.dynamic.MIGRATIONS', dynamic.MIGRATIONS | {'9999_from_newer_code'}):
                tasks.sync_dynamic_shows()
        synced.assert_called_once_with(7)
        self.assertIsNone(cache.get(dynamic.OUT_OF_DATE))


@LOCAL_CACHE
class TaskTests(TestCase):
    def setUp(self):
        cache.clear()
        DynamicShow.objects.create(series_id=7, title='Gone')
        DynamicShow.objects.create(series_id=8, title='Here')
        patcher = mock.patch('apps.arr.services.is_configured', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, sync, series_ids):
        api = mock.Mock()
        api.series_list.return_value = [{'id': i} for i in series_ids]
        with mock.patch('apps.arr.dynamic.sync', side_effect=sync) as synced, \
                mock.patch('apps.arr.services.sonarr', return_value=api):
            tasks.sync_dynamic_shows()
        return synced

    def test_a_show_removed_from_sonarr_stops_being_dynamic(self):
        def sync(series_id):
            if series_id == 7:
                raise ArrError('Not found', status=404)
        synced = self.run_with(sync, [8])
        self.assertEqual(sorted(c.args[0] for c in synced.call_args_list), [7, 8])
        self.assertEqual(list(DynamicShow.objects.values_list('series_id', flat=True)), [8])

    def test_a_404_for_a_show_sonarr_still_lists_keeps_it(self):
        """The wrong app at Sonarr's address, or a proxy while Sonarr restarts."""
        self.run_with(mock.Mock(side_effect=ArrError('Not found', status=404)), [7, 8])
        self.assertEqual(DynamicShow.objects.count(), 2)

    def test_sonarr_not_answering_keeps_it_dynamic_and_stops_the_run(self):
        synced = self.run_with(mock.Mock(side_effect=ArrError('Could not reach Sonarr')), [])
        self.assertEqual(DynamicShow.objects.count(), 2)
        self.assertEqual(synced.call_count, 1)   # the second show isn't tried against a dead Sonarr

    def test_a_run_still_going_makes_the_next_skip(self):
        cache.add('dynamic_sync_all', 1)
        synced = self.run_with(mock.Mock(), [7, 8])
        synced.assert_not_called()

    def test_the_shows_downloads_go_to_the_top_of_the_queue(self):
        with mock.patch('apps.arr.dynamic.to_the_top') as top:
            self.run_with(lambda series_id: {'downloads': [f'hash{series_id}']}, [7, 8])
        top.assert_called_once_with([['hash7'], ['hash8']])

    def test_qbittorrent_not_answering_doesnt_stop_dynamic(self):
        with mock.patch('apps.arr.dynamic.to_the_top', side_effect=ConnectionError('refused')):
            synced = self.run_with(mock.Mock(return_value=None), [7, 8])
        self.assertEqual(synced.call_count, 2)
