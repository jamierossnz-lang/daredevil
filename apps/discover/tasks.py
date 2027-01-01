"""
The For You deck, rebuilt each night by rebuild_for_you (and by Rebuild now
on App Settings → For You). In order:

1. What you like (taste.py): Plex's watch history, your library and your
   swipes become weighted seeds, and a like / dislike tally for every genre,
   keyword, person, network …
2. Candidates:
   * TMDB's recommendations for each seed. Agreement between seeds you
     really liked counts; being on everyone's list (a blockbuster) doesn't —
     each seed's say grows only with the square root of its weight (Pinterest
     Pixie's multi-hit booster), and famous titles are damped by vote count.
   * Hidden gems: highly rated, lesser-known titles from TMDB's discover,
     searched by the people, keywords and networks you like most.
   * TMDB's trending / new / coming soon / popular lists, only where they
     fit your taste.
3. The deck (deck.py): picked one card at a time for score and variety, with
   one title per franchise and a share of lesser-known ones.
4. Optionally (claude.py) Claude re-picks and re-orders it from a shortlist
   and writes the reasons; the classical deck stands if that doesn't work out.

Titles you own, have watched in Plex or have swiped on are never suggested.
"""
import logging
import math
import random
import statistics
from datetime import date, timedelta

from celery import shared_task

from apps.media_tracker.tmdb import _parse_date, tmdb

from . import claude, deck, features, taste
from .deck import Candidate
from .genres import MOVIE_GENRES, TV_GENRES

log = logging.getLogger('daredevil.discover.tasks')

# TMDB's TV lists are dominated by daily shows — News, Reality, Soap, Talk
SKIP_TV_GENRES = {10763, 10764, 10766, 10767}
# Skip obscure titles (upcoming ones excepted — they can't have votes yet). TV gets fewer votes.
MIN_VOTES = {'movie': 20, 'tv': 10}
LIST_DEPTH = 20           # how far down each TMDB recommendation list to look
PROFILED = 200            # best recommendations per media type looked at in detail
TRENDING_SHARE = 0.15     # most of the deck trending picks may take
NEGATIVE = 0.75           # how much a seed you didn't like counts against what it recommends
POPULARITY = 0.3          # how hard famous titles are damped (vote count vs the pool's median)
QUALITY = 0.5             # each TMDB rating point above the pool's average multiplies the score by e^0.5
TASTE = 0.3               # how much the feature tallies move a card's score
# Hidden gems and trending picks have no seeds behind them. They start from a
# typical recommendation's score (times these), and taste does the rest.
GEM_BASE = 1.0
TRENDING_BASE = 0.5
SEARCH_EVIDENCE = 0.5     # how much net liking a person / keyword needs before it's searched on
FRANCHISE_OWNED = 0.5     # score kept by more of a franchise you already have — you know it's there


def _wanted(r, media_type):
    if media_type == 'tv' and SKIP_TV_GENRES & set(r.get('genre_ids') or []):
        return False
    return (r.get('vote_count') or 0) >= MIN_VOTES[media_type]


def _percentile(values, q):
    values = sorted(values)
    if not values:
        return 0
    return values[min(int(q * len(values)), len(values) - 1)]


class PoolStats:
    """Vote and rating figures of one media type's recommendation pool, for
    damping famous titles and weighing ratings by how many votes they rest on."""

    def __init__(self, results):
        votes = [r.get('vote_count') or 0 for r in results]
        rated = [r.get('vote_average') or 0 for r in results if r.get('vote_count')]
        self.median_votes = max(statistics.median(votes), 1) if votes else 1
        self.prior_votes = max(_percentile(votes, 0.4), 1)
        self.ceiling = _percentile(votes, 0.6)
        self.mean_rating = statistics.mean(rated) if rated else 6.5

    def damping(self, r):
        return (1 + (r.get('vote_count') or 0) / self.median_votes) ** -POPULARITY

    def quality(self, r):
        """How much its rating lifts (or sinks) a title — on an IMDb-style
        weighted rating, so a 9.0 from 30 votes is pulled most of the way back
        to the pool's average. Little-known only helps when it's also good."""
        v, m = r.get('vote_count') or 0, self.prior_votes
        weighted = (v * (r.get('vote_average') or 0) + m * self.mean_rating) / (v + m)
        return min(max(math.exp(QUALITY * (weighted - self.mean_rating)), 0.3), 3.0)


def rank_recommendations(media_type, seeds, profiles, excluded, min_matches):
    """
    [Candidate] of one media type from the seeds' TMDB recommendations, best
    first. `profiles` is {(media_type, tmdb_id): features profile} for the
    seeds; `excluded` is tmdb ids never to suggest.
    """
    support, against, results = {}, {}, {}
    for seed in seeds:
        profile = profiles.get(seed.key)
        if seed.media_type != media_type or not profile:
            continue
        title = seed.title or profile['title']
        for rank, r in enumerate(profile['recommendations'][:LIST_DEPTH]):
            cid = r.get('id')
            if not cid or cid in excluded or not _wanted(r, media_type):
                continue
            results.setdefault(cid, r)
            weight = seed.weight * (1 - rank / (2 * LIST_DEPTH))   # higher up the list counts for more
            if weight > 0:
                by_seed = support.setdefault(cid, {})
                by_seed[title] = max(weight, by_seed.get(title, 0))
            else:
                against[cid] = against.get(cid, 0) - weight

    pool = PoolStats([results[cid] for cid in support])
    ranked = []
    for cid, by_seed in support.items():
        if len(by_seed) < min_matches:
            continue
        r = results[cid]
        breadth = sum(math.sqrt(w) for w in by_seed.values()) ** 2
        rel = (breadth - NEGATIVE * against.get(cid, 0)) * pool.damping(r) * pool.quality(r)
        if rel > 0:
            ranked.append(Candidate(media_type, cid, r, 'recommendation',
                                    because=sorted(by_seed, key=by_seed.get, reverse=True), rel=rel))
    ranked.sort(key=lambda c: c.rel, reverse=True)
    return ranked


def discover_gems(media_type, stats, excluded, ceiling, common=()):
    """Highly rated, lesser-known titles (TMDB discover, capped below
    household-name vote counts) from the people, keywords, networks and
    languages you like most. `common` is tokens too widespread to search on."""
    floor = {'movie': 100, 'tv': 30}[media_type]
    ceiling = min(ceiling or features.BANDS[media_type][1], features.BANDS[media_type][1])
    base = {'vote_count.gte': floor, 'vote_count.lte': max(ceiling, floor * 5),
            'vote_average.gte': features.GEM_MIN_RATING, 'sort_by': 'vote_average.desc'}
    if media_type == 'tv':
        base['without_genres'] = '|'.join(map(str, SKIP_TV_GENRES))

    def top(kind, n):
        return stats.top(kind, n, skip=common, min_net=SEARCH_EVIDENCE)

    searches = []
    if keywords := top('k', 6):
        searches.append({'with_keywords': '|'.join(keywords)})
    if media_type == 'movie':
        for param, kind, n in (('with_crew', 'p', 4), ('with_cast', 'a', 4)):
            if ids := top(kind, n):
                searches.append({param: '|'.join(ids)})
    else:
        searches += [{'with_networks': n} for n in top('n', 2)]
    searches += [{'with_original_language': lang} for lang in top('l', 3) if lang != 'en']

    fetch = tmdb.discover_movie if media_type == 'movie' else tmdb.discover_tv
    found = {}
    for params in searches:
        try:
            results = fetch(**base, **params).get('results', [])
        except Exception as e:
            log.warning('For You: gem search %s %s — %s', media_type, params, e)
            continue
        for r in results:
            if r.get('id') and r['id'] not in excluded and r['id'] not in found and _wanted(r, media_type):
                found[r['id']] = Candidate(media_type, r['id'], r, 'gem')
    return list(found.values())


def _anticipated_lists(media_type):
    today = date.today()
    month_ago = (today - timedelta(days=30)).isoformat()
    if media_type == 'movie':
        return [
            ('Trending on TMDB', lambda: tmdb.trending('movie')),
            ('New Release', lambda: tmdb.discover_movie(**{
                'sort_by': 'popularity.desc', 'with_release_type': '4|5',  # digital | physical
                'release_date.gte': month_ago, 'release_date.lte': today.isoformat()})),
            ('Coming Soon', lambda: tmdb.movie_upcoming()),
            ('Popular on TMDB', lambda: tmdb.popular('movie')),
        ]
    return [
        ('Trending on TMDB', lambda: tmdb.trending('tv')),
        ('New Release', lambda: tmdb.discover_tv(**{
            'sort_by': 'popularity.desc', 'first_air_date.gte': month_ago, 'first_air_date.lte': today.isoformat()})),
        ('Coming Soon', lambda: tmdb.discover_tv(**{
            'sort_by': 'popularity.desc', 'first_air_date.gte': (today + timedelta(days=1)).isoformat()})),
        ('Popular on TMDB', lambda: tmdb.popular('tv')),
    ]


def anticipated(media_type, excluded):
    """TMDB's trending, new, coming soon and popular lists, taken from in
    turn so no one list crowds out the others."""
    today = date.today()
    queues = []
    for label, fetch in _anticipated_lists(media_type):
        try:
            results = fetch().get('results', [])
        except Exception as e:
            log.warning('For You: %s %s — %s', media_type, label, e)
            continue
        queue = []
        for r in results:
            if not r.get('id') or r['id'] in excluded:
                continue
            if label == 'Coming Soon':
                # TMDB's upcoming list includes re-releases of old films
                released = _parse_date(r.get('release_date') or r.get('first_air_date'))
                if released and released < today:
                    continue
                if media_type == 'tv' and SKIP_TV_GENRES & set(r.get('genre_ids') or []):
                    continue
            elif not _wanted(r, media_type):
                continue
            queue.append(Candidate(media_type, r['id'], r, 'anticipated', label))
        queues.append(queue)
    out, taken = [], set()
    while any(queues):
        for queue in queues:
            while queue:
                c = queue.pop(0)
                if c.tmdb_id not in taken:
                    taken.add(c.tmdb_id)
                    out.append(c)
                    break
    return out


def _seed_titles(seeds, profiles):
    """{token: title} — for each person / network / studio, the title you like
    most that has it, so a reason can say "From Vince Gilligan, who made
    Breaking Bad"."""
    out = {}
    for seed in sorted((s for s in seeds if s.weight >= 0.3), key=lambda s: s.weight, reverse=True):
        profile = profiles.get(seed.key)
        for token in features.names(seed.media_type, profile):
            if token[0] in 'pans' and token not in out:
                out[token] = seed.title or profile['title']
    return out


REASON = {
    'p': ('From {name}, who made {like}', 'From {name}'),
    'a': ('With {name}, from {like}', 'With {name}'),
    'n': ('On {name}, like {like}', 'On {name}'),
    's': ('From {name}, like {like}', 'From {name}'),
}


def reason(c, stats, seed_titles, common=()):
    """Why a card is here, from the features of it you like most (leaving
    out `common` ones — "From Paramount Pictures" says nothing)."""
    named = features.names(c.media_type, c.profile)
    liked = [t for t in stats.liked(c.tokens) if t not in common]
    title = c.result.get('title') or c.result.get('name')
    parts = []
    for token in liked:
        kind = token.split(':')[0]
        if kind in REASON and token in named:
            like = seed_titles.get(token)
            with_like, alone = REASON[kind]
            parts.append((with_like if like and like != title else alone).format(name=named[token], like=like))
            break
    if keywords := [named[t] for t in liked if t.startswith('k:') and t in named][:2]:
        parts.append(' · '.join(keywords))
    if not parts and c.gem:
        parts.append(f'Little-known: rated {c.result.get("vote_average", 0):.1f} from {c.vote_count:,} votes')
    return ' · '.join(parts)[:300]


def _card(c):
    """DiscoverItem fields for a picked Candidate (movies use title /
    release_date, shows name / first_air_date)."""
    r, is_movie = c.result, c.media_type == 'movie'
    lookup = MOVIE_GENRES if is_movie else TV_GENRES
    genre_ids = (c.profile or {}).get('genres') or r.get('genre_ids') or []
    return dict(
        title=r.get('title' if is_movie else 'name', ''),
        overview=r.get('overview', ''),
        poster_path=r.get('poster_path') or '',
        backdrop_path=r.get('backdrop_path') or '',
        release_date=_parse_date(r.get('release_date' if is_movie else 'first_air_date')),
        vote_average=r.get('vote_average', 0),
        vote_count=c.vote_count,
        genres=', '.join(lookup[g] for g in genre_ids if g in lookup),
        source=c.source,
        source_title=c.source_title or (c.because[0] if c.because else ''),
        because=c.because,
        reason=c.reason,
        features=c.tokens,
        score=round(c.score, 3),
    )


def _replace(cards):
    """Make `cards` the deck, in order. Returns how many old cards were dropped."""
    from .models import DiscoverDecision, DiscoverItem
    # Swiped on while the deck was being built
    swiped = set(DiscoverDecision.objects.values_list('media_type', 'tmdb_id'))
    keep = set()
    for position, c in enumerate(c for c in cards if c.key not in swiped):
        item, _ = DiscoverItem.objects.update_or_create(
            tmdb_id=c.tmdb_id, media_type=c.media_type, defaults={**_card(c), 'position': position})
        keep.add(item.pk)
    return DiscoverItem.objects.exclude(pk__in=keep).delete()[0]


def _detail(candidates):
    """Fill in each candidate's TMDB profile and feature tokens."""
    found = features.profiles([c.key for c in candidates])
    for c in candidates:
        c.profile = found.get(c.key)
        c.tokens = features.tokens(c.media_type, c.profile)


def _backfill_features(decisions, profiles):
    """Swipes from before cards carried their features get them once."""
    for d in decisions:
        if not d.features and (toks := features.tokens(d.media_type, profiles.get((d.media_type, d.tmdb_id)))):
            d.features = toks
            d.save(update_fields=['features'])


def build_deck(rng=None):
    from .models import DiscoverDecision, DiscoverSettings, WatchedTitle

    cfg = DiscoverSettings.get()
    media_types = cfg.media_types()
    rng = rng or random.Random()

    # 1. What you like
    in_plex = taste.refresh_watched()
    libraries = {m: taste.library(m) for m in media_types}
    seeds = taste.seeds(media_types, libraries)
    decisions = list(DiscoverDecision.objects.all())
    profiles = features.profiles([s.key for s in seeds]
                                 + [(d.media_type, d.tmdb_id) for d in decisions if not d.features])
    _backfill_features(decisions, profiles)
    stats = taste.feature_stats(profiles)

    seen = ({(w.media_type, w.tmdb_id) for w in WatchedTitle.objects.all() if w.seen}
            | {(d.media_type, d.tmdb_id) for d in decisions if d.direction == DiscoverDecision.Direction.SEEN})
    owned = {(m, i) for m, items in libraries.items() for i, _, _ in items}
    never = seen | owned | {(d.media_type, d.tmdb_id) for d in decisions}

    # 2. Candidates — first the seeds' recommendations, looked at in detail
    recs = []
    for media_type in media_types:
        excluded = {i for m, i in never if m == media_type}
        recs += rank_recommendations(media_type, seeds, profiles, excluded, cfg.min_matches)[:PROFILED]
    _detail(recs)
    # The best recommendation (near enough — the 95th percentile) scores 1
    scale = _percentile([c.rel for c in recs], 0.95) or 1
    for c in recs:
        c.rel /= scale
    typical = statistics.median([c.rel for c in recs]) if recs else 0.35
    common = features.common_tokens([(k[0], p) for k, p in profiles.items()] + [(c.media_type, c.profile) for c in recs])

    # … then hidden gems and trending picks
    others = []
    for media_type in media_types:
        ranked = [c for c in recs if c.media_type == media_type]
        pool = PoolStats([c.result for c in ranked])
        taken = {i for m, i in never if m == media_type} | {c.tmdb_id for c in ranked}
        gems = discover_gems(media_type, stats, taken, pool.ceiling, common)
        for c in gems:
            c.rel = GEM_BASE * typical * pool.quality(c.result)
        taken |= {c.tmdb_id for c in gems}
        trending = anticipated(media_type, taken) if cfg.include_trending else []
        for i, c in enumerate(trending):
            c.rel = TRENDING_BASE * typical * pool.quality(c.result) * (1 - i / (2 * len(trending)))
        others += gems + trending
    _detail(others)
    candidates = recs + others

    # More of a franchise you already own or have watched is no surprise
    known = {p['collection'] for k, p in profiles.items() if p.get('collection') and k in never}
    for c in candidates:
        if c.collection in known:
            c.rel *= FRANCHISE_OWNED
    if stats.events >= 10:
        # Once there's enough to go on, trending picks have to fit your taste
        candidates = [c for c in candidates if c.source != 'anticipated' or stats.affinity(c.tokens) > 0]
    tastes = {id(c): stats.affinity(c.tokens, rng) for c in candidates}
    spread = max((abs(a) for a in tastes.values()), default=0) or 1
    for c in candidates:
        c.score = c.rel + TASTE * tastes[id(c)] / spread

    # 3. The deck
    trending_cap = math.floor(cfg.deck_size * TRENDING_SHARE) if cfg.include_trending else 0
    cards = deck.pick(candidates, cfg.deck_size, trending_cap)
    ranker, note = 'classical', ''
    if cfg.claude_rerank:
        cards, ranker, note = claude.rerank(cards, candidates, seeds, profiles, stats, cfg.deck_size, trending_cap, rng)
    seed_titles = _seed_titles(seeds, profiles)
    for c in cards:
        c.reason = c.reason or reason(c, stats, seed_titles, common)
    dropped = _replace(cards)
    cfg.last_ranker = ranker
    cfg.save(update_fields=['last_ranker'])
    summary = _health(cards, seeds, in_plex, profiles, seen - owned, dropped)
    return f'{summary} · {note}' if note else summary


def _health(cards, seeds, in_plex, profiles, seen, dropped):
    """The task's result line — how the deck came out, to compare one build with the next."""
    movies = sum(1 for c in cards if c.media_type == 'movie')
    collections = [c.collection for c in cards if c.collection]
    pointed = {(s.media_type, r['id']) for s in seeds for r in (profiles.get(s.key) or {}).get('recommendations', [])}
    votes = statistics.median([c.vote_count for c in cards]) if cards else 0
    plex = (f'{sum(1 for s in seeds if s.source == "plex")} from Plex' if in_plex is not None
            else "Plex unreachable, last night's watch history used")
    return (f'{len(cards)} picks ({movies} movies, {len(cards) - movies} shows) from {len(seeds)} seeds ({plex}) · '
            f'median {votes:,.0f} votes · {sum(1 for c in cards if c.gem)} hidden gems · '
            f'{len({c.genre for c in cards if c.genre})} genres · '
            f'{len(collections) - len(set(collections))} franchise repeats · '
            f'{len(pointed & seen)} already seen left out · {dropped} older cards dropped')


@shared_task(name='rebuild_for_you')
def rebuild_for_you():
    return build_deck()
