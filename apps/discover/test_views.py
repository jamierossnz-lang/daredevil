"""
apps.discover.views — the deck as the swipe page gets it, and swiping.

    python manage.py test apps.discover
"""
import json

from django.test import RequestFactory, TestCase

from apps.discover import views
from apps.discover.models import DiscoverDecision, DiscoverItem


class SwipeTests(TestCase):
    def setUp(self):
        self.rf = RequestFactory()
        self.item = DiscoverItem.objects.create(tmdb_id=5, media_type='tv', title='Severance', source='gem',
                                                features=['g:18', 'pop:tail'], vote_count=60, vote_average=8.1, position=1,
                                                reason='From Dan Erickson')
        DiscoverItem.objects.create(tmdb_id=6, media_type='tv', title='First', source='recommendation', position=0)

    def post(self, view, body=None):
        request = self.rf.post('/', data=json.dumps(body or {}), content_type='application/json')
        return view(request, self.item.pk)

    def test_the_deck_comes_in_the_order_it_was_picked(self):
        items = json.loads(views.deck_data(self.rf.get('/')).content)['items']
        self.assertEqual([i['title'] for i in items], ['First', 'Severance'])
        self.assertEqual((items[1]['reason'], items[1]['is_gem']), ('From Dan Erickson', True))

    def test_seen_it_records_the_rating_title_and_features(self):
        self.assertEqual(self.post(views.swipe_seen, {'rating': -1}).status_code, 200)
        d = DiscoverDecision.objects.get()
        self.assertEqual((d.direction, d.rating, d.title, d.features), ('seen', -1, 'Severance', ['g:18', 'pop:tail']))
        self.assertFalse(DiscoverItem.objects.filter(pk=self.item.pk).exists())

    def test_seen_it_needs_a_known_rating(self):
        self.assertEqual(self.post(views.swipe_seen, {'rating': 5}).status_code, 400)
        self.assertFalse(DiscoverDecision.objects.exists())

    def test_a_pass_keeps_the_features_too(self):
        self.post(views.swipe_left)
        d = DiscoverDecision.objects.get()
        self.assertEqual((d.direction, d.rating, d.features), ('left', None, ['g:18', 'pop:tail']))
