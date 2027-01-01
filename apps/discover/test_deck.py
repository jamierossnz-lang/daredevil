"""
apps.discover.deck — picking a varied deck from scored candidates.

    python manage.py test apps.discover
"""
from django.test import SimpleTestCase

from apps.discover import deck
from apps.discover.deck import Candidate


def card(tmdb_id, score, genre=18, keywords=(), makers=(), collection=None, votes=1000, source='recommendation',
         media_type='tv', rating=7.5):
    profile = {'genres': [genre], 'keywords': [[k, ''] for k in keywords], 'makers': [[m, ''] for m in makers],
               'studios': [], 'cast': [], 'collection': collection, 'vote_count': votes, 'vote_average': rating}
    return Candidate(media_type, tmdb_id, {'id': tmdb_id, 'vote_count': votes}, source, profile=profile, score=score)


def ids(cards):
    return [c.tmdb_id for c in cards]


class PickTests(SimpleTestCase):
    def test_a_near_copy_waits_behind_something_different(self):
        twin_a = card(1, 1.0, keywords=(1, 2, 3))
        twin_b = card(2, 0.95, keywords=(1, 2, 3))
        other = card(3, 0.8, genre=35, keywords=(9,))
        self.assertEqual(ids(deck.pick([twin_a, twin_b, other], 3)), [1, 3, 2])

    def test_one_title_per_franchise(self):
        cards = [card(1, 1.0, collection=7), card(2, 0.9, collection=7, genre=35), card(3, 0.5, genre=80)]
        self.assertEqual(ids(deck.pick(cards, 3)), [1, 3])

    def test_at_most_two_per_creator(self):
        cards = [card(i, 1.0 - i / 10, genre=18 + i, makers=(5,)) for i in range(4)]
        self.assertEqual(len(deck.pick(cards, 4)), 2)

    def test_no_long_run_of_one_genre(self):
        cards = [card(i, 1.0 - i / 100, genre=18, keywords=(i,)) for i in range(6)] + [card(99, 0.1, genre=35)]
        picked = deck.pick(cards, 4)
        self.assertEqual([c.genre for c in picked][:3], [18, 18, 35])

    def test_trending_is_capped(self):
        cards = [card(i, 1.0, genre=18 + i, source='anticipated') for i in range(5)]
        cards += [card(10 + i, 0.2, genre=30 + i) for i in range(8)]
        picked = deck.pick(cards, 10, trending_cap=2)
        self.assertEqual(sum(c.source == 'anticipated' for c in picked), 2)

    def test_trending_fills_in_when_nothing_else_is_left(self):
        cards = [card(i, 1.0, genre=18 + i, source='anticipated') for i in range(5)] + [card(10, 0.2, genre=40)]
        self.assertEqual(len(deck.pick(cards, 6, trending_cap=2)), 6)

    def test_lesser_known_titles_keep_their_share(self):
        famous = [card(i, 1.0, genre=18 + i % 5, keywords=(i,), votes=5000) for i in range(20)]
        gems = [card(100 + i, 0.1, genre=40 + i, keywords=(100 + i,), votes=60) for i in range(5)]
        picked = deck.pick(famous + gems, 10)
        self.assertEqual(sum(c.gem for c in picked), 2)
        self.assertTrue(picked[4].gem, 'the first gem comes by the fifth card, not at the end')

    def test_a_gem_is_little_known_and_well_rated(self):
        self.assertTrue(card(1, 1.0, votes=60).gem)
        self.assertFalse(card(2, 1.0, votes=0).gem, 'not out yet')
        self.assertFalse(card(3, 1.0, votes=60, rating=6.0).gem, 'little-known for a reason')
        self.assertFalse(card(4, 1.0, votes=5000).gem, 'famous')

    def test_stops_when_nothing_left_is_allowed(self):
        cards = [card(i, 1.0, collection=1) for i in range(5)]
        self.assertEqual(len(deck.pick(cards, 5)), 1)
