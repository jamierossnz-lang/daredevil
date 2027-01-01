"""
Shows and movies deleted in Plex, passed on to Sonarr and Radarr.

Deleting something in Plex deletes its files, but Sonarr and Radarr only
notice at their next disk scan, up to 12 hours later. Until then they still
count the files, and so do Daredevil's pages and Dynamic shows ("Can't find
this show in Plex"). Plex sends no webhook for a deletion, so every few
minutes notice() compares each library with the last look: a show with fewer
episodes than before, or a show or movie that's gone, gets a rescan in
Sonarr / Radarr. With "Unmonitor Deleted Episodes" on (Sonarr → Settings →
Media Management), that rescan also unmonitors what's gone, so it isn't
fetched again. Rescanning something that didn't change costs one folder read.

Older downloads kept each release's sample clip in a Sample folder beside
the video. Once Plex has deleted the video, a rescan takes the sample for the
episode (Sonarr skips its sample check for files already in the show's
folder), so it would count as downloaded: remove_samples() deletes it through
Sonarr / Radarr, leaving the episode missing like the rest.
"""
import logging
import re
import time

from django.core.cache import cache

from config import env_file

from .services import is_configured, radarr, sonarr

log = logging.getLogger('daredevil.arr.deletions')

LOOK = 'plex_library_look'  # cache: each library's items at the last look
# Only the counts and ids are read: the media, people and images are most of the XML
_LEAN = {'includeGuids': 1,
         'excludeElements': 'Media,Genre,Director,Writer,Role,Country,Collection,Label,Image,UltraBlurColors,Rating,Field',
         'excludeFields': 'summary,tagline'}
# (kind, the setting that names the Plex library, Plex's type for its items)
_LIBRARIES = (('show', 'PLEX_TV_SECTION', 2), ('movie', 'PLEX_MOVIE_SECTION', 1))
# (kind, app, its items, the rescan command, the command's id field)
_RESCANS = (('show', 'sonarr', lambda c: c.series_list(), 'RescanSeries', 'seriesId'),
            ('movie', 'radarr', lambda c: c.movies(), 'RescanMovie', 'movieId'))
# A release's sample clip: under a Sample folder or named …-sample.mkv / ….sample.mkv,
# and small, so a real episode whose name happens to say "sample" is never taken for one
_SAMPLE = re.compile(r'(^|/)sample/|[-._]sample\.[a-z0-9]+$', re.I)
SAMPLE_MAX = 200_000_000  # bytes
RESCAN_WAIT = 120  # seconds to let the rescans finish before looking for samples


def is_sample(media_file):
    return bool(_SAMPLE.search(media_file.get('relativePath') or '')) and (media_file.get('size') or 0) < SAMPLE_MAX


def remove_samples(app, client, ids=None):
    """Delete the sample clips Sonarr / Radarr count as the files of these
    series / movies (all of them when ids is None). Returns their paths."""
    removed = []
    if app == 'sonarr':
        for series_id in ids if ids is not None else [s['id'] for s in client.series_list()]:
            for f in client.get('/episodefile', seriesId=series_id):
                if is_sample(f):
                    client.delete_episode_file(f['id'])
                    removed.append(f['relativePath'])
    else:
        for movie in client.movies():
            f = movie.get('movieFile') or {}
            if (ids is None or movie['id'] in ids) and movie.get('hasFile') and is_sample(f):
                client.delete_movie_file(f['id'])
                removed.append(f['relativePath'])
    if removed:
        log.info('Plex deletions: deleted sample clips counted as files — %s', ', '.join(removed))
    return removed


def _finish(client, command_ids, wait=RESCAN_WAIT, every=3):
    """Give Sonarr / Radarr up to `wait` seconds to finish these commands."""
    deadline = time.monotonic() + wait
    pending = set(command_ids)
    while pending and time.monotonic() < deadline:
        time.sleep(every)
        pending = {i for i in pending if client.get(f'/command/{i}').get('status') in ('queued', 'started')}


def _guids(item):
    """The ids Plex knows a Sonarr series or Radarr movie by."""
    return {f'{src}://{item[key]}' for src, key in (('tvdb', 'tvdbId'), ('tmdb', 'tmdbId'), ('imdb', 'imdbId'))
            if item.get(key)}


def look(plex):
    """
    What each library holds: {'show': {ratingKey: [episodes, [guids]]},
    'movie': {ratingKey: [1, [guids]]}}. A library that isn't set up, isn't
    found or comes back empty is left out, so it's never taken for everything
    having been deleted.
    """
    from plexapi.exceptions import NotFound

    libraries = {}
    for kind, setting, plex_type in _LIBRARIES:
        name = env_file.setting(setting)
        if not name:
            continue
        try:
            section = plex.library.section(name)
        except NotFound:
            log.warning('Plex deletions: no Plex library called %r', name)
            continue
        data = plex.query(f'/library/sections/{section.key}/all', params={'type': plex_type, **_LEAN}, timeout=30)
        items = {el.attrib['ratingKey']: [int(el.attrib.get('leafCount') or 1),
                                          sorted(g.attrib['id'] for g in el.findall('Guid') if g.attrib.get('id'))]
                 for el in data if el.attrib.get('ratingKey')}
        if items:
            libraries[kind] = items
    return libraries


def notice():
    """
    Have Sonarr / Radarr rescan whatever lost items in Plex since the last
    look, then delete the sample clips those rescans took for files. Returns
    {'rescanned': [titles], 'samples': [paths]}, {'first': True} when there's
    no last look to compare with, or {'skipped': why}.
    """
    from apps.plex.client import get_plex

    plex = get_plex()
    if not plex:
        return {'skipped': "Plex isn't set up"}
    try:
        now = look(plex)
    except Exception as e:  # whatever went wrong, the next run looks again
        log.warning("Plex deletions: couldn't read the libraries — %s", e)
        return {'skipped': "Plex didn't answer"}
    before = cache.get(LOOK)
    # A library that couldn't be read this time keeps its last look
    latest = {**(before or {}), **now}
    if before is None:
        cache.set(LOOK, latest, None)
        return {'first': True}

    rescanned, samples = [], []
    for kind, app, items_of, command, id_field in _RESCANS:
        gone = {guid for key, (count, guids) in before.get(kind, {}).items()
                if kind in now and (key not in now[kind] or now[kind][key][0] < count) for guid in guids}
        if not gone or not is_configured(app):
            continue
        client = sonarr() if app == 'sonarr' else radarr()
        ids, titles, commands = [], [], []
        for item in items_of(client):
            if _guids(item) & gone:
                commands.append((client.command(command, **{id_field: item['id']}) or {}).get('id'))
                ids.append(item['id'])
                titles.append(item.get('title') or str(item['id']))
        if ids:
            log.info('Plex deletions: rescanning %s', ', '.join(titles))
            rescanned += titles
            _finish(client, [c for c in commands if c])
            samples += remove_samples(app, client, ids)
    # Only now: a rescan that failed leaves the last look, so the next run asks again
    cache.set(LOOK, latest, None)
    return {'rescanned': rescanned, 'samples': samples}
