import logging

from celery import shared_task

log = logging.getLogger('daredevil.arr.tasks')

# Fake releases on public trackers ship a Windows program named like the
# episode. Sonarr/Radarr refuse to import them but leave them sitting in the
# queue; these are the file types that give them away.
DANGEROUS_EXTENSIONS = (
    '.exe', '.scr', '.lnk', '.bat', '.cmd', '.pif', '.msi', '.vbs', '.ps1', '.hta', '.zipx', '.arj',
)
# How Sonarr/Radarr word the warning on such a download.
_DANGEROUS_MESSAGES = ('executable file', 'dangerous file')


@shared_task(name='import_library_to_arr')
def import_library_to_arr():
    """Push Daredevil's old local library into Sonarr/Radarr (no re-downloads)."""
    from .legacy import describe, import_legacy_library
    return describe(import_legacy_library())


def _torrent_files(download_id):
    """Names of the files in a qBittorrent torrent ([] until its metadata arrives)."""
    from apps.qbt.client import get_client
    return [f.name for f in get_client().torrents_files(torrent_hash=download_id.lower())]


def dangerous_reason(record, files):
    """Why a queue record is a fake release, or '' if it looks fine."""
    for f in files:
        if f.lower().endswith(DANGEROUS_EXTENSIONS):
            return f'contains {f.rsplit("/", 1)[-1]}'
    for sm in record.get('statusMessages') or []:
        for m in sm.get('messages') or []:
            if any(w in m.lower() for w in _DANGEROUS_MESSAGES):
                return m
    return ''


@shared_task(name='remove_malware_downloads')
def remove_malware_downloads():
    """
    Blocklist queued releases that contain a program instead of a video and
    have Sonarr/Radarr search for a different one. Checks qBittorrent's file
    list, so a fake is caught as soon as its metadata arrives, not only once
    it has finished and Sonarr/Radarr have refused it.
    """
    from apps.events.dispatch import emit
    from apps.events.models import EventType

    from .clients import ArrError
    from .services import client, is_configured, queue_remove

    removed = []
    for kind in ('sonarr', 'radarr'):
        if not is_configured(kind):
            continue
        try:
            records = client(kind).queue().get('records', [])
        except ArrError as e:
            log.warning('remove_malware_downloads: %s queue unavailable — %s', kind, e)
            continue
        for r in records:
            files = []
            if r.get('downloadId') and r.get('protocol') == 'torrent':
                try:
                    files = _torrent_files(r['downloadId'])
                except Exception as e:
                    log.debug('remove_malware_downloads: no file list for %s — %s', r.get('title'), e)
            reason = dangerous_reason(r, files)
            if not reason:
                continue
            try:
                queue_remove(kind, [r['id']], blocklist=True, search_again=True)
            except ArrError as e:
                log.error('remove_malware_downloads: could not remove %r — %s', r.get('title'), e)
                continue
            log.warning('remove_malware_downloads: blocklisted %r (%s) — %s', r.get('title'), kind, reason)
            removed.append(r.get('title') or '?')
            emit(
                EventType.FILE_MOVE_FAILED,
                log_payload={'app': kind, 'release': r.get('title'), 'reason': reason},
                title='Fake download blocklisted',
                message=f'{r.get("title")}: {reason}. Searching for another release.',
                priority='default',
                tags=['no_entry'],
            )

    return f'blocklisted {len(removed)}: {", ".join(removed)}' if removed else 'nothing to remove'


@shared_task(name='notice_plex_deletions')
def notice_plex_deletions():
    """Every 5 minutes: have Sonarr/Radarr rescan shows and movies deleted in
    Plex, rather than count their files until their own 12-hourly scan."""
    from .deletions import notice

    result = notice()
    if result.get('skipped'):
        return result['skipped']
    if result.get('first'):
        return 'first look at the Plex libraries, nothing to compare with yet'
    rescanned, samples = result['rescanned'], result['samples']
    if not rescanned:
        return 'nothing deleted'
    done = f'rescanned {len(rescanned)}: {", ".join(rescanned)}'
    return f'{done}; deleted {len(samples)} sample clip{"s" if len(samples) != 1 else ""}' if samples else done


# Dynamic shows (apps.arr.dynamic). Neither keeps a result: the minute check
# would bury every other task under Settings → Background Tasks → Recent.
# The grabs they lead to show up in the Activity log, from Sonarr's webhook.

@shared_task(name='sync_dynamic_shows', ignore_result=True)
def sync_dynamic_shows():
    """Every minute, and on Plex's webhook: bring each Dynamic show up to date,
    and put their downloads at the top of qBittorrent's queue. A run still
    going when the next is due (a slow Plex) makes that one skip, and a worker
    on other code than the database's waits until it's restarted."""
    from django.core.cache import cache

    from .clients import ArrError
    from .dynamic import OUT_OF_DATE, out_of_date, sync, to_the_top
    from .models import DynamicShow
    from .services import is_configured, sonarr

    if not is_configured('sonarr') or not cache.add('dynamic_sync_all', 1, 300):
        return
    try:
        why = out_of_date()
        if why:
            log.warning('sync_dynamic_shows: waiting — %s', why)
            return
        cache.delete(OUT_OF_DATE)
        in_sonarr = None
        downloads = []  # each show's, next to watch first
        for show in DynamicShow.objects.all():
            try:
                downloads.append((sync(show.series_id) or {}).get('downloads') or [])
            except ArrError as e:
                if e.status is None:
                    # Sonarr didn't answer at all: the rest would only wait out the same timeout
                    log.warning('sync_dynamic_shows: stopping this run — %s', e)
                    break
                if e.status != 404:
                    log.warning('sync_dynamic_shows: %s — %s', show, e)
                    continue
                # A 404 can also be the wrong app at Sonarr's address, or a proxy
                # while Sonarr restarts — only Sonarr's own list says it's gone
                if in_sonarr is None:
                    try:
                        in_sonarr = {s['id'] for s in sonarr().series_list()}
                    except ArrError:
                        in_sonarr = set()
                if in_sonarr and show.series_id not in in_sonarr:
                    log.info('sync_dynamic_shows: %s is gone from Sonarr — no longer Dynamic', show)
                    show.delete()
                else:
                    log.warning('sync_dynamic_shows: %s — %s', show, e)
        try:
            to_the_top(downloads)
        except Exception as e:  # qBittorrent down or queueing off: the order waits, Dynamic doesn't
            log.warning("sync_dynamic_shows: couldn't reorder qBittorrent's queue — %s", e)
    finally:
        cache.delete('dynamic_sync_all')


@shared_task(bind=True, name='sync_dynamic_show', ignore_result=True, max_retries=12)
def sync_dynamic_show(self, series_id):
    """One Dynamic show — after episodes are marked, once it's been added, or
    when switching it on found another sync running. A just-added show has
    no episodes until Sonarr's first refresh, so this waits for them."""
    from .dynamic import sync

    result = sync(series_id)
    if result and (result.get('busy') or result.get('no_episodes')):
        raise self.retry(countdown=15)
