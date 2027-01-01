"""
Watched / unwatched, per episode, for the shows Sonarr has.

Plex is the only record of what's been watched. Nothing is stored here, so
Plex and Daredevil can't drift apart: marking an episode in Daredevil writes
straight to Plex. It's the Plex account whose token is in App Settings — a
managed user's plays don't count. (apps.plex.account reads the same account's
history from plex.tv, including episodes this server doesn't have.)
"""
import logging

from django.core.cache import cache

from config import env_file

from .client import _listed, get_plex

log = logging.getLogger('daredevil.plex')

# Sonarr series id → the Plex show's ratingKey on this server. Finding it is a
# title search, and sometimes a lookup by id on top, so it's kept a day — and
# "not in Plex" ('') for five minutes, until Plex has scanned the first episode.
_SHOW_KEY = 'plex_show_{}_{}'
_SHOW_TTL = 24 * 3600
_MISSING_TTL = 300
# A Plex that doesn't answer is asked again after a minute, not on every page
# view and poll — each of those would otherwise wait out the timeout.
_DOWN_KEY = 'plex_down'
_DOWN_TTL = 60
_TIMEOUT = 4


class PlexUnavailable(Exception):
    pass


def _series_guids(series):
    ids = set()
    if series.get('tvdbId'):
        ids.add(f'tvdb://{series["tvdbId"]}')
    if series.get('tmdbId'):
        ids.add(f'tmdb://{series["tmdbId"]}')
    if series.get('imdbId'):
        ids.add(f'imdb://{series["imdbId"]}')
    return ids


def _find_show(plex, series):
    """The Plex show for a Sonarr series, matched on its TheTVDB / TMDB / IMDb
    ids — a title alone could be a different show of the same name."""
    from plexapi.exceptions import NotFound

    section = plex.library.section(env_file.setting('PLEX_TV_SECTION'))
    wanted = _series_guids(series)
    for show in section.search(title=series.get('title') or '', libtype='show'):
        _listed(show)
        if {g.id for g in show.guids or []} & wanted:
            return show
    # Titled differently in Plex, or not there yet. plex.tv's match for the
    # show (kept a week, apps.plex.account) turns this into one local search;
    # Plex's own getGuid costs three online agent look-ups each time.
    from .account import AccountUnavailable, find_show
    try:
        show_id = find_show(series)
    except AccountUnavailable:
        show_id = None
    else:
        if not show_id:
            return None   # plex.tv doesn't know the show either
        return next(iter(section.search(guid=f'plex://show/{show_id}')), None)
    # plex.tv couldn't be asked: by id, through Plex. Only NotFound means
    # "not there" — a timeout must not be remembered as "not in Plex".
    for guid in sorted(wanted, reverse=True):  # tvdb://, then tmdb://, then imdb://
        try:
            return section.getGuid(guid)
        except NotFound:
            continue
    return None


# What allLeaves can leave out: the media/file details and credits are most of
# the XML, and only the numbering and watched state are read
_LEAN = {'excludeElements': 'Media,Genre,Director,Writer,Role,Country,Guid,Image,UltraBlurColors,Rating',
         'excludeFields': 'summary'}


def _states(plex, rating_key):
    """The show's episodes on this server, straight from Plex's XML — none of
    plexapi's per-episode objects are needed for five attributes."""
    data = plex.query(f'/library/metadata/{rating_key}/allLeaves', params=_LEAN, timeout=_TIMEOUT)
    states = {}
    for ep in data:
        season, number = ep.attrib.get('parentIndex'), ep.attrib.get('index')
        if ep.attrib.get('grandparentRatingKey') not in (None, str(rating_key)):
            raise LookupError('the remembered Plex key is now a different show')
        if season is None or number is None:
            continue
        states[(int(season), int(number))] = {
            'watched': int(ep.attrib.get('viewCount') or 0) > 0,
            'rating_key': ep.attrib.get('ratingKey'),
            'last_viewed': int(ep.attrib['lastViewedAt']) if ep.attrib.get('lastViewedAt') else None,
        }
    return states


def _resolve(series):
    return series() if callable(series) else series


def show_key(series_id, series, plex=None):
    """This server's ratingKey for a Sonarr series: '' if Plex doesn't have
    it, None if Plex can't be asked. `series` is Sonarr's series, or a function
    returning it — only called when the key isn't remembered, so a poll can
    skip fetching the series."""
    plex = plex or get_plex()
    if not plex or cache.get(_DOWN_KEY):
        return None
    key = _SHOW_KEY.format(plex.machineIdentifier, series_id)
    rating_key = cache.get(key)
    if rating_key is not None:
        return rating_key
    series = _resolve(series)  # a Sonarr error here is the caller's, not Plex being down
    try:
        show = _find_show(plex, series)
    except Exception as e:
        log.warning('show_key(%s): %s', series_id, e)
        cache.set(_DOWN_KEY, 1, _DOWN_TTL)
        return None
    rating_key = str(show.ratingKey) if show is not None else ''
    cache.set(key, rating_key, _SHOW_TTL if rating_key else _MISSING_TTL)
    return rating_key


def episode_states(series_id, series):
    """
    {(season, episode): {'watched', 'rating_key'}} for a Sonarr series. {} if
    Plex doesn't have the show; None if Plex couldn't be asked (not set up,
    or it didn't answer) — which must never be read as "nothing watched".
    """
    from plexapi.exceptions import BadRequest, NotFound

    plex = get_plex()  # once: each call reads the Plex address and token from .env
    rating_key = show_key(series_id, series, plex)
    if rating_key is None:
        return None
    if not rating_key:
        return {}
    key = _SHOW_KEY.format(plex.machineIdentifier, series_id)
    try:
        return _states(plex, rating_key)
    except (NotFound, BadRequest, LookupError):
        # Removed from Plex, or Plex was rebuilt and the key is now something
        # else: forget it and look the show up again
        cache.delete(key)
        rating_key = show_key(series_id, series, plex)
        if not rating_key:
            return None if rating_key is None else {}
        try:
            return _states(plex, rating_key)
        except Exception as e:
            log.warning('episode_states(%s): %s', series_id, e)
            return None
    except Exception as e:
        log.warning('episode_states(%s): %s', series_id, e)
        cache.set(_DOWN_KEY, 1, _DOWN_TTL)
        return None


def show_guid(series_id, series):
    """The plex://show/… guid of the series on this server, or None."""
    rating_key = show_key(series_id, series)
    if not rating_key:
        return None
    try:
        data = get_plex().query(f'/library/metadata/{rating_key}', timeout=_TIMEOUT)
        return next(iter(data)).attrib.get('guid') or None
    except Exception as e:
        log.info('show_guid(%s): %s', series_id, e)
        return None


def set_watched(rating_keys, watched):
    """Mark Plex episodes watched or unwatched, the same as Plex's own menu does."""
    plex = get_plex()
    if not plex:
        raise PlexUnavailable('Plex is not connected — set it up in App Settings')
    path = '/:/scrobble' if watched else '/:/unscrobble'
    for rating_key in rating_keys:
        plex.query(path, params={'key': rating_key, 'identifier': 'com.plexapp.plugins.library'}, timeout=_TIMEOUT)
    cache.delete('plex_watching_shows')
