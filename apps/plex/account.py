"""
Watch history kept with the Plex account on plex.tv, not on one server.

Plex syncs what's been watched across every server on the account, and keeps
it after a file is deleted. plex.tv's metadata provider returns it episode by
episode — including episodes this server doesn't have. Dynamic reads it when
it's switched on, to find where you are in a show, and to clear later
episodes you want to watch again. It's asked then, never on a schedule.
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import requests
from django.core.cache import cache

from .client import plex_credentials

log = logging.getLogger('daredevil.plex')

DISCOVER = 'https://discover.provider.plex.tv'
METADATA = 'https://metadata.provider.plex.tv'
# plex.tv's ids: the 24 hex digits at the end of plex://show/… and plex://episode/…
_ID = re.compile(r'[0-9a-f]{24}')
_TIMEOUT = 10
_SHOW_KEY = 'plex_account_show_{}'
_SHOW_TTL = 7 * 24 * 3600
_MISSING_TTL = 3600
# plex.tv's front refuses bigger pages: 400 above 300, 403 from 1000
_PAGE = 300
# Reopening the Dynamic box shouldn't fetch the whole history again; marking
# episodes unwatched bumps the version, so the next read is fresh
_HISTORY_KEY = 'plex_account_history_{}_{}'
_HISTORY_VERSION = 'plex_account_history_version'
_HISTORY_TTL = 600


class AccountUnavailable(Exception):
    """plex.tv couldn't be asked: no token, it refused the token, or it didn't answer."""


def _get(url, params=None):
    _url, token = plex_credentials()
    if not token:
        raise AccountUnavailable('Plex is not connected — set it up in App Settings')
    try:
        r = requests.get(url, params=params, timeout=_TIMEOUT, headers={
            'Accept': 'application/json', 'X-Plex-Token': token,
            'X-Plex-Client-Identifier': 'daredevil', 'X-Plex-Product': 'Daredevil',
        })
    except requests.RequestException as e:
        raise AccountUnavailable(f"plex.tv didn't answer ({type(e).__name__})") from e
    if r.status_code == 401:
        raise AccountUnavailable('plex.tv turned the Plex token down')
    if r.status_code == 404:
        return {}
    if r.status_code >= 400:
        raise AccountUnavailable(f'plex.tv answered {r.status_code}')
    if not r.content:
        return {}
    return (r.json() or {}).get('MediaContainer') or {}


def _wanted(series):
    ids = set()
    if series.get('tvdbId'):
        ids.add(f'tvdb://{series["tvdbId"]}')
    if series.get('tmdbId'):
        ids.add(f'tmdb://{series["tmdbId"]}')
    if series.get('imdbId'):
        ids.add(f'imdb://{series["imdbId"]}')
    return ids


def find_show(series, local_guid=None):
    """plex.tv's id for a Sonarr series, or None if it can't be matched. The
    guid of the show on this server is used when there is one; otherwise a
    Discover search by title, confirmed on the TheTVDB / TMDB / IMDb ids."""
    if local_guid and local_guid.startswith('plex://show/'):
        return local_guid.rsplit('/', 1)[-1]
    wanted = _wanted(series)
    if not wanted:
        return None
    key = _SHOW_KEY.format(sorted(wanted)[0])
    cached = cache.get(key)
    if cached is not None:
        return cached or None
    data = _get(f'{DISCOVER}/library/search', {
        'query': series.get('title') or '', 'limit': 10, 'searchTypes': 'tv',
        'searchProviders': 'discover', 'includeMetadata': 1,
    })
    results = next((s.get('SearchResult', []) for s in data.get('SearchResults', []) if s.get('id') == 'external'), [])
    found = None
    for result in results[:6]:
        meta = result.get('Metadata') or {}
        show_id = (meta.get('guid') or '').rsplit('/', 1)[-1]
        if meta.get('type') != 'show' or not _ID.fullmatch(show_id):
            continue
        if series.get('year') and meta.get('year') and abs(int(meta['year']) - int(series['year'])) > 1:
            continue
        item = (_get(f'{METADATA}/library/metadata/{show_id}').get('Metadata') or [{}])[0]
        if {g.get('id') for g in item.get('Guid') or []} & wanted:
            found = show_id
            break
    cache.set(key, found or '', _SHOW_TTL if found else _MISSING_TTL)
    return found


def _children(rating_key):
    """Every child of a plex.tv item (seasons of a show, episodes of a season)
    with the account's watched state, a page at a time."""
    items, start = [], 0
    while True:
        data = _get(f'{METADATA}/library/metadata/{rating_key}/children', {
            'includeUserState': 1, 'X-Plex-Container-Start': start, 'X-Plex-Container-Size': _PAGE,
        })
        page = data.get('Metadata') or []
        items += page
        start += len(page)
        total = data.get('totalSize')
        if not page or (start >= int(total) if total is not None else len(page) < _PAGE):
            return items


def history(show_id):
    """
    The show's regular episodes with the account's watched state, in order:
    {'seasons': [{'number', 'count'}], 'episodes': [{'season', 'episode',
    'title', 'id', 'watched', 'last_viewed'}]} — last_viewed is a Unix time.
    """
    key = _HISTORY_KEY.format(cache.get(_HISTORY_VERSION, 0), show_id)
    cached = cache.get(key)
    if cached is not None:
        return cached
    seasons = [s for s in _children(show_id) if (s.get('index') or 0) > 0]
    with ThreadPoolExecutor(max_workers=6) as pool:
        per_season = list(pool.map(lambda season: _children(season['ratingKey']), seasons))
    out = []
    for season, eps in zip(seasons, per_season):
        for e in eps:
            if e.get('index') is None:
                continue
            out.append({
                'season': season['index'], 'episode': e['index'], 'title': e.get('title') or '',
                'id': e.get('ratingKey') or '', 'watched': bool(e.get('viewCount')),
                'last_viewed': e.get('lastViewedAt'),
            })
    out.sort(key=lambda e: (e['season'], e['episode']))
    result = {
        'seasons': [{'number': s['index'], 'count': s.get('leafCount') or 0} for s in seasons],
        'episodes': out,
    }
    cache.set(key, result, _HISTORY_TTL)
    return result


def mark_unwatched(ids):
    """Mark episodes unwatched on the account (every server follows). Returns how many."""
    ids = [i for i in ids if _ID.fullmatch(str(i))]

    def unscrobble(episode_id):
        _get(f'{METADATA}/actions/unscrobble', {'key': episode_id, 'identifier': 'com.plexapp.plugins.library'})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(unscrobble, ids))
    try:
        cache.incr(_HISTORY_VERSION)
    except ValueError:
        cache.set(_HISTORY_VERSION, 1, None)
    return len(ids)
