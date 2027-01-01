"""
apps.discover.claude — Claude re-picking the deck, and everything that has
to keep the classical deck standing when that doesn't work out. The Claude
API is mocked; nothing is sent.

    python manage.py test apps.discover
"""
import json
import random
import re
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx2
from django.test import TestCase

from apps.discover import claude
from apps.discover.deck import Candidate
from apps.discover.taste import FeatureStats, Seed


def card(tmdb_id, genre=18, collection=None, because=('Loved',)):
    profile = {'title': f'T{tmdb_id}', 'year': 2015, 'genres': [genre], 'keywords': [], 'makers': [], 'cast': [],
               'studios': [], 'collection': collection, 'vote_count': 900, 'language': 'en'}
    result = {'id': tmdb_id, 'name': f'T{tmdb_id}', 'vote_count': 900, 'vote_average': 7.5,
              'first_air_date': '2015-01-01', 'genre_ids': [genre], 'overview': 'A show.'}
    return Candidate('tv', tmdb_id, result, 'recommendation', because=list(because), profile=profile,
                     score=1 - tmdb_id / 100, reason='template')


def response(picks, stop_reason='end_turn'):
    return SimpleNamespace(stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=12000, output_tokens=3000),
                           content=[SimpleNamespace(type='text', text=json.dumps({'picks': picks}))])


def status_error(cls, code):
    request = httpx2.Request('POST', 'https://api.anthropic.com/v1/messages')
    return cls('nope', response=httpx2.Response(code, request=request), body=None)


@mock.patch('apps.discover.claude.env_file.setting', return_value='sk-test')
class RerankTests(TestCase):
    def setUp(self):
        self.cards = [card(i, genre=18 + i % 4) for i in range(1, 9)]
        self.extra = [card(i, genre=30 + i) for i in range(20, 26)]
        self.seeds = [Seed('tv', 500, 'Loved', 2.0, 'plex')]
        self.profiles = {('tv', 500): {'title': 'Loved', 'year': 2010, 'vote_count': 2000}}
        patcher = mock.patch('anthropic.Anthropic')
        self.client = patcher.start().return_value
        self.addCleanup(patcher.stop)

    def rerank(self, size=8):
        return claude.rerank(self.cards, self.cards + self.extra, self.seeds, self.profiles, FeatureStats(),
                             size, 2, random.Random(3))

    @staticmethod
    def numbers(kwargs):
        """{tmdb_id: shortlist number} from the prompt that was sent."""
        prompt = kwargs['messages'][0]['content']
        return {int(m[2]): int(m[1]) for m in re.finditer(r'^#(\d+) · TV · T(\d+) ', prompt, re.M)}

    def answer(self, picks_by_tmdb_id, stop_reason='end_turn'):
        """Have the mocked Claude answer, picking by tmdb id (turned into the numbers it was shown)."""
        def create(**kwargs):
            nums = self.numbers(kwargs)
            return response([{'id': nums.get(i, 999), 'anchor': anchor, 'reason': reason}
                             for i, anchor, reason in picks_by_tmdb_id], stop_reason)
        self.client.beta.messages.create.side_effect = create

    def test_claudes_order_and_reasons_are_used(self, _key):
        picks = [(i, 'L1', f'Like Loved, reason {i}') for i in (25, 20, 3, 1, 2, 4, 5, 6)]
        self.answer(picks)
        deck, ranker, note = self.rerank()
        self.assertEqual([c.tmdb_id for c in deck], [25, 20, 3, 1, 2, 4, 5, 6])
        self.assertEqual(deck[0].reason, 'Like Loved, reason 25')
        self.assertEqual(ranker, 'claude')
        self.assertIn('12,000 in / 3,000 out tokens', note)

    def test_only_what_it_was_shown_and_each_once(self, _key):
        picks = [(1, 'L1', 'a'), (1, 'L1', 'again'), (999, 'L1', 'made up')] + [(i, 'L1', 'b') for i in range(2, 8)]
        self.answer(picks)
        deck, ranker, _ = self.rerank()
        ids = [c.tmdb_id for c in deck]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ranker, 'claude_partial')   # topped up with the classical deck's 8th card
        self.assertIn(8, ids)

    def test_a_reason_that_points_nowhere_keeps_the_template(self, _key):
        self.answer([(1, 'L7', 'Like something'), (2, 'none', 'A stretch: a comedy, but dark like Loved'),
                     (3, 'L1', 'An absolute masterpiece')] + [(i, 'L1', 'ok') for i in range(4, 9)])
        deck, _, _ = self.rerank()
        reasons = {c.tmdb_id: c.reason for c in deck}
        self.assertEqual(reasons[1], 'template')
        self.assertEqual(reasons[2], 'A stretch: a comedy, but dark like Loved')
        self.assertEqual(reasons[3], 'template')

    def test_the_deck_rules_still_hold(self, _key):
        self.cards[0].profile['collection'] = self.extra[0].profile['collection'] = 77
        self.answer([(1, 'L1', 'a'), (20, 'L1', 'same franchise')] + [(i, 'L1', 'b') for i in range(2, 9)])
        deck, _, _ = self.rerank()
        self.assertNotIn(20, [c.tmdb_id for c in deck])

    def test_too_few_usable_picks_keep_the_classical_deck(self, _key):
        self.answer([(1, 'L1', 'a'), (2, 'L1', 'b')])
        deck, ranker, note = self.rerank()
        self.assertIs(deck, self.cards)
        self.assertEqual(ranker, 'classical')
        self.assertIn('2 usable picks of 8', note)

    def test_a_refusal_keeps_the_classical_deck(self, _key):
        self.answer([], stop_reason='refusal')
        self.assertEqual(self.rerank()[1:], ('classical', 'Claude declined'))

    def test_api_errors_keep_the_classical_deck(self, _key):
        for error, note in ((status_error(anthropic.AuthenticationError, 401), 'Claude turned the API key down'),
                            (status_error(anthropic.RateLimitError, 429), 'Claude is rate-limiting this key'),
                            (status_error(anthropic.InternalServerError, 500), 'Claude answered 500'),
                            (anthropic.APIConnectionError(request=httpx2.Request('POST', 'https://x')),
                             "couldn't reach Claude")):
            self.client.beta.messages.create.side_effect = error
            deck, ranker, got = self.rerank()
            self.assertEqual((ranker, got), ('classical', note))
            self.assertIs(deck, self.cards)

    def test_no_key_means_no_call(self, key):
        key.return_value = ''
        self.assertEqual(self.rerank()[1:], ('classical', 'no Claude API key set'))
        self.client.beta.messages.create.assert_not_called()

    def test_what_is_sent(self, _key):
        self.answer([(i, 'L1', 'x') for i in range(1, 9)])
        self.rerank()
        kwargs = self.client.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs['model'], claude.MODEL)
        self.assertEqual(kwargs['fallbacks'], 'default')
        self.assertEqual(kwargs['output_config']['format']['schema'], claude.SCHEMA)
        prompt = kwargs['messages'][0]['content']
        self.assertIn('L1 Loved (TV, 2010) — in their library, not watched yet', prompt)
        self.assertIn('via L1', prompt)
        self.assertTrue(prompt.endswith('Pick 8.'))
        self.assertEqual(len([l for l in prompt.splitlines() if l.startswith('#')]), 14)   # deck + the rest, up to 100
