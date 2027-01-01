"""
apps.discover.tasks — scoring the seeds' recommendations and building the
whole deck. TMDB, Plex and Sonarr/Radarr are mocked.

    python manage.py test apps.discover
"""
import random
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.discover import tasks
from apps.discover.models import DiscoverDecision, DiscoverItem, DiscoverSettings, WatchedTitle
from apps.discover.taste import Seed


def result(tmdb_id, votes=1000, rating=7.0, genres=(18,), title=None):
    return {'id': tmdb_id, 'name': title or f'Show {tmdb_id}', 'vote_count': votes, 'vote_average': rating,
            'genre_ids': list(genres), 'first_air_date': '2015-01-01', 'overview': ''}


def profile(recs=(), genres=(18,), keywords=(), makers=(), studios=(), collection=None, votes=1000, title='Seed'):
    return {'title': title, 'year': 2015, 'genres': list(genres), 'keywords': [[k, f'kw{k}'] for k in keywords],
            'makers': [[m, f'Maker {m}'] for m in makers], 'cast': [], 'studios': [[s, f'Net {s}'] for s in studios],
            'language': 'en', 'collection': collection, 'vote_count': votes, 'vote_average': 7.0,
            'recommendations': list(recs)}


class RankTests(SimpleTestCase):
    def rank(self, seeds, profiles, excluded=(), min_matches=1):
        return tasks.rank_recommendations('tv', seeds, profiles, set(excluded), min_matches)

    def test_a_hub_on_weak_seeds_loses_to_a_lesser_known_title_on_strong_ones(self):
        hub, gem = result(1, votes=30000, rating=7.5), result(2, votes=900, rating=7.8)
        filler = [result(100 + i, votes=1500) for i in range(10)]
        seeds = [Seed('tv', 10 + i, f'Weak {i}', 0.2, 'library') for i in range(6)]
        seeds += [Seed('tv', 20 + i, f'Loved {i}', 2.0, 'plex') for i in range(2)]
        profiles = {s.key: profile([hub] + filler) for s in seeds[:6]}
        profiles.update({s.key: profile([gem] + filler) for s in seeds[6:]})
        ranked = [c.tmdb_id for c in self.rank(seeds, profiles)]
        self.assertLess(ranked.index(2), ranked.index(1))

    def test_more_strong_seeds_still_count_for_more(self):
        a, b = result(1), result(2)
        seeds = [Seed('tv', 10 + i, f'S{i}', 1.0, 'plex') for i in range(3)]
        profiles = {seeds[0].key: profile([a, b]), seeds[1].key: profile([a]), seeds[2].key: profile([a])}
        self.assertEqual(self.rank(seeds, profiles)[0].tmdb_id, 1)

    def test_a_seed_you_didnt_like_counts_against_what_it_recommends(self):
        a, b = result(1), result(2)
        seeds = [Seed('tv', 10, 'Liked', 1.0, 'plex'), Seed('tv', 11, 'Hated', -2.0, 'seen')]
        profiles = {seeds[0].key: profile([a, b]), seeds[1].key: profile([a])}
        self.assertEqual([c.tmdb_id for c in self.rank(seeds, profiles)], [2])

    def test_how_specific_and_never_suggest(self):
        a, b = result(1), result(2)
        seeds = [Seed('tv', 10, 'One', 1.0, 'plex'), Seed('tv', 11, 'Two', 1.0, 'plex')]
        profiles = {seeds[0].key: profile([a, b]), seeds[1].key: profile([a])}
        ranked = self.rank(seeds, profiles, min_matches=2)
        self.assertEqual([(c.tmdb_id, sorted(c.because)) for c in ranked], [(1, ['One', 'Two'])])
        self.assertEqual(self.rank(seeds, profiles, excluded={1}, min_matches=2), [])

    def test_a_high_rating_on_few_votes_is_taken_with_a_pinch_of_salt(self):
        thin, solid = result(1, votes=25, rating=9.5), result(2, votes=2000, rating=8.0)
        pool = tasks.PoolStats([thin, solid] + [result(100 + i, votes=800, rating=7.0) for i in range(10)])
        self.assertLess(pool.quality(thin), pool.quality(solid))

    def test_a_well_rated_known_title_beats_a_poorly_rated_obscure_one(self):
        pool = tasks.PoolStats([result(100 + i, votes=300, rating=6.9) for i in range(10)])
        good, poor = result(1, votes=4600, rating=8.5), result(2, votes=124, rating=6.0)
        self.assertGreater(pool.damping(good) * pool.quality(good), pool.damping(poor) * pool.quality(poor))

    def test_famous_titles_are_damped(self):
        pool = tasks.PoolStats([result(i, votes=1000) for i in range(10)])
        self.assertLess(pool.damping(result(1, votes=40000)), 0.5 * pool.damping(result(2, votes=500)))


class CommonAndGemSearchTests(SimpleTestCase):
    def test_widespread_keywords_and_studios_are_common(self):
        titles = [('movie', profile(keywords=(1, 100 + i), studios=(4,))) for i in range(20)]
        common = tasks.features.common_tokens(titles)
        self.assertEqual(common, {'k:1', 's:4'})

    @mock.patch('apps.discover.tasks.tmdb')
    def test_gem_searches_need_evidence_and_skip_common_tokens(self, tmdb):
        from apps.discover.taste import FeatureStats
        stats = FeatureStats()
        for _ in range(3):
            stats.add(['k:1', 'k:2', 'p:9'], like=1.0)
        stats.add(['k:3', 'k:4', 'k:5', 'k:6'], like=1.0)   # one title's worth — not enough
        tmdb.discover_movie.return_value = {'results': []}
        tasks.discover_gems('movie', stats, set(), ceiling=50000, common={'k:2'})
        calls = [c.kwargs for c in tmdb.discover_movie.call_args_list]
        self.assertEqual([c.get('with_keywords') for c in calls if 'with_keywords' in c], ['1'])
        self.assertEqual([c.get('with_crew') for c in calls if 'with_crew' in c], ['9'])
        self.assertTrue(all(c['vote_count.lte'] <= tasks.features.BANDS['movie'][1] for c in calls))


class ReasonTests(SimpleTestCase):
    def test_names_the_person_and_the_title_you_like_of_theirs(self):
        from apps.discover.deck import Candidate
        from apps.discover.taste import FeatureStats
        stats = FeatureStats()
        for _ in range(3):
            stats.add(['p:7', 'k:5', 'k:6'], like=1.0)
        stats.add(['k:99'], dislike=1.0)
        c = Candidate('tv', 1, result(1), 'recommendation', profile=profile(keywords=(5, 6), makers=(7,)))
        c.tokens = tasks.features.tokens('tv', c.profile)
        self.assertEqual(tasks.reason(c, stats, {'p:7': 'Breaking Bad'}),
                         'From Maker 7, who made Breaking Bad · kw5 · kw6')


@mock.patch('apps.discover.tasks.tmdb')
@mock.patch('apps.discover.taste.refresh_watched', return_value=3)
class BuildDeckTests(TestCase):
    def setUp(self):
        DiscoverSettings.objects.create(pk=1, deck_size=10, include_movies=False, min_matches=1)
        self.recs = [result(200 + i, votes=500 + 50 * i, genres=(18 + i % 4,)) for i in range(30)]
        self.profiles = {('tv', 1): profile(self.recs, title='Loved Show')}
        for r in self.recs:
            self.profiles[('tv', r['id'])] = profile(genres=r['genre_ids'], votes=r['vote_count'])
        patch = mock.patch('apps.discover.features.title_profile', side_effect=lambda m, i: self.profiles.get((m, i)))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch('apps.discover.taste.library', return_value=[(1, 'Loved Show', timezone.now())])
        patch.start()
        self.addCleanup(patch.stop)

    def build(self, tmdb):
        tmdb.discover_tv.return_value = tmdb.trending.return_value = tmdb.popular.return_value = {'results': []}
        return tasks.build_deck(random.Random(1))

    def test_builds_an_ordered_deck_and_reports_how_it_came_out(self, _refresh, tmdb):
        summary = self.build(tmdb)
        deck = list(DiscoverItem.objects.order_by('position'))
        self.assertEqual(len(deck), 10)
        self.assertEqual([i.position for i in deck], list(range(10)))
        self.assertTrue(all(i.because == ['Loved Show'] and i.features for i in deck))
        self.assertIn('10 picks (0 movies, 10 shows) from 1 seeds (0 from Plex)', summary)
        self.assertIn('0 franchise repeats', summary)

    def test_never_suggests_what_was_watched_even_after_it_left_plex(self, _refresh, tmdb):
        WatchedTitle.objects.create(media_type='tv', tmdb_id=200, plays=5, total=5)
        DiscoverDecision.objects.create(media_type='tv', tmdb_id=201, direction='seen', rating=0)
        summary = self.build(tmdb)
        ids = set(DiscoverItem.objects.values_list('tmdb_id', flat=True))
        self.assertFalse({200, 201} & ids)
        self.assertIn('2 already seen left out', summary)

    def test_a_rebuild_replaces_the_deck(self, _refresh, tmdb):
        DiscoverItem.objects.create(tmdb_id=999, media_type='tv', title='Stale', source='recommendation')
        self.assertIn('1 older cards dropped', self.build(tmdb))
        self.assertFalse(DiscoverItem.objects.filter(tmdb_id=999).exists())

    def test_old_swipes_get_their_features_once(self, _refresh, tmdb):
        d = DiscoverDecision.objects.create(media_type='tv', tmdb_id=205, direction='left')
        self.build(tmdb)
        d.refresh_from_db()
        self.assertIn('g:19', d.features)

    def test_more_of_a_franchise_you_have_scores_lower(self, _refresh, tmdb):
        self.profiles[('tv', 1)]['collection'] = 55
        self.profiles[('tv', 200)]['collection'] = 55
        DiscoverSettings.objects.filter(pk=1).update(deck_size=30)
        self.build(tmdb)
        positions = dict(DiscoverItem.objects.values_list('tmdb_id', 'position'))
        self.assertGreater(positions[200], positions[201])

    def test_without_plex_last_nights_history_is_used(self, refresh, tmdb):
        refresh.return_value = None
        self.assertIn("Plex unreachable, last night's watch history used", self.build(tmdb))
