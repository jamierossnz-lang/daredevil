"""
apps.plex.watched (watched state from this Plex server), apps.plex.account
(the account's history on plex.tv) and the Plex webhook. Plex, plex.tv and
Celery are mocked; the cache is a local one, never the live Redis.

    python manage.py test apps.plex
"""
import json
import xml.etree.ElementTree as ET
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from apps.plex import account, watched
from apps.plex.models import PlexWebhook

LOCAL_CACHE = override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
SERIES = {'id': 7, 'title': 'The Office (US)', 'tvdbId': 73244, 'tmdbId': 2316}


def show(rating_key, *guids):
    return mock.Mock(ratingKey=rating_key, guids=[mock.Mock(id=g) for g in guids])


def leaves(show_key, *eps):
    """Plex's allLeaves XML; eps = (season, episode, views)."""
    root = ET.Element('MediaContainer')
    for s, e, views in eps:
        attrs = {'parentIndex': str(s), 'index': str(e), 'ratingKey': str(s * 1000 + e), 'grandparentRatingKey': str(show_key)}
        if views:
            attrs['viewCount'] = str(views)
        ET.SubElement(root, 'Video', attrs)
    return root


@LOCAL_CACHE
class EpisodeStatesTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.plex = mock.Mock(machineIdentifier='server-1')
        self.section = self.plex.library.section.return_value
        self.plex.query.side_effect = lambda path, **kw: leaves(path.split('/')[3], (1, 1, 2), (1, 2, 0))
        # plex.tv can't be asked unless a test says otherwise: Plex's getGuid is the fallback
        self.find = mock.Mock(side_effect=account.AccountUnavailable('no plex.tv in tests'))
        for target, value in (('apps.plex.watched.get_plex', mock.Mock(return_value=self.plex)),
                              ('apps.plex.watched.env_file.setting', mock.Mock(return_value='TV Shows')),
                              ('apps.plex.account.find_show', self.find)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_matches_the_show_by_its_ids_not_its_title(self):
        self.section.search.return_value = [show(11, 'tvdb://1'), show(55, 'tvdb://73244')]
        states = watched.episode_states(7, SERIES)
        self.plex.query.assert_called_once_with('/library/metadata/55/allLeaves', params=watched._LEAN, timeout=4)
        self.assertEqual(states, {(1, 1): {'watched': True, 'rating_key': '1001', 'last_viewed': None},
                                  (1, 2): {'watched': False, 'rating_key': '1002', 'last_viewed': None}})

    def test_titled_differently_found_through_the_plex_tv_match(self):
        """One local search by guid instead of Plex's online getGuid look-ups."""
        self.find.side_effect, self.find.return_value = None, 'c' * 24
        self.section.search.side_effect = lambda **kw: [show(55, 'tvdb://73244')] if kw.get('guid') else []
        watched.episode_states(7, SERIES)
        self.section.search.assert_called_with(guid=f'plex://show/{"c" * 24}')
        self.section.getGuid.assert_not_called()

    def test_not_in_plex_through_the_plex_tv_match(self):
        self.find.side_effect, self.find.return_value = None, 'c' * 24
        self.section.search.return_value = []
        self.assertEqual(watched.episode_states(7, SERIES), {})
        self.section.getGuid.assert_not_called()

    def test_titled_differently_in_plex(self):
        from plexapi.exceptions import NotFound
        self.section.search.return_value = []

        def get_guid(guid):
            if guid == 'tvdb://73244':
                return show(55, guid)
            raise NotFound(guid)
        self.section.getGuid.side_effect = get_guid
        watched.episode_states(7, SERIES)
        self.section.getGuid.assert_called_once_with('tvdb://73244')
        self.plex.query.assert_called_once_with('/library/metadata/55/allLeaves', params=watched._LEAN, timeout=4)

    def test_remembers_where_the_show_is(self):
        self.section.search.return_value = [show(55, 'tmdb://2316')]
        watched.episode_states(7, SERIES)
        series = mock.Mock(side_effect=AssertionError('the series is not needed once the key is known'))
        watched.episode_states(7, series)
        self.section.search.assert_called_once()
        self.assertEqual(self.plex.query.call_count, 2)

    def test_another_server_is_looked_up_again(self):
        self.section.search.return_value = [show(55, 'tmdb://2316')]
        watched.episode_states(7, SERIES)
        self.plex.machineIdentifier = 'server-2'
        watched.episode_states(7, SERIES)
        self.assertEqual(self.section.search.call_count, 2)

    def test_not_in_plex(self):
        """{} — and not looked for again for a few minutes."""
        from plexapi.exceptions import NotFound
        self.section.search.return_value = []
        self.section.getGuid.side_effect = NotFound('nope')
        self.assertEqual(watched.episode_states(7, SERIES), {})
        self.assertEqual(watched.episode_states(7, SERIES), {})
        self.section.search.assert_called_once()

    def test_a_timeout_is_not_remembered_as_not_in_plex(self):
        self.section.search.return_value = []
        self.section.getGuid.side_effect = TimeoutError('read timed out')
        self.assertIsNone(watched.episode_states(7, SERIES))
        cache.delete('plex_down')
        self.section.getGuid.side_effect = lambda guid: show(55, guid)
        self.assertIsNotNone(watched.episode_states(7, SERIES))

    def test_plex_down_is_remembered_for_a_minute(self):
        self.section.search.return_value = [show(55, 'tvdb://73244')]
        self.plex.query.side_effect = ConnectionError('refused')
        self.assertIsNone(watched.episode_states(7, SERIES))
        self.plex.query.reset_mock()
        self.assertIsNone(watched.episode_states(7, SERIES))
        self.plex.query.assert_not_called()

    def test_a_remembered_key_that_is_now_another_show_is_dropped(self):
        """Plex rebuilt: the old key points somewhere else."""
        cache.set('plex_show_server-1_7', '55')
        self.section.search.return_value = [show(56, 'tvdb://73244')]
        calls = []

        def query(path, **kw):
            calls.append(path)
            return leaves(99 if '/55/' in path else 56, (1, 1, 1))
        self.plex.query.side_effect = query
        states = watched.episode_states(7, SERIES)
        self.assertEqual(calls, ['/library/metadata/55/allLeaves', '/library/metadata/56/allLeaves'])
        self.assertEqual(states[(1, 1)]['watched'], True)

    def test_plex_failing_is_not_nothing_watched(self):
        self.section.search.side_effect = Exception('Connection refused')
        self.assertIsNone(watched.episode_states(7, SERIES))

    def test_plex_not_set_up(self):
        with mock.patch('apps.plex.watched.get_plex', return_value=None):
            self.assertIsNone(watched.episode_states(7, SERIES))

    def test_mark_watched_and_unwatched(self):
        self.plex.query.side_effect = None
        watched.set_watched(['1001'], True)
        watched.set_watched(['1002'], False)
        self.assertEqual([c.args[0] for c in self.plex.query.call_args_list], ['/:/scrobble', '/:/unscrobble'])
        self.assertEqual(self.plex.query.call_args.kwargs['params']['key'], '1002')


def response(status=200, body=None):
    r = mock.Mock(status_code=status)
    r.content = b'' if body is None else json.dumps(body).encode()
    r.json.return_value = body
    return r


@LOCAL_CACHE
class AccountTests(SimpleTestCase):
    SHOW = 'a' * 24

    def setUp(self):
        cache.clear()
        patcher = mock.patch('apps.plex.account.plex_credentials', return_value=('http://plex', 'token'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_find_show_by_id_through_discover(self):
        search = {'MediaContainer': {'SearchResults': [{'id': 'external', 'SearchResult': [
            {'Metadata': {'type': 'show', 'year': 2005, 'guid': f'plex://show/{"b" * 24}'}},
            {'Metadata': {'type': 'show', 'year': 2005, 'guid': f'plex://show/{self.SHOW}'}},
        ]}]}}
        items = {'b' * 24: [{'id': 'tvdb://1'}], self.SHOW: [{'id': 'tvdb://73244'}]}

        def get(url, **kw):
            if url.endswith('/library/search'):
                return response(body=search)
            return response(body={'MediaContainer': {'Metadata': [{'Guid': items[url.rsplit('/', 1)[-1]]}]}})
        with mock.patch('apps.plex.account.requests.get', side_effect=get) as calls:
            self.assertEqual(account.find_show({**SERIES, 'year': 2005}), self.SHOW)
            self.assertEqual(account.find_show({**SERIES, 'year': 2005}), self.SHOW)
        self.assertEqual(calls.call_count, 3)  # search + two items, then remembered

    def test_a_show_on_this_server_needs_no_search(self):
        with mock.patch('apps.plex.account.requests.get') as get:
            self.assertEqual(account.find_show(SERIES, f'plex://show/{self.SHOW}'), self.SHOW)
        get.assert_not_called()

    def test_history(self):
        seasons = {'MediaContainer': {'Metadata': [{'index': 0, 'ratingKey': 's0'}, {'index': 1, 'ratingKey': 's1', 'leafCount': 2}]}}
        eps = {'MediaContainer': {'Metadata': [
            {'index': 1, 'ratingKey': 'e' * 24, 'title': 'Pilot', 'viewCount': 1, 'lastViewedAt': 1700000000},
            {'index': 2, 'ratingKey': 'f' * 24, 'title': 'Two'},
        ]}}
        with mock.patch('apps.plex.account.requests.get', side_effect=lambda url, **kw: response(body=seasons if self.SHOW in url else eps)):
            h = account.history(self.SHOW)
        self.assertEqual(h['seasons'], [{'number': 1, 'count': 2}])   # specials left out
        self.assertEqual([(e['season'], e['episode'], e['watched'], e['last_viewed']) for e in h['episodes']],
                         [(1, 1, True, 1700000000), (1, 2, False, None)])

    def test_history_pages_at_most_300_and_is_remembered(self):
        """plex.tv's front refuses bigger pages (a 403 at 1000)."""
        sizes = []

        def get(url, params=None, **kw):
            sizes.append(params['X-Plex-Container-Size'])
            if self.SHOW in url:
                return response(body={'MediaContainer': {'totalSize': 1, 'Metadata': [{'index': 1, 'ratingKey': 's1', 'leafCount': 301}]}})
            start = params['X-Plex-Container-Start']
            page = [{'index': i, 'ratingKey': f'{i:024x}'} for i in range(start + 1, min(start + 300, 301) + 1)]
            return response(body={'MediaContainer': {'totalSize': 301, 'Metadata': page}})
        with mock.patch('apps.plex.account.requests.get', side_effect=get) as calls:
            h = account.history(self.SHOW)
            account.history(self.SHOW)
        self.assertEqual(len(h['episodes']), 301)
        self.assertTrue(all(size <= 300 for size in sizes))
        self.assertEqual(calls.call_count, 3)   # seasons, then episodes in two pages — once
        with mock.patch('apps.plex.account.requests.get', return_value=response()):
            account.mark_unwatched(['e' * 24])
        with mock.patch('apps.plex.account.requests.get', side_effect=get) as calls:
            account.history(self.SHOW)
        self.assertEqual(calls.call_count, 3)   # marking unwatched means a fresh read

    def test_mark_unwatched_only_sends_plex_ids(self):
        with mock.patch('apps.plex.account.requests.get', return_value=response()) as get:
            self.assertEqual(account.mark_unwatched(['e' * 24, '../../etc', 'f' * 24]), 2)
        self.assertEqual(sorted(c.kwargs['params']['key'] for c in get.call_args_list), ['e' * 24, 'f' * 24])

    def test_a_refused_token(self):
        with mock.patch('apps.plex.account.requests.get', return_value=response(401)):
            with self.assertRaises(account.AccountUnavailable):
                account.history(self.SHOW)


@LOCAL_CACHE
class WebhookTests(TestCase):
    """Plex can't log in, so its webhook is open — the secret in the URL is the check."""

    def setUp(self):
        self.secret = PlexWebhook.get().secret
        patcher = mock.patch('apps.arr.tasks.sync_dynamic_shows.apply_async')
        self.queued = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, secret, event, kind='episode', raw=None):
        payload = raw if raw is not None else json.dumps({'event': event, 'Metadata': {'type': kind}})
        return self.client.post(f'/plex/hook/{secret}/', {'payload': payload})

    def test_finishing_an_episode_moves_dynamic_shows_along(self):
        resp = self.post(self.secret, 'media.scrobble')
        self.assertEqual(resp.status_code, 200)
        self.queued.assert_called_once()

    def test_other_events_do_nothing(self):
        self.post(self.secret, 'media.play')
        self.post(self.secret, 'media.scrobble', kind='movie')
        self.queued.assert_not_called()

    def test_a_payload_that_is_not_an_object(self):
        self.assertEqual(self.post(self.secret, '', raw='[1, 2]').status_code, 400)
        self.queued.assert_not_called()

    def test_wrong_secret(self):
        resp = self.post('0' * 32, 'media.scrobble')
        self.assertEqual(resp.status_code, 403)
        self.queued.assert_not_called()

    def test_only_the_webhook_is_open(self):
        """The App Settings side (which shows the secret) still needs a login."""
        resp = self.client.get('/plex/settings/webhook/')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/accounts/login/', resp['Location'])
