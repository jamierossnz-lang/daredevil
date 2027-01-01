"""
What For You knows about a title, from TMDB: a slimmed copy of its details
(genres, keywords, people, network or studio, franchise, votes) and the first
page of its recommendations, kept a week. The full answer is 100–200 KB,
nearly all of it cast and crew, so only the slim copy is cached.

Taste and variety are both measured in "tokens" made from it — 'g:18' (a
genre), 'k:9840' (a keyword), 'p:66633' (a director / creator), 'a:17419' (a
lead actor), 'n:49' (a TV network), 's:41077' (a film studio), 'c:263' (a
franchise), 'l:ko' (language), 'd:1990' (decade), 't:tv' and 'pop:tail' (how
well known it is).
"""
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache

from apps.media_tracker.tmdb import _parse_date, tmdb

log = logging.getLogger('daredevil.discover.features')

PROFILE_TTL = 7 * 24 * 3600   # TMDB's terms allow up to six months
MAX_KEYWORDS = 20
LEAD_CAST = 3

# How well known a title is, by TMDB vote count: below the first number it's
# little-known ("tail"), from the second up it's a household name ("head").
# TV gets far fewer votes on TMDB than film.
BANDS = {'movie': (400, 4000), 'tv': (100, 1000)}
# A hidden gem is little-known, but rated well by enough people for that to mean something
GEM_MIN_VOTES = {'movie': 50, 'tv': 20}
GEM_MIN_RATING = 7.0
# A keyword, studio or network on more than this share of the titles in play
# ("sequel", "Paramount Pictures") says nothing about taste
COMMON_SHARE = 0.12

_RESULT_FIELDS = ('id', 'title', 'name', 'overview', 'poster_path', 'backdrop_path', 'release_date',
                  'first_air_date', 'genre_ids', 'vote_average', 'vote_count', 'original_language')


def band(media_type, vote_count):
    tail, head = BANDS[media_type]
    return 'tail' if (vote_count or 0) < tail else 'head' if vote_count >= head else 'mid'


def is_gem(media_type, vote_count, vote_average):
    return (band(media_type, vote_count) == 'tail' and (vote_count or 0) >= GEM_MIN_VOTES[media_type]
            and (vote_average or 0) >= GEM_MIN_RATING)


def _named(items, n):
    return [[i['id'], i.get('name', '')] for i in items[:n] if i.get('id')]


def slim(media_type, details):
    """The parts of a TMDB details answer (tmdb.get_details) For You uses."""
    is_movie = media_type == 'movie'
    credits = details.get('credits' if is_movie else 'aggregate_credits') or {}
    if is_movie:
        makers = [c for c in credits.get('crew', []) if c.get('job') == 'Director']
        studios = details.get('production_companies') or []
    else:
        makers = details.get('created_by') or []
        studios = details.get('networks') or []
    keywords = (details.get('keywords') or {}).get('keywords' if is_movie else 'results') or []
    released = _parse_date(details.get('release_date' if is_movie else 'first_air_date'))
    return {
        'title': details.get('title' if is_movie else 'name') or '',
        'year': released.year if released else None,
        'genres': [g['id'] for g in details.get('genres', [])],
        'keywords': _named(keywords, MAX_KEYWORDS),
        'makers': _named(makers, 2),
        'cast': _named(sorted(credits.get('cast', []), key=lambda c: c.get('order', 999)), LEAD_CAST),
        'studios': _named(studios, 2),
        'language': details.get('original_language') or '',
        'collection': (details.get('belongs_to_collection') or {}).get('id'),
        'vote_count': details.get('vote_count') or 0,
        'vote_average': details.get('vote_average') or 0,
        'recommendations': [{k: r[k] for k in _RESULT_FIELDS if k in r}
                            for r in (details.get('recommendations') or {}).get('results', [])],
    }


def title_profile(media_type, tmdb_id):
    """The slim profile of one title, or None if TMDB couldn't be asked (not
    cached, so the next build tries again)."""
    key = f'foryou_profile_{media_type}_{tmdb_id}'
    hit = cache.get(key)
    if hit is not None:
        return hit
    try:
        profile = slim(media_type, tmdb.get_details(media_type, tmdb_id))
    except Exception as e:
        log.warning('For You: %s %s — %s', media_type, tmdb_id, e)
        return None
    cache.set(key, profile, PROFILE_TTL)
    return profile


def profiles(keys):
    """{(media_type, tmdb_id): profile} for many titles at once; ones TMDB
    couldn't answer are left out."""
    keys = list(dict.fromkeys(keys))
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = pool.map(lambda k: title_profile(*k), keys)
    return {k: p for k, p in zip(keys, found) if p}


def tokens(media_type, profile):
    """The feature tokens of a title (see the module docstring)."""
    if not profile:
        return []
    out = [f'g:{g}' for g in profile['genres']]
    out += [f'k:{k}' for k, _ in profile['keywords']]
    out += [f'p:{p}' for p, _ in profile['makers']]
    out += [f'a:{a}' for a, _ in profile['cast']]
    out += [f'{"n" if media_type == "tv" else "s"}:{s}' for s, _ in profile['studios']]
    if profile['collection']:
        out.append(f'c:{profile["collection"]}')
    if profile['language']:
        out.append(f'l:{profile["language"]}')
    if profile['year']:
        out.append(f'd:{profile["year"] // 10 * 10}')
    out += [f't:{media_type}', f'pop:{band(media_type, profile["vote_count"])}']
    return list(dict.fromkeys(out))


def common_tokens(titles):
    """The keyword / studio / network tokens too widespread among `titles`
    [(media_type, profile)] to be worth searching on or naming in a reason."""
    counts, n = Counter(), 0
    for media_type, profile in titles:
        if profile:
            n += 1
            counts.update(t for t in tokens(media_type, profile) if t[:2] in ('k:', 's:', 'n:'))
    floor = max(5, COMMON_SHARE * n)
    return {t for t, count in counts.items() if count >= floor}


def names(media_type, profile):
    """{token: name} for the tokens worth putting into words."""
    if not profile:
        return {}
    out = {f'k:{k}': name for k, name in profile['keywords']}
    out.update({f'p:{p}': name for p, name in profile['makers']})
    out.update({f'a:{a}': name for a, name in profile['cast']})
    out.update({f'{"n" if media_type == "tv" else "s"}:{s}': name for s, name in profile['studios']})
    return out
