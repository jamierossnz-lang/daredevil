"""
Dynamic shows: the next few episodes are kept downloaded as you watch.

Plex says what's been watched (apps.plex.watched) and Sonarr does the
downloading. When Dynamic is switched on (DynamicShow) it gets a start — the
first episode to watch:

* from the pilot: only S01E01 is fetched until it's been watched;
* from where you are in Plex: the episode after the one you watched most
  recently (from the account's history on plex.tv, apps.plex.account);
* from a chosen episode: it and the two after it.

After that, the 3 episodes after the furthest one watched since the start are
kept downloaded. One that's already on the server — it has a file, it's
downloading, or Plex has it — is never fetched again. A missing one is
fetched the way its Search button does it (monitor it, then search), and
again at most hourly while nothing's found; one that hasn't aired yet is
only monitored, so Sonarr grabs it when it's out.

DynamicShow.mark remembers the furthest episode watched, so the window
doesn't slide back when a watched episode's file is deleted and Plex forgets
it. Marking an episode unwatched in Plex (or Daredevil) still moves it back.

Nothing is ever deleted, and nothing else about the show changes: its
monitored switch, season monitoring, Monitor preset and new-episode
monitoring stay the user's own. Specials (season 0) are left out.

Runs every minute (sync_dynamic_shows), on Plex's webhook when an episode
is finished, and when episodes are marked or Dynamic is switched on — but
never from code older or newer than the database (out_of_date).
"""
import logging
import pkgutil

from django.core.cache import cache
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from . import migrations
from .clients import ArrError
from .models import DynamicShow
from .services import download_episodes, parse_dt, set_episodes_monitored, sonarr

log = logging.getLogger('daredevil.arr.dynamic')

AHEAD = 3  # episodes kept ready after the furthest one watched
# A missing episode is searched again after an hour, then 2, 4 … up to a day
SEARCH_FIRST, SEARCH_LONGEST = 3600, 86400


def code(ep):
    return f'S{ep.get("seasonNumber", 0):02d}E{ep.get("episodeNumber", 0):02d}'


def key_code(key):
    return f'S{key[0]:02d}E{key[1]:02d}'


def span(eps):
    """S01E04–E06, S01E09–S02E01 or S01E04 for a run of episodes."""
    if not eps:
        return ''
    first, last = eps[0], eps[-1]
    if first is last:
        return code(first)
    if first.get('seasonNumber') == last.get('seasonNumber'):
        return f'{code(first)}–E{last.get("episodeNumber", 0):02d}'
    return f'{code(first)}–{code(last)}'


def _key(ep):
    return (ep.get('seasonNumber', 0), ep.get('episodeNumber', 0))


# ── Working out what to do ────────────────────────────────────────────────────

def plan(episodes, states, queued, now, start=(1, 1), initial=AHEAD, mark=None):
    """
    What a sync does, worked out from its arguments and nothing else:

      episodes  Sonarr's episodes for the series
      states    from apps.plex.watched.episode_states — None if Plex didn't
                answer, {} if it doesn't have the show
      queued    ids of the episodes Sonarr is downloading
      start     (season, episode) to watch first; earlier ones don't count
      initial   how many to fetch from the start before any is watched
                (1 from the pilot, 3 otherwise)
      mark      the furthest (season, episode) watched at the last sync

    Returns {'skipped': why (or ''), 'last_watched', 'window', 'search',
    'monitor', 'mark'} — the episodes are Sonarr's dicts, mark is the one to
    remember next.
    """
    result = {'skipped': '', 'last_watched': None, 'window': [], 'search': [], 'monitor': [], 'mark': mark}
    # Never act on a failed read: "nothing watched" would mean starting over
    if states is None:
        return {**result, 'skipped': "Plex didn't answer"}
    if not states and any(e.get('hasFile') for e in episodes):
        return {**result, 'skipped': "Can't find this show in Plex"}

    ordered = sorted((e for e in episodes if e.get('seasonNumber', 0) > 0), key=_key)
    begin = next((i for i, e in enumerate(ordered) if _key(e) >= tuple(start)), len(ordered))
    position = max((i for i in range(begin, len(ordered)) if (states.get(_key(ordered[i])) or {}).get('watched')),
                   default=None)
    if mark:
        at = next((i for i, e in enumerate(ordered) if _key(e) == tuple(mark)), None)
        if at is not None and at >= begin:
            # Gone from Plex: its file was deleted after it was watched. Still in
            # Plex but unwatched: marked unwatched on purpose, so step back to the
            # episode before it that's watched or gone — not all the way to the start.
            while at >= begin:
                state = states.get(_key(ordered[at]))
                if state is None or state['watched']:
                    break
                at -= 1
            if at >= begin:
                position = at if position is None else max(position, at)

    if position is None:
        window = ordered[begin:begin + initial]
    else:
        window = ordered[position + 1:position + 1 + AHEAD]
    for e in window:
        # Already on the server — downloaded, downloading or in Plex: never fetch it again
        if e.get('hasFile') or e['id'] in queued or _key(e) in states:
            continue
        air = parse_dt(e.get('airDateUtc'))
        if air and air <= now:
            result['search'].append(e)
        elif not e.get('monitored'):
            result['monitor'].append(e)
    result.update(last_watched=ordered[position] if position is not None else None, window=window,
                  mark=_key(ordered[position]) if position is not None else None)
    return result


def summary(p, show=None):
    """A plan as the show page puts it."""
    return {
        'skipped': p['skipped'],
        'last_watched': code(p['last_watched']) if p['last_watched'] else '',
        'next': span(p['window']),
        'search': span(p['search']),
        'monitor': span(p['monitor']),
        'start': key_code(show.start) if show else '',
        'mode': show.mode if show else '',
    }


def status(show, episodes, states, queued, now):
    s = summary(plan(episodes, states, queued, now, show.start, show.initial, show.mark), show)
    # Nothing happens while the worker is out of date, so that's the news
    why = cache.get(OUT_OF_DATE)
    return {**s, 'skipped': why} if why else s


# ── Doing it ──────────────────────────────────────────────────────────────────

# The arr migrations this code comes with, found the way Django's loader finds them
MIGRATIONS = frozenset(m.name for m in pkgutil.iter_modules(migrations.__path__) if m.name[0] not in '_~')
OUT_OF_DATE = 'dynamic_out_of_date'  # why syncing stopped, for the show page


def out_of_date():
    """
    Why this process mustn't act on Dynamic shows, or '' when it may.

    What a show's settings mean is down to the code that saved them, and the
    arr migrations tell which code that was. One in the database that this
    code doesn't have means an older process still running after an update
    (a worker not yet restarted), which would follow its old rules: one that
    didn't know about start points fetched S01E01–E03 of a show set to start
    at S10E01. One this code has that the database doesn't means the update
    hasn't reached the database yet. Either way it waits. A change to the
    rules alone needs an empty arr migration for older code to wait for it.
    """
    applied = set(MigrationRecorder.Migration.objects.filter(app='arr').values_list('name', flat=True))
    if applied - MIGRATIONS:
        why = 'Daredevil needs restarting to finish an update'
    elif MIGRATIONS - applied:
        why = "Daredevil's database hasn't been updated yet"
    else:
        return ''
    cache.set(OUT_OF_DATE, why, 120)
    return why


def sync(series_id):
    """
    Bring one Dynamic show up to date. Returns the plan it carried out (with
    'searched'), {'busy': True} if another sync of the show was already
    running, {'no_episodes': True} while Sonarr is still fetching a
    just-added show's episodes, {'skipped': why} when this code doesn't
    match the database (out_of_date), or None if it isn't Dynamic.
    """
    why = out_of_date()
    if why:
        log.warning('dynamic: not syncing series %s — %s', series_id, why)
        return {'skipped': why}
    show = DynamicShow.objects.filter(series_id=series_id).first()
    if show is None:
        return None
    lock = f'dynamic_sync_{series_id}'
    if not cache.add(lock, 1, 300):
        return {'busy': True}
    try:
        return _sync(show)
    finally:
        cache.delete(lock)


def _sync(show):
    from apps.plex.watched import episode_states

    c = sonarr()
    series = c.series(show.series_id)
    episodes = c.episodes(show.series_id)
    if not episodes:
        return {'no_episodes': True}
    queue = [q for q in c.queue_details(show.series_id) if q.get('episodeId')]
    queued = {q['episodeId'] for q in queue}
    p = plan(episodes, episode_states(show.series_id, series), queued, timezone.now(),
             show.start, show.initial, show.mark)
    p['searched'] = []
    # The window's downloads, next to watch first, for qBittorrent's queue (to_the_top)
    download_of = {q['episodeId']: q.get('downloadId') for q in queue}
    p['downloads'] = [download_of[e['id']] for e in p['window'] if download_of.get(e['id'])]
    fields = []
    if series.get('title') and series['title'] != show.title:
        show.title = series['title']
        fields.append('title')
    if p['skipped']:
        if fields:
            show.save(update_fields=fields)
        log.info('dynamic %s: nothing done — %s', series.get('title'), p['skipped'])
        return p
    if p['mark'] != show.mark:
        show.mark_season, show.mark_episode = p['mark'] or (None, None)
        fields += ['mark_season', 'mark_episode']
    if fields:
        show.save(update_fields=fields)
    if p['monitor']:
        set_episodes_monitored([e['id'] for e in p['monitor']], True)
    p['searched'] = _search(p['search'])
    if p['searched']:
        log.info('dynamic %s: searching %s', series.get('title'), ', '.join(code(e) for e in p['searched']))
    return p


def _search(episodes):
    """Search for each episode — while nothing's found, again after an hour,
    then two, four … at most daily (Sonarr grabs it from its feeds meanwhile)."""
    due = []
    for e in episodes:
        tries = cache.get(f'dynamic_tries_{e["id"]}', 0)
        if cache.add(f'dynamic_search_{e["id"]}', 1, min(SEARCH_FIRST * 2 ** tries, SEARCH_LONGEST)):
            due.append(e)
    if due:
        try:
            download_episodes([e['id'] for e in due])
        except ArrError:
            cache.delete_many([f'dynamic_search_{e["id"]}' for e in due])
            raise
        for e in due:
            cache.set(f'dynamic_tries_{e["id"]}', cache.get(f'dynamic_tries_{e["id"]}', 0) + 1, 7 * SEARCH_LONGEST)
    return due


def to_the_top(downloads):
    """
    Put the Dynamic shows' downloads at the top of qBittorrent's queue, each
    show's next episode first and then the ones after, so they start ahead of
    everything else (qBittorrent only runs the first few of its queue at
    once). `downloads` is a list per show of Sonarr download ids (torrent
    hashes), next to watch first. Leaves the queue alone when they're already
    at the top in that order, and never moves a paused or finished download.
    Returns the hashes it moved up.
    """
    from itertools import chain, zip_longest

    from apps.qbt.client import get_client

    wanted = list(dict.fromkeys(d.lower() for d in chain.from_iterable(zip_longest(*downloads)) if d))
    if not wanted:
        return []
    qbt = get_client()
    torrents = {t.hash.lower(): t for t in qbt.torrents_info(torrent_hashes=wanted)}
    order = [h for h in wanted if h in torrents and torrents[h].progress < 1
             and torrents[h].state not in ('pausedDL', 'stoppedDL')]
    if [torrents[h].priority for h in order] == list(range(1, len(order) + 1)):
        return []
    # Each one moved to the top goes above the last, so the first ends up first
    for h in reversed(order):
        qbt.torrents_top_priority(torrent_hashes=h)
    log.info('dynamic: %d downloads moved to the top of the queue', len(order))
    return order


def describe(result):
    """One line for a toast: what switching Dynamic on just did."""
    if not result or result.get('busy'):
        return 'Dynamic is on — it catches up in a moment'
    if result.get('no_episodes'):
        return 'Dynamic is on — it starts once Sonarr has the episode list'
    if result['skipped']:
        return f'Dynamic is on, waiting: {result["skipped"]}'
    parts = []
    if result['searched']:
        parts.append(f'searching for {span(result["searched"])}')
    waiting = [e for e in result['search'] if e not in result['searched']]
    if waiting:
        parts.append(f'still looking for {span(waiting)} (searched recently)')
    now = timezone.now()

    def not_out_yet(e):
        air = parse_dt(e.get('airDateUtc'))
        return not e.get('hasFile') and (air is None or air > now)
    unaired = [e for e in result['window'] if not_out_yet(e)]
    if unaired:
        when = 'downloads when it airs' if len(unaired) == 1 else 'download as they air'
        parts.append(f'{span(unaired)} {when}')
    if not parts:
        parts.append('the next episodes are already here' if result['window'] else "you're up to date")
    return 'Dynamic is on — ' + ', '.join(parts)


# ── Switching it on ───────────────────────────────────────────────────────────

def first_after(episodes, key):
    """The (season, episode) after `key` in a sorted list of box episodes, or None."""
    return next(((e['season'], e['episode']) for e in episodes if (e['season'], e['episode']) > tuple(key)), None)


def latest_watched(episodes):
    """The most recently watched of the box's episodes (from the account's
    history, or this server's): latest by date, the furthest of a run marked
    watched at once; without dates, simply the furthest. None if none is."""
    watched = [e for e in episodes if e['watched']]
    if not watched:
        return None
    return max(watched, key=lambda e: (e.get('last_viewed') or 0, e['season'], e['episode']))


def switch_on(series_id, title, mode, start, reset=False, reset_ids=(), series=None):
    """
    Make a show Dynamic from `start`. With `reset` (the user agreed), the
    episodes from the start on that are marked watched are marked unwatched
    first: on the account by plex.tv id, so every server follows, and on this
    server straight away. That happens before the row is saved, so a plex.tv
    that doesn't answer (AccountUnavailable) leaves Dynamic off. Returns
    (row, created).
    """
    if reset:
        from apps.plex.account import mark_unwatched
        from apps.plex.watched import PlexUnavailable, episode_states, set_watched
        # This server first: if it can't be asked, nothing has changed anywhere yet
        if series is not None:
            local = episode_states(series_id, series)
            if local is None:
                raise PlexUnavailable("Plex didn't answer, so nothing was marked unwatched")
            keys = [s['rating_key'] for k, s in local.items() if s['watched'] and k >= tuple(start)]
            if keys:
                set_watched(keys, False)
        if reset_ids:
            mark_unwatched(reset_ids)
    return DynamicShow.objects.update_or_create(series_id=series_id, defaults={
        'title': title, 'mode': mode, 'start_season': start[0], 'start_episode': start[1],
        'mark_season': None, 'mark_episode': None,
    })
