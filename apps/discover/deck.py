"""
Picking the For You deck from the scored candidates, one card at a time
(maximal marginal relevance — Carbonell & Goldstein): each next card is the
one with the best score after taking off how much it repeats a card already
in, so ten picks from one corner of your taste can't come out in a row.

On top of that, hard rules: one title per franchise, two per director /
creator, no more than two of one genre in any five cards in a row, a cap on
trending picks, and a steady share of lesser-known titles. The order the
cards are picked in is the order they're shown in.
"""
import math
from dataclasses import dataclass, field
from functools import cached_property

from . import features

RELEVANCE = 0.6       # MMR's λ: 1 is score alone, 0 is variety alone
POOL = 250            # best-scored candidates the deck is picked from
PER_CREATOR = 2
GENRE_RUN = 5         # in any GENRE_RUN cards in a row …
GENRE_MAX = 2         # … at most this many share a main genre
GEM_SHARE = 0.2       # at least this share of the deck is little-known


@dataclass
class Candidate:
    media_type: str
    tmdb_id: int
    result: dict              # the TMDB list result — what the card shows
    source: str               # DiscoverItem.Source
    source_title: str = ''    # trending: the TMDB list's name
    because: list = field(default_factory=list)
    rel: float = 0.0          # from the seeds pointing to it (tasks.rank_recommendations)
    score: float = 0.0        # what the deck is picked on: relevance plus taste
    profile: dict = None
    tokens: list = field(default_factory=list)
    reason: str = ''

    @property
    def key(self):
        return self.media_type, self.tmdb_id

    @property
    def vote_count(self):
        return (self.profile or {}).get('vote_count') or self.result.get('vote_count') or 0

    @property
    def gem(self):
        rating = (self.profile or {}).get('vote_average') or self.result.get('vote_average')
        return features.is_gem(self.media_type, self.vote_count, rating)

    @property
    def collection(self):
        return (self.profile or {}).get('collection')

    @property
    def genre(self):
        genres = (self.profile or {}).get('genres') or self.result.get('genre_ids') or []
        return genres[0] if genres else None

    @cached_property
    def facets(self):
        """(genres, keywords, makers, studios, cast) as sets of ids."""
        p = self.profile or {}
        return (set(p.get('genres') or self.result.get('genre_ids') or []),
                {k for k, _ in p.get('keywords', [])},
                {m for m, _ in p.get('makers', [])},
                {s for s, _ in p.get('studios', [])},
                {a for a, _ in p.get('cast', [])})


def _jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def similarity(a, b):
    """0…1: how much card b would repeat card a."""
    if a.collection and a.collection == b.collection:
        return 1.0
    (ga, ka, ma, sa, ca), (gb, kb, mb, sb, cb) = a.facets, b.facets
    return (0.35 * _jaccard(ga, gb) + 0.35 * _jaccard(ka, kb) + 0.15 * bool(ma & mb)
            + 0.15 * bool(sa & sb or len(ca & cb) >= 2))


def _allowed(c, chosen, trending, trending_cap):
    if c.collection and any(o.collection == c.collection for o in chosen):
        return False
    makers = c.facets[2]
    if makers and sum(1 for o in chosen if makers & o.facets[2]) >= PER_CREATOR:
        return False
    if c.source == 'anticipated' and trending >= trending_cap:
        return False
    recent = [o.genre for o in chosen[-(GENRE_RUN - 1):]]
    return c.genre is None or recent.count(c.genre) < GENRE_MAX


def pick(candidates, size, trending_cap=0):
    """The deck: up to `size` candidates, in the order they should be shown."""
    pool = sorted(candidates, key=lambda c: c.score, reverse=True)[:POOL]
    repeats = {id(c): 0.0 for c in pool}
    chosen, trending, gems = [], 0, 0
    while pool and len(chosen) < size:
        # Keep the little-known share topped up all the way down the deck
        need_gem = gems < math.floor((len(chosen) + 1) * GEM_SHARE)
        best = None
        for want_gem in ((True, False) if need_gem else (False,)):
            for c in pool:
                if want_gem and not c.gem or not _allowed(c, chosen, trending, trending_cap):
                    continue
                value = RELEVANCE * c.score - (1 - RELEVANCE) * repeats[id(c)]
                if best is None or value > best[0]:
                    best = (value, c)
            if best:
                break
        if best is None:
            if trending_cap < size:
                trending_cap = size   # rather a deck topped up with trending picks than a short one
                continue
            break   # nothing left that the rules allow
        c = best[1]
        pool.remove(c)
        chosen.append(c)
        trending += c.source == 'anticipated'
        gems += c.gem
        for o in pool:
            repeats[id(o)] = max(repeats[id(o)], similarity(o, c))
    return chosen


def follow(order, size, trending_cap=0):
    """
    Up to `size` cards in the order given (Claude's), keeping the hard rules:
    a card from a franchise or creator already used up is dropped, and one
    that would make a genre run waits until it fits.
    """
    chosen, waiting, trending = [], [], 0
    for c in order:
        waiting.append(c)
        placed = True
        while placed and len(chosen) < size:
            placed = False
            for w in waiting:
                if _allowed(w, chosen, trending, trending_cap):
                    waiting.remove(w)
                    chosen.append(w)
                    trending += w.source == 'anticipated'
                    placed = True
                    break
        if len(chosen) >= size:
            break
    return chosen
