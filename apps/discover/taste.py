"""
What you like, for the For You deck.

* refresh_watched copies what Plex knows — plays, star ratings, how far into
  a show you got — into WatchedTitle each night.
* seeds() turns that, your library and your swipes into weighted seeds: the
  titles whose TMDB recommendations are worth following, and how much. A show
  you finished and rated counts for far more than one downloaded and never
  played, and a pilot you gave up on counts against what it points to.
* FeatureStats keeps a like / dislike tally for every genre, keyword, person,
  network … (features.tokens) and scores a candidate on them.

The weights follow Hu, Koren & Volinsky (2008) — how much you liked it, times
how sure we are (grows with the hours watched), times how recently — with
the thresholds the Jellyfin local-recommendations plugin uses for "gave up".
"""
import logging
import math
from collections import defaultdict
from dataclasses import dataclass

from django.utils import timezone

from config import env_file

log = logging.getLogger('daredevil.discover.taste')

HALF_LIFE_DAYS = 365          # how fast watch history fades
SWIPE_HALF_LIFE_DAYS = 120    # swipes fade faster — taste moves on
COLD_START = 15               # fewer liked watches than this: lean on the library
LIBRARY_WEIGHT = 0.2          # a title you added but haven't watched (yet)

# Seen-it ratings on the deck: Loved it / It was OK / Didn't like it
SEEN_PREFERENCE = {1: 1.0, 0: 0.5, -1: -1.0}


@dataclass
class Seed:
    media_type: str
    tmdb_id: int
    title: str
    weight: float   # how much its recommendations count; negative counts against them
    source: str     # 'plex', 'swipe', 'seen' or 'library'

    @property
    def key(self):
        return self.media_type, self.tmdb_id


# ── Plex → WatchedTitle ───────────────────────────────────────────────────────

def _aware(dt):
    """plexapi gives naive local times."""
    if dt is None or timezone.is_aware(dt):
        return dt
    return timezone.make_aware(dt)


def _facts(item, media_type):
    hours_each = (getattr(item, 'duration', 0) or 0) / 3_600_000
    if media_type == 'movie':
        plays, total = getattr(item, 'viewCount', 0) or 0, 1
        in_progress = not plays and bool(getattr(item, 'viewOffset', 0))
    else:
        plays, total = getattr(item, 'viewedLeafCount', 0) or 0, max(getattr(item, 'leafCount', 0) or 0, 1)
        in_progress = False
    return dict(
        title=item.title or '', plays=plays, total=total, rating=getattr(item, 'userRating', None),
        hours=round(plays * hours_each, 2), in_progress=in_progress,
        last_viewed_at=_aware(getattr(item, 'lastViewedAt', None)), added_at=_aware(getattr(item, 'addedAt', None)),
    )


def _tvdb_to_tmdb():
    from apps.arr.clients import ArrError
    from apps.arr.services import is_configured, sonarr
    if not is_configured('sonarr'):
        return {}
    try:
        return {str(s['tvdbId']): s['tmdbId'] for s in sonarr().series_list() if s.get('tvdbId') and s.get('tmdbId')}
    except ArrError:
        return {}


def _plex_tmdb_id(item, media_type, tvdb_map):
    from apps.plex.client import extract_tmdb_id
    tmdb_id = extract_tmdb_id(item)
    if not tmdb_id and media_type == 'tv':
        # Shows matched by an older agent may only carry a TheTVDB id
        for g in getattr(item, 'guids', None) or []:
            if g.id.startswith('tvdb://'):
                tmdb_id = tvdb_map().get(g.id.split('://')[-1])
    return int(tmdb_id) if str(tmdb_id or '').isdigit() else None


def refresh_watched():
    """
    Copy Plex's watch state into WatchedTitle. Only titles you've watched,
    started or rated get a row; a row already there is kept up to date even
    if you've since marked it unwatched. Returns how many titles have a row
    now, or None when Plex couldn't be asked — last night's copy stands.
    """
    from apps.plex.client import _listed, get_plex
    from .models import WatchedTitle

    plex = get_plex()
    if not plex:
        return None
    known = set(WatchedTitle.objects.values_list('media_type', 'tmdb_id'))
    tvdb = {}

    def tvdb_map():
        if 'map' not in tvdb:
            tvdb['map'] = _tvdb_to_tmdb()
        return tvdb['map']

    found = 0
    for media_type, section_key, libtype in (('movie', 'PLEX_MOVIE_SECTION', 'movie'), ('tv', 'PLEX_TV_SECTION', 'show')):
        name = env_file.setting(section_key)
        if not name:
            continue
        try:
            items = plex.library.section(name).search(libtype=libtype)
        except Exception as e:
            log.warning('For You: could not read Plex section %r — %s', name, e)
            continue
        for item in items:
            _listed(item)
            tmdb_id = _plex_tmdb_id(item, media_type, tvdb_map)
            if tmdb_id is None:
                continue
            facts = _facts(item, media_type)
            if (media_type, tmdb_id) in known or facts['plays'] or facts['in_progress'] or facts['rating'] is not None:
                WatchedTitle.objects.update_or_create(tmdb_id=tmdb_id, media_type=media_type, defaults=facts)
                found += 1
    return found


# ── Seeds ─────────────────────────────────────────────────────────────────────

def _days_since(now, dt):
    return (now - dt).total_seconds() / 86400 if dt else None


def _clip(x):
    return max(-1.0, min(1.0, x))


def watched_preference(w, now):
    """-1…+1: how much a WatchedTitle says you liked it. Your star rating
    decides when there is one; otherwise how much you watched, and whether
    you've stopped."""
    if w.rating is not None:
        return _clip((w.rating - 6) / 4)          # 5 stars +1, 3 stars 0, 1 star −1
    idle = _days_since(now, w.last_viewed_at or w.added_at)
    idle = 9999 if idle is None else idle
    if w.media_type == 'movie':
        if w.plays:
            return {1: 0.6, 2: 0.8}.get(w.plays, 1.0)   # watching it again says the most
        if w.in_progress:
            return -0.5 if idle > 30 else 0.3       # stopped part-way and never went back
        return 0.0
    done = w.plays / max(w.total, 1)
    if done >= 0.75:
        return 1.0
    if done >= 0.4:
        return 0.6
    if not w.plays:
        return 0.0
    if idle <= 60:
        return 0.3                                  # still watching — too early to judge
    if w.plays <= 2 and idle > 90:
        return -0.6                                 # tried the pilot, didn't go on
    if idle > 120:
        return -0.3                                 # drifted off
    return 0.1


def watched_weight(w, now):
    """Preference × confidence × recency (see the module docstring)."""
    preference = watched_preference(w, now)
    if not preference:
        return 0.0
    confidence = 2.0 if w.rating is not None else min(1 + math.log1p(w.hours / 10), 3.0)
    days = _days_since(now, w.last_viewed_at or w.added_at)
    floor = 0.3 if preference >= 0.8 else 0.1     # an all-time favourite never fades away
    recency = 0.5 if days is None else max(0.5 ** (days / HALF_LIFE_DAYS), floor)
    return preference * confidence * recency


def library(media_type):
    """[(tmdb_id, title, added)] for everything in Radarr (movies) / Sonarr (shows)."""
    from apps.arr.clients import ArrError
    from apps.arr.services import is_configured, parse_dt, radarr, sonarr

    kind = 'radarr' if media_type == 'movie' else 'sonarr'
    if not is_configured(kind):
        return []
    try:
        items = radarr().movies() if kind == 'radarr' else sonarr().series_list()
    except ArrError as e:
        log.warning('For You: could not read the %s library — %s', kind, e)
        return []
    return [(i['tmdbId'], i.get('title') or '', parse_dt(i.get('added'))) for i in items if i.get('tmdbId')]


def seeds(media_types, libraries=None, now=None):
    """
    [Seed] for the given media types. One per title, from the strongest kind
    of evidence there is for it: a star rating or Seen-it swipe, then what
    Plex says you watched, then a right swipe, then just being in the
    library. `libraries` is {media_type: library(media_type)} if already read.
    """
    from .models import DiscoverDecision, WatchedTitle

    now = now or timezone.now()
    libraries = libraries if libraries is not None else {m: library(m) for m in media_types}
    best = {}   # key → (rank, Seed)

    def offer(rank, seed):
        if abs(seed.weight) < 0.01:
            return
        held = best.get(seed.key)
        if held is None or rank > held[0] or (rank == held[0] and abs(seed.weight) > abs(held[1].weight)):
            best[seed.key] = (rank, seed)

    for w in WatchedTitle.objects.filter(media_type__in=media_types):
        weight = watched_weight(w, now)
        offer(3 if w.rating is not None else 2, Seed(w.media_type, w.tmdb_id, w.title, weight, 'plex'))

    for d in DiscoverDecision.objects.filter(media_type__in=media_types).exclude(direction=DiscoverDecision.Direction.LEFT):
        days = _days_since(now, d.decided_at) or 0
        recency = max(0.5 ** (days / HALF_LIFE_DAYS), 0.3)
        if d.direction == DiscoverDecision.Direction.SEEN:
            preference = SEEN_PREFERENCE.get(d.rating, 0.5)
            offer(3, Seed(d.media_type, d.tmdb_id, d.title, preference * 2.0 * recency, 'seen'))
        else:
            offer(1, Seed(d.media_type, d.tmdb_id, d.title, 0.5 * recency, 'swipe'))

    liked = sum(1 for rank, s in best.values() if s.source == 'plex' and s.weight > 0)
    for media_type in media_types:
        for tmdb_id, title, added in libraries.get(media_type, []):
            if liked < COLD_START:
                weight = LIBRARY_WEIGHT
            else:
                days = _days_since(now, added)
                weight = LIBRARY_WEIGHT * max(0.0, 1 - days / 365) if days is not None else 0.0
            offer(0, Seed(media_type, tmdb_id, title, weight, 'library'))

    return [seed for _, seed in best.values()]


# ── Feature tallies ───────────────────────────────────────────────────────────

# How much each kind of token says about taste (features.tokens)
TOKEN_WEIGHTS = {'p': 1.0, 'c': 1.0, 'k': 0.8, 'a': 0.6, 'n': 0.5, 's': 0.4,
                 'g': 0.5, 'l': 0.5, 'pop': 0.5, 't': 0.3, 'd': 0.3}
PRIOR = 4   # pseudo-swipes at your usual like rate, so one swipe can't make a feature


class FeatureStats:
    """
    A decayed like / dislike tally per token, read as a Beta distribution
    around your overall like rate. affinity() with a random generator takes a
    Thompson draw from each one: features with little evidence wobble from
    night to night, which keeps the deck exploring instead of freezing.
    """

    def __init__(self):
        self.likes = defaultdict(float)
        self.dislikes = defaultdict(float)
        self._liked = self._disliked = 0.0

    def add(self, toks, like=0.0, dislike=0.0, age_days=0.0, half_life=SWIPE_HALF_LIFE_DAYS):
        if not toks:
            return
        fade = 0.5 ** (max(age_days, 0) / half_life)
        self._liked += like * fade
        self._disliked += dislike * fade
        each = fade / math.sqrt(len(toks))   # a title with 30 keywords mustn't count 30 times
        for t in toks:
            if like:
                self.likes[t] += like * each
            if dislike:
                self.dislikes[t] += dislike * each

    @property
    def events(self):
        return self._liked + self._disliked

    @property
    def rate(self):
        """Your overall like rate, kept away from 0 and 1."""
        return min(max((self._liked + 1) / (self.events + 2), 0.1), 0.9)

    def _posterior(self, t):
        r = self.rate
        return PRIOR * r + self.likes.get(t, 0.0), PRIOR * (1 - r) + self.dislikes.get(t, 0.0)

    def mean(self, t):
        a, b = self._posterior(t)
        return a / (a + b)

    def known(self, t):
        return t in self.likes or t in self.dislikes

    def affinity(self, toks, rng=None):
        """
        How much you'd like a title with these tokens: the weighted average,
        over the tokens you've shown a feeling about, of how far above your
        usual like rate each sits. A draw when rng is given, else the mean.
        """
        if not toks:
            return 0.0
        r, total = self.rate, 0.0
        for t in toks:
            if not self.known(t):
                continue
            theta = rng.betavariate(*self._posterior(t)) if rng else self.mean(t)
            total += TOKEN_WEIGHTS.get(t.split(':')[0], 0.5) * (theta - r)
        return total / len(toks)

    def liked(self, toks):
        """The tokens you like, most telling first."""
        r = self.rate
        scored = [(TOKEN_WEIGHTS.get(t.split(':')[0], 0.5) * (self.mean(t) - r), t) for t in toks if self.known(t)]
        return [t for s, t in sorted(scored, key=lambda st: st[0], reverse=True) if s > 0]

    def top(self, kind, n, skip=(), min_net=0.0):
        """The ids of the n tokens of one kind ('p', 'k', 'n' …) with the most
        net liking (at least min_net), leaving out `skip` — what the
        hidden-gem searches are built from."""
        prefix = f'{kind}:'
        net = [(self.likes[t] - self.dislikes.get(t, 0.0), t) for t in self.likes
               if t.startswith(prefix) and t not in skip]
        return [t[len(prefix):] for score, t in sorted(net, key=lambda st: st[0], reverse=True)[:n]
                if score > max(min_net, 0)]


def feature_stats(profiles, now=None):
    """
    FeatureStats from your swipes and Plex history. `profiles` is
    {(media_type, tmdb_id): features profile} for whatever has been fetched;
    swipes carry their own tokens (snapshotted when you swiped).
    """
    from . import features
    from .models import DiscoverDecision, WatchedTitle

    now = now or timezone.now()
    stats = FeatureStats()
    Direction = DiscoverDecision.Direction
    for d in DiscoverDecision.objects.all():
        toks = d.features or features.tokens(d.media_type, profiles.get((d.media_type, d.tmdb_id)))
        age = _days_since(now, d.decided_at) or 0
        if d.direction == Direction.RIGHT:
            stats.add(toks, like=1.0, age_days=age)
        elif d.direction == Direction.SEEN:
            if d.rating == -1:
                stats.add(toks, dislike=1.0, age_days=age)
            else:
                stats.add(toks, like=1.5 if d.rating == 1 else 1.0, age_days=age)
        else:
            # A pass on something famous often just means "I know it already"
            stats.add(toks, dislike=0.15 if 'pop:head' in toks else 0.3, age_days=age)

    for w in WatchedTitle.objects.all():
        toks = features.tokens(w.media_type, profiles.get((w.media_type, w.tmdb_id)))
        if not toks:
            continue
        age = _days_since(now, w.last_viewed_at or w.added_at) or 0
        preference = watched_preference(w, now)
        if w.rating is not None and w.rating >= 8:
            stats.add(toks, like=1.5, age_days=age, half_life=HALF_LIFE_DAYS)
        elif w.rating is not None and w.rating <= 4:
            stats.add(toks, dislike=1.0, age_days=age, half_life=HALF_LIFE_DAYS)
        elif preference >= 0.6:
            stats.add(toks, like=1.0, age_days=age, half_life=HALF_LIFE_DAYS)
        elif preference < 0:
            stats.add(toks, dislike=0.5, age_days=age, half_life=HALF_LIFE_DAYS)
    return stats
