"""
apps.discover.taste — Plex watch history into WatchedTitle, seeds and their
weights, and the per-feature like / dislike tallies. Plex and Sonarr/Radarr
are mocked.

    python manage.py test apps.discover
"""
import random
from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.discover import taste
from apps.discover.models import DiscoverDecision, WatchedTitle

NOW = timezone.now()


def watched(media_type='tv', plays=0, total=1, rating=None, hours=0.0, in_progress=False, days_ago=10, **kw):
    return WatchedTitle(media_type=media_type, tmdb_id=kw.pop('tmdb_id', 1), title=kw.pop('title', 'X'), plays=plays,
                        total=total, rating=rating, hours=hours, in_progress=in_progress,
                        last_viewed_at=NOW - timedelta(days=days_ago), added_at=NOW - timedelta(days=400))


class PreferenceTests(SimpleTestCase):
    def test_a_star_rating_decides(self):
        self.assertEqual(taste.watched_preference(watched(rating=10.0, plays=1, total=50), NOW), 1.0)
        self.assertEqual(taste.watched_preference(watched(rating=2.0, plays=50, total=50), NOW), -1.0)
        self.assertEqual(taste.watched_preference(watched(rating=6.0), NOW), 0.0)

    def test_watching_a_movie_again_says_more_than_once(self):
        once, twice, often = (taste.watched_preference(watched('movie', plays=n), NOW) for n in (1, 2, 5))
        self.assertLess(once, twice)
        self.assertLess(twice, often)

    def test_a_movie_stopped_part_way_and_left_is_a_dislike(self):
        self.assertLess(taste.watched_preference(watched('movie', in_progress=True, days_ago=40), NOW), 0)
        self.assertGreater(taste.watched_preference(watched('movie', in_progress=True, days_ago=3), NOW), 0)

    def test_a_finished_show_is_a_strong_like(self):
        self.assertEqual(taste.watched_preference(watched(plays=40, total=50), NOW), 1.0)

    def test_an_abandoned_pilot_is_a_dislike(self):
        self.assertLess(taste.watched_preference(watched(plays=1, total=60, days_ago=100), NOW), 0)

    def test_a_show_still_being_watched_isnt_judged_yet(self):
        self.assertGreater(taste.watched_preference(watched(plays=2, total=60, days_ago=5), NOW), 0)

    def test_drifting_off_a_show_counts_a_little_against_it(self):
        drifted = taste.watched_preference(watched(plays=10, total=60, days_ago=200), NOW)
        pilot = taste.watched_preference(watched(plays=1, total=60, days_ago=200), NOW)
        self.assertLess(drifted, 0)
        self.assertLess(pilot, drifted)

    def test_a_show_marked_watched_by_hand_is_judged_from_when_it_was_added(self):
        w = watched(plays=1, total=60)
        w.last_viewed_at = None
        self.assertLess(taste.watched_preference(w, NOW), 0)   # added 400 days ago


class WeightTests(SimpleTestCase):
    def test_more_hours_more_confidence(self):
        short = taste.watched_weight(watched(plays=40, total=40, hours=5), NOW)
        long = taste.watched_weight(watched(plays=40, total=40, hours=80), NOW)
        self.assertGreater(long, short)

    def test_old_history_fades_but_a_favourite_never_vanishes(self):
        recent = taste.watched_weight(watched(plays=40, total=40, days_ago=10), NOW)
        old = taste.watched_weight(watched(plays=40, total=40, days_ago=3000), NOW)
        self.assertLess(old, recent)
        self.assertGreater(old, 0.25 * recent)


class SeedTests(TestCase):
    def library(self, *titles, days_ago=30):
        return {'movie': [], 'tv': [(tmdb_id, title, NOW - timedelta(days=days_ago)) for tmdb_id, title in titles]}

    def test_a_rated_favourite_outweighs_an_unplayed_title(self):
        WatchedTitle.objects.create(media_type='tv', tmdb_id=1, title='Loved', plays=50, total=50, rating=10.0,
                                    hours=40, last_viewed_at=NOW - timedelta(days=20))
        seeds = {s.title: s for s in taste.seeds(['tv'], self.library((1, 'Loved'), (2, 'Unplayed')), NOW)}
        self.assertEqual(seeds['Loved'].source, 'plex')
        self.assertGreater(seeds['Loved'].weight, 5 * seeds['Unplayed'].weight)

    def test_plex_history_beats_a_right_swipe(self):
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=3, title='Tried', direction='right')
        WatchedTitle.objects.create(media_type='tv', tmdb_id=3, title='Tried', plays=1, total=30,
                                    last_viewed_at=NOW - timedelta(days=150))
        [seed] = taste.seeds(['tv'], self.library(), NOW)
        self.assertEqual(seed.source, 'plex')
        self.assertLess(seed.weight, 0)

    def test_seen_it_counts_like_a_rating(self):
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=4, title='Hated', direction='seen', rating=-1)
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=5, title='Loved', direction='seen', rating=1)
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=6, title='Passed', direction='left')
        seeds = {s.title: s for s in taste.seeds(['tv'], self.library(), NOW)}
        self.assertLess(seeds['Hated'].weight, 0)
        self.assertGreater(seeds['Loved'].weight, 1)
        self.assertNotIn('Passed', seeds)

    def test_until_there_is_enough_history_the_whole_library_counts(self):
        [seed] = taste.seeds(['tv'], self.library((7, 'Old'), days_ago=900), NOW)
        self.assertEqual(seed.weight, taste.LIBRARY_WEIGHT)

    def test_with_enough_history_old_unplayed_titles_drop_out(self):
        for i in range(taste.COLD_START):
            WatchedTitle.objects.create(media_type='tv', tmdb_id=100 + i, plays=10, total=10,
                                        last_viewed_at=NOW - timedelta(days=5))
        titles = {s.title for s in taste.seeds(['tv'], self.library((7, 'Old'), days_ago=900), NOW)}
        self.assertNotIn('Old', titles)
        fresh = {s.title for s in taste.seeds(['tv'], self.library((8, 'New'), days_ago=10), NOW)}
        self.assertIn('New', fresh)


def plex_item(title, guids, **attrs):
    item = mock.Mock(title=title, guids=[mock.Mock(id=g) for g in guids], duration=3_600_000,
                     lastViewedAt=None, addedAt=None, userRating=None, viewCount=0, viewOffset=0,
                     viewedLeafCount=0, leafCount=0)
    for k, v in attrs.items():
        setattr(item, k, v)
    return item


class RefreshWatchedTests(TestCase):
    def setUp(self):
        self.plex = mock.Mock()
        self.movies, self.shows = [], []
        self.plex.library.section.side_effect = lambda name: mock.Mock(
            search=mock.Mock(return_value=self.movies if name == 'Movies' else self.shows))
        for target, value in (('apps.plex.client.get_plex', mock.Mock(return_value=self.plex)),
                              ('apps.discover.taste.env_file.setting', lambda key: {'PLEX_MOVIE_SECTION': 'Movies',
                                                                                     'PLEX_TV_SECTION': 'TV'}[key]),
                              ('apps.discover.taste._tvdb_to_tmdb', mock.Mock(return_value={'81189': 1396}))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_copies_what_was_watched_started_or_rated(self):
        self.movies[:] = [plex_item('Watched', ['tmdb://10'], viewCount=2),
                          plex_item('Started', ['tmdb://11'], viewOffset=60000),
                          plex_item('Rated', ['tmdb://12'], userRating=8.0),
                          plex_item('Untouched', ['tmdb://13'])]
        self.shows[:] = [plex_item('Show', ['tmdb://20'], viewedLeafCount=3, leafCount=10)]
        self.assertEqual(taste.refresh_watched(), 4)
        rows = {w.title: w for w in WatchedTitle.objects.all()}
        self.assertEqual(set(rows), {'Watched', 'Started', 'Rated', 'Show'})
        self.assertTrue(rows['Started'].in_progress)
        self.assertEqual((rows['Show'].plays, rows['Show'].total, rows['Show'].hours), (3, 10, 3.0))

    def test_a_title_deleted_from_plex_stays_seen(self):
        WatchedTitle.objects.create(media_type='movie', tmdb_id=30, title='Deleted', plays=1)
        taste.refresh_watched()
        self.assertTrue(WatchedTitle.objects.get(tmdb_id=30).seen)

    def test_marking_unwatched_in_plex_is_picked_up(self):
        WatchedTitle.objects.create(media_type='movie', tmdb_id=10, title='Watched', plays=1)
        self.movies[:] = [plex_item('Watched', ['tmdb://10'])]
        taste.refresh_watched()
        self.assertFalse(WatchedTitle.objects.get(tmdb_id=10).seen)

    def test_a_show_with_only_a_tvdb_id_is_matched_through_sonarr(self):
        self.shows[:] = [plex_item('Breaking Bad', ['tvdb://81189'], viewedLeafCount=62, leafCount=62)]
        taste.refresh_watched()
        self.assertEqual(WatchedTitle.objects.get().tmdb_id, 1396)

    def test_no_plex_leaves_last_nights_copy(self):
        WatchedTitle.objects.create(media_type='movie', tmdb_id=10, plays=1)
        with mock.patch('apps.plex.client.get_plex', return_value=None):
            self.assertIsNone(taste.refresh_watched())
        self.assertEqual(WatchedTitle.objects.count(), 1)


class FeatureStatsTests(SimpleTestCase):
    def stats(self):
        s = taste.FeatureStats()
        for _ in range(4):
            s.add(['g:80', 'k:1', 'p:9'], like=1.0)
        s.add(['g:35', 'k:2'], dislike=1.0)
        s.add(['g:35', 'k:3'], dislike=1.0)
        return s

    def test_liked_features_raise_affinity_and_disliked_ones_lower_it(self):
        s = self.stats()
        self.assertGreater(s.affinity(['g:80', 'p:9']), 0)
        self.assertLess(s.affinity(['g:35', 'k:2']), 0)

    def test_features_never_seen_say_nothing(self):
        self.assertEqual(self.stats().affinity(['g:99', 'k:42']), 0)

    def test_a_thompson_draw_varies_but_centres_on_the_mean(self):
        s = self.stats()
        rng = random.Random(7)
        draws = [s.affinity(['p:9'], rng) for _ in range(400)]
        self.assertGreater(len(set(draws)), 100)
        self.assertAlmostEqual(sum(draws) / len(draws), s.affinity(['p:9']), delta=0.03)

    def test_top_lists_what_you_like_most(self):
        self.assertEqual(self.stats().top('p', 3), ['9'])
        self.assertEqual(self.stats().top('k', 3), ['1'])

    def test_liked_puts_the_most_telling_first(self):
        self.assertEqual(self.stats().liked(['g:80', 'p:9', 'g:35']), ['p:9', 'g:80'])

    def test_old_feedback_counts_for_less(self):
        s = taste.FeatureStats()
        s.add(['k:1'], like=1.0, age_days=0)
        s.add(['k:2'], like=1.0, age_days=240)
        self.assertGreater(s.likes['k:1'], 3 * s.likes['k:2'])


class FeatureStatsFromHistoryTests(TestCase):
    def test_a_pass_on_something_famous_counts_half(self):
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=1, direction='left', features=['g:1', 'pop:head'])
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=2, direction='left', features=['g:2', 'pop:tail'])
        s = taste.feature_stats({}, NOW)
        self.assertAlmostEqual(s.dislikes['g:1'] * 2, s.dislikes['g:2'])

    def test_plex_history_feeds_the_tallies(self):
        WatchedTitle.objects.create(media_type='tv', tmdb_id=1, plays=10, total=10, last_viewed_at=NOW)
        profile = {'genres': [80], 'keywords': [[5, 'heist']], 'makers': [], 'cast': [], 'studios': [],
                   'collection': None, 'language': 'en', 'year': 2010, 'vote_count': 900}
        s = taste.feature_stats({('tv', 1): profile}, NOW)
        self.assertGreater(s.likes['k:5'], 0)
