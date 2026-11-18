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
