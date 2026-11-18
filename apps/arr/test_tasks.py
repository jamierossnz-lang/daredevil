"""
apps.arr.tasks.remove_malware_downloads: which queued releases count as fakes
and what happens to them. Sonarr, Radarr and qBittorrent are mocked.

    python manage.py test apps.arr
"""
from unittest import mock

from django.test import SimpleTestCase

from apps.arr import tasks

FAKE = {
    'id': 7, 'title': 'Dexter Resurrection S02E04 Young Blood [1080p] [WEB-DL] [NeoNoir]',
    'downloadId': 'ABC123', 'protocol': 'torrent',
    'statusMessages': [{'title': 'x', 'messages': ["Caution: Found executable file with extension: '.exe'"]}],
}
REAL = {
    'id': 8, 'title': 'South Park S29E06 1080p WEB H264-CAKES',
    'downloadId': 'DEF456', 'protocol': 'torrent', 'statusMessages': [],
}


class DangerousReasonTests(SimpleTestCase):
    def test_program_in_file_list(self):
        reason = tasks.dangerous_reason(REAL, ['South Park S29E06/South Park S29E06.mkv.exe'])
        self.assertEqual(reason, 'contains South Park S29E06.mkv.exe')

    def test_upper_case_extension(self):
        self.assertTrue(tasks.dangerous_reason(REAL, ['Show.S01E01.SCR']))

    def test_arr_warning_without_file_list(self):
        self.assertIn('executable', tasks.dangerous_reason(FAKE, []))

    def test_video_with_subtitles_is_fine(self):
        self.assertEqual(tasks.dangerous_reason(REAL, ['a/ep.mkv', 'a/ep.srt', 'a/info.nfo']), '')

    def test_other_warnings_are_left_alone(self):
        record = dict(REAL, statusMessages=[{'messages': ['Not an upgrade for existing episode file(s)']}])
        self.assertEqual(tasks.dangerous_reason(record, ['ep.mkv']), '')


@mock.patch('apps.events.dispatch.emit')
@mock.patch('apps.arr.services.queue_remove')
@mock.patch('apps.arr.services.is_configured', side_effect=lambda kind: kind == 'sonarr')
@mock.patch('apps.arr.services.client')
class RemoveMalwareDownloadsTests(SimpleTestCase):
    def test_blocklists_fakes_and_searches_again(self, client, _configured, queue_remove, emit):
        client.return_value.queue.return_value = {'records': [FAKE, REAL]}
        files = {'abc123': ['x.exe'], 'def456': ['ep.mkv']}
        with mock.patch.object(tasks, '_torrent_files', side_effect=lambda h: files[h.lower()]):
            result = tasks.remove_malware_downloads()
        queue_remove.assert_called_once_with('sonarr', [7], blocklist=True, search_again=True)
        self.assertEqual(emit.call_count, 1)
        self.assertIn('NeoNoir', result)

    def test_qbittorrent_down_still_uses_arr_warning(self, client, _configured, queue_remove, emit):
        client.return_value.queue.return_value = {'records': [FAKE, REAL]}
        with mock.patch.object(tasks, '_torrent_files', side_effect=ConnectionError('refused')):
            tasks.remove_malware_downloads()
        queue_remove.assert_called_once_with('sonarr', [7], blocklist=True, search_again=True)

    def test_clean_queue_removes_nothing(self, client, _configured, queue_remove, emit):
        client.return_value.queue.return_value = {'records': [REAL]}
        with mock.patch.object(tasks, '_torrent_files', return_value=['ep.mkv']):
            self.assertEqual(tasks.remove_malware_downloads(), 'nothing to remove')
        queue_remove.assert_not_called()
        emit.assert_not_called()
