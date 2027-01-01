"""
The .env file as the store for settings App Settings can change at runtime.

Saves are written here, and Plex / ntfy settings are read back from the file
on use rather than from django.conf.settings — that's per process, so a save
handled by one gunicorn worker would otherwise go unseen by the other worker
and by Celery until a restart.

Docker Compose reads the same file as root on every `up` (the weekly image
update) and hands PUID, PGID, TZ and PLEX_CLAIM to the containers. So
update() writes only the keys in WRITABLE, checks each value, and writes it
so that python-dotenv and Compose both read back exactly that value: a value
saved from a Settings page must never be able to set another key.
"""
import contextlib
import errno
import fcntl
import logging
import os
import re
import stat
import tempfile
import unicodedata
import zoneinfo
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from dotenv import dotenv_values

log = logging.getLogger('daredevil.settings')


class NotSaved(ValueError):
    """update() refused a value or couldn't write .env. The message is for
    the person saving: it names the setting and says what's wrong."""


def _path():
    # Docker Compose mounts the project folder and points DAREDEVIL_ENV_FILE
    # at the .env inside it
    if os.environ.get('DAREDEVIL_ENV_FILE'):
        return Path(os.environ['DAREDEVIL_ENV_FILE'])
    return settings.BASE_DIR / '.env'


def read():
    path = _path()
    return dotenv_values(path) if path.exists() else {}


def setting(key, default=''):
    """The value in .env if the key is there — even blank, so clearing a field
    sticks — otherwise django.conf.settings."""
    env = read()
    if key in env:
        return env[key] or ''
    return getattr(settings, key, default)


# ── What update() accepts ─────────────────────────────────────────────────────
# Each check gets a value that isn't blank (blank always clears the setting)
# and returns what's wrong with it, or None.

def _above_zero(value):
    # PUID / PGID: the linuxserver containers run as this user, and 0 is root
    if not re.fullmatch(r'[1-9][0-9]{0,9}', value) or int(value) >= 2 ** 31:
        return 'must be a number above 0 (0 would run the containers as root)'


def _port(value):
    if not re.fullmatch(r'[1-9][0-9]{0,4}', value) or int(value) > 65535:
        return 'must be a port number from 1 to 65535'


def _time_zone(value):
    zones = zoneinfo.available_timezones()
    if zones and value not in zones:
        return 'must be a time zone name, such as Pacific/Auckland'


def _claim_token(value):
    if not re.fullmatch(r'claim-[A-Za-z0-9_-]{1,100}', value):
        return 'must be a claim token from plex.tv/claim (claim-…)'


def _true_or_false(value):
    if value not in ('True', 'False'):
        return 'must be True or False'


def _url_parts(value):
    try:
        parts = urlsplit(value)
        parts.port  # a port that isn't a number raises here
    except ValueError:
        return None
    return parts


def _web_address(example, bare=False):
    """An http:// or https:// address. With bare=True a host[:port] alone is
    fine too — the Plex client adds http:// itself."""
    def check(value):
        parts = _url_parts(f'http://{value}' if bare and '://' not in value else value)
        if not parts or parts.scheme not in ('http', 'https') or not parts.hostname:
            return f'must be an address like {example}'
    return check


def _redis_address(value):
    parts = _url_parts(value)
    if not parts or parts.scheme not in ('redis', 'rediss', 'unix'):
        return 'must be an address like redis://redis:6379/0'


# Every key the app may write, with the check for its value (None: any single
# line of text). Everything else in .env — folders, ports, the database and
# tunnel passwords — can only be changed by editing the file.
WRITABLE = {
    'TMDB_API_KEY': None,
    'ANTHROPIC_API_KEY': None,
    'REDIS_URL': _redis_address,
    'TZ': _time_zone,
    'DEBUG': _true_or_false,
    'ALLOWED_HOSTS': None,
    'PLEX_CLAIM': _claim_token,
    'PLEX_URL': _web_address('http://192.168.1.10:32400', bare=True),
    'PLEX_TOKEN': None,
    'PLEX_MOVIE_SECTION': None,
    'PLEX_TV_SECTION': None,
    'NTFY_URL': _web_address('https://ntfy.sh'),
    'NTFY_TOPIC': None,
    'NTFY_TOKEN': None,
    'PUID': _above_zero,
    'PGID': _above_zero,
    'QBITTORRENT_HOST': None,
    'QBITTORRENT_PORT': _port,
    'QBITTORRENT_USERNAME': None,
    'QBITTORRENT_PASSWORD': None,
    'FLARESOLVERR_URL': _web_address('http://flaresolverr:8191'),
}


def _check(key, value):
    if key not in WRITABLE:
        raise NotSaved(f"Not saved: {key!r} isn't a setting Daredevil can change")
    if not isinstance(value, str):
        raise NotSaved(f'Not saved: {key} must be text')
    if any(unicodedata.category(c) in ('Cc', 'Zl', 'Zp') for c in value):
        raise NotSaved(f'Not saved: {key} must be a single line of text')
    # ' and \ would end or change the single quotes _line() may add, and
    # python-dotenv expands ${…} even inside single quotes
    if "'" in value or '\\' in value or '${' in value:
        raise NotSaved(f"Not saved: {key} can't contain ', \\ or ${{")
    check = WRITABLE[key]
    problem = check(value) if check and value else None
    if problem:
        raise NotSaved(f'Not saved: {key} {problem}')


# Characters python-dotenv, Docker Compose and `docker run --env-file` (which
# keeps quotes as part of the value) all read literally in an unquoted value
_PLAIN = re.compile(r'[A-Za-z0-9 _.,:/@+=%~*?&!()\[\]-]*')


def _line(key, value):
    """The KEY=value line for .env. A plain value goes in as it is. Anything
    else (#, ", $, a space at either end, …) goes in single quotes, inside
    which python-dotenv and Compose both take every character literally —
    _check() has already turned away the ', \\ and ${ that would break that."""
    if _PLAIN.fullmatch(value) and value == value.strip():
        return f'{key}={value}'
    return f"{key}='{value}'"


def update(updates):
    """Write KEY=value lines into .env, appending keys it doesn't have yet.

    Raises NotSaved, with a message for the user, if any value is refused or
    the file can't be written — and then nothing is written.
    """
    for key, value in updates.items():
        _check(key, value)
    if not updates:
        return
    path = _path()
    if not path.exists():
        raise NotSaved(f"Not saved: there's no .env file at {path}")
    try:
        with _one_save_at_a_time(path.parent):
            text = path.read_text(encoding='utf-8')
            for key, value in updates.items():
                line = _line(key, value)
                pattern = re.compile(rf'^{re.escape(key)}[ \t]*=.*$', re.MULTILINE)
                if pattern.search(text):
                    text = pattern.sub(lambda _m: line, text)
                else:
                    text = text.rstrip('\n') + f'\n{line}\n'
            _replace(path, text)
    except OSError as e:
        raise NotSaved(f"Not saved: couldn't write {path} ({e.strerror or e})") from e
    log.info('.env updated: %s', ', '.join(updates))


@contextlib.contextmanager
def _one_save_at_a_time(folder):
    """A save reads .env, changes it and writes it back, so two at once (two
    gunicorn workers, or two containers) could lose one. They queue on a lock
    on the folder: the file itself is replaced by each save."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _replace(path, text):
    """Write the new .env beside the old one and rename it into place, so a
    process reading .env mid-save gets the old file or the new one, never an
    empty or half-written one."""
    # Named *.env so git ignores it, should a crash ever leave it behind
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.saving-', suffix='.env')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        old = path.stat()
        with contextlib.suppress(OSError):
            os.chmod(tmp, stat.S_IMODE(old.st_mode))
        with contextlib.suppress(OSError):
            os.chown(tmp, old.st_uid, old.st_gid)
        try:
            os.replace(tmp, path)
        except OSError as e:
            if e.errno not in (errno.EBUSY, errno.EXDEV):
                raise
            # .env is bind-mounted into this container on its own, and a
            # mount point can't be renamed over: rewrite it in place instead
            with open(path, 'r+', encoding='utf-8') as f:
                f.write(text)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
