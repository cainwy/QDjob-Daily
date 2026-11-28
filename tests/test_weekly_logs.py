import contextlib
import io
import os
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import extract_logs as e
from archive_logs import archive_logs
from weekly_logs import find_run, managed_archives, notify_directory, rotate_weekly, sunday
from test_timezones import instance, line


class TestWeeklyLogs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.directory = self.root / 'logs'
        self.directory.mkdir()
        self.active = self.directory / 'qidian.log'
        self.fresh = self.root / 'fresh'
        self.fresh.mkdir()
        self.output = io.StringIO()
        self.ctx = contextlib.redirect_stdout(self.output)
        self.ctx.__enter__()
        self.addCleanup(self.ctx.__exit__, None, None, None)

    def archived(self, end='2026-11-29'):
        return self.directory / f'qidian.log.{end}'

    def append(self, run_id, ts, end=None, failure=False, zone='Asia/Shanghai'):
        (self.fresh / 'qidian.log').write_text(instance(ts, end, failure=failure), encoding='utf-8')
        archive_logs(self.fresh, self.active, zone, run_id)

    def rotate(self, run_id):
        rotate_weekly(self.active, run_id)

    def notify(self):
        with patch.dict(os.environ, dict(BOTTOKEN='fake', CHATID='fake', SMTP_USER='fake',
                                        SMTP_PASSWORD='fake', EMAIL_TO='fake')):
            return notify_directory(self.directory, options=['--send', '--alert-email'])

    def test_saturday_sunday_monday(self):
        self.append('sat', '2026-11-28 11:06:58,564')
        self.rotate('sat')
        self.assertTrue(self.active.exists())
        self.assertFalse(self.archived().exists())
        self.append('sun', '2026-11-29 00:17:00,123')
        self.rotate('sun')
        self.assertFalse(self.active.exists())
        self.assertEqual(len(e.parse_log_file(self.archived())), 2)
        before = self.archived().read_bytes()
        self.append('mon', '2026-11-30 00:17:00,123')
        self.rotate('mon')
        self.assertEqual(self.archived().read_bytes(), before)
        self.assertEqual(len(e.parse_log_file(self.active)), 1)

    def test_missed_sunday_closes_prior_week_on_monday(self):
        self.append('sat', '2026-11-28 11:06:58,564')
        self.rotate('sat')
        self.append('mon', '2026-11-30 00:17:00,123')
        self.rotate('mon')
        self.assertEqual(e.parse_log_file(self.archived())[0]['start_time'].date(), date(2026, 11, 28))
        self.assertEqual(e.parse_log_file(self.active)[0]['start_time'].date(), date(2026, 11, 30))

    def test_sunday_crosses_local_midnight(self):
        self.append('sun', '2026-11-29 23:59:50,000', '2026-11-30 00:01:00,000')
        self.rotate('sun')
        a, = e.parse_log_file(self.archived())
        self.assertEqual(a['start_time'].date(), date(2026, 11, 29))
        self.assertEqual(a['end_time'].date(), date(2026, 11, 30))
        self.assertEqual(a['duration'], timedelta(seconds=70))
        self.assertFalse(self.active.exists())

    def test_utc_saturday_is_beijing_sunday(self):
        self.append('sun-utc', '2026-11-28 16:17:00,000', zone='UTC')
        self.rotate('sun-utc')
        a, = e.parse_log_file(self.archived())
        self.assertEqual(a['start_time'].isoformat(), '2026-11-29T00:17:00+08:00')

    def test_repeated_sunday_appends_not_overwrites(self):
        self.append('sun1', '2026-11-29 00:17:00,000')
        self.rotate('sun1')
        a, = e.parse_log_file(self.archived())
        e.mark_notified(self.archived(), a, 'tg')
        before = self.archived().read_bytes()
        self.append('sun2', '2026-11-29 09:05:00,000')
        self.rotate('sun2')
        self.assertTrue(self.archived().read_bytes().startswith(before))
        a,b = e.parse_log_file(self.archived())
        self.assertEqual(a['channels'], {'tg'})
        self.assertEqual(b['channels'], set())
        self.assertFalse(self.active.exists())

    def test_same_run_id_retry_after_rotation(self):
        self.append('sun', '2026-11-29 00:17:00,000')
        self.rotate('sun')
        before = self.archived().read_bytes()
        # Same ID can be reprocessed without fresh files; no duplicate append.
        (self.fresh / 'qidian.log').unlink()
        archive_logs(self.fresh, self.active, 'Asia/Shanghai', 'sun')
        self.rotate('sun')
        self.assertEqual(self.archived().read_bytes(), before)
        self.assertFalse(self.active.exists())
        self.assertIsNotNone(find_run(self.active, 'sun'))

    def test_initial_history_split_preserves_mixed_timezones_and_markers(self):
        old = instance('2026-11-22 15:59:00,000')
        first,rest=old.split('\n',1)
        old=first+'\n'+line('2026-11-22 15:59:00,000','[NOTIFIED] old')+rest
        self.active.write_text(old + instance('2026-11-22 16:01:00,000')
                               + instance('2026-11-26 17:41:16,658'), encoding='utf-8')
        self.append('sat', '2026-11-28 11:06:58,564')
        before=e.parse_log_file(self.active)
        self.rotate('sat')
        earlier,=e.parse_log_file(self.archived('2026-11-22'))
        rest=e.parse_log_file(self.active)
        self.assertEqual(earlier['start_time'].date(), date(2026,11,22))
        self.assertEqual(earlier['channels'], {'tg','email'})
        self.assertEqual(rest[0]['start_time'].date(), date(2026,11,23))
        self.assertEqual([e.format_summary(x) for x in [earlier,*rest]], [e.format_summary(x) for x in before])

    def test_old_daily_collision_preserved_without_import_or_resend(self):
        old = self.archived()
        raw = instance('2026-11-29 02:00:00,000').encode()
        old.write_bytes(raw)
        (self.directory / 'legacy').mkdir()
        (self.directory / 'legacy' / old.name).write_bytes(b'older backup')
        self.append('sun', '2026-11-29 00:17:00,000')
        self.rotate('sun')
        self.assertEqual((self.directory/'legacy'/f'{old.name}.1').read_bytes(), raw)
        self.assertEqual((self.directory/'legacy'/old.name).read_bytes(), b'older backup')
        self.assertEqual(len(e.parse_log_file(old)), 1)
        with patch.object(e, 'send_telegram') as tg, patch.object(e, 'send_email_alert') as email:
            self.assertEqual(self.notify(), 0)
            tg.assert_called_once()
            email.assert_not_called()

    def test_failed_email_can_retry_after_week_close(self):
        self.append('sun', '2026-11-29 00:17:00,000', failure=True)
        self.rotate('sun')
        with patch.object(e, 'send_telegram') as tg, patch.object(e, 'send_email_alert', side_effect=OSError):
            self.assertEqual(self.notify(), 1)
            tg.assert_called_once()
        self.assertEqual(e.parse_log_file(self.archived())[0]['channels'], {'tg'})
        self.append('mon', '2026-11-30 00:17:00,000')
        self.rotate('mon')
        with patch.object(e, 'send_telegram') as tg, patch.object(e, 'send_email_alert') as email:
            self.assertEqual(self.notify(), 0)
            tg.assert_called_once()  # only Monday's TG
            email.assert_called_once()  # Sunday retry
        self.assertEqual(e.parse_log_file(self.archived())[0]['channels'], {'tg','email'})
        self.assertEqual(e.parse_log_file(self.active)[0]['channels'], {'tg'})
        with patch.object(e, 'send_telegram') as tg, patch.object(e, 'send_email_alert') as email:
            self.assertEqual(self.notify(), 0)
            tg.assert_not_called(); email.assert_not_called()

    def test_failed_tg_can_retry_after_week_close(self):
        self.append('sun', '2026-11-29 00:17:00,000', failure=True)
        self.rotate('sun')
        with patch.object(e, 'send_telegram', side_effect=OSError), patch.object(e, 'send_email_alert') as email:
            self.assertEqual(self.notify(), 1)
            email.assert_called_once()
        self.assertEqual(e.parse_log_file(self.archived())[0]['channels'], {'email'})
        with patch.object(e, 'send_telegram') as tg, patch.object(e, 'send_email_alert') as email:
            self.assertEqual(self.notify(), 0)
            tg.assert_called_once(); email.assert_not_called()

    def test_unmanaged_daily_file_is_not_notified(self):
        legacy = self.archived('2026-11-28')
        legacy.write_text(instance('2026-11-28 02:00:00,000', failure=True), encoding='utf-8')
        with patch.object(e,'send_telegram') as tg, patch.object(e,'send_email_alert') as email:
            self.assertEqual(self.notify(),0)
            tg.assert_not_called(); email.assert_not_called()
        self.assertEqual(managed_archives(self.directory),{})

    def test_diagnostic_preserved_and_not_attached_to_other_run(self):
        self.append('sat', '2026-11-28 11:06:58,564')
        diag=line('2026-11-29 02:01:00,000','diagnostic-only')
        (self.fresh/'qidian.log').write_text(diag, encoding='utf-8')
        with self.assertRaises(RuntimeError):
            archive_logs(self.fresh,self.active,'Asia/Shanghai','diag')
        self.assertIn(diag,e.read_text(self.active))
        self.append('mon','2026-11-30 00:17:00,000')
        self.rotate('mon')
        self.assertIn(diag,e.read_text(self.archived()))
        a,=e.parse_log_file(self.archived())
        self.assertEqual(a['duration'],timedelta(0))

    def test_year_boundary(self):
        self.assertEqual(sunday(date(2026,12,31)),date(2027,1,3))
        self.append('old','2026-12-31 00:17:00,000')
        self.rotate('old')
        self.append('new','2027-01-03 00:17:00,000')
        self.rotate('new')
        self.assertEqual(len(e.parse_log_file(self.archived('2027-01-03'))),2)
        self.assertFalse(self.active.exists())

    def test_invalid_archive_header_fails_without_altering_active(self):
        self.append('sun','2026-11-29 00:17:00,000')
        before=self.active.read_bytes()
        self.archived().write_text('# QDJOB_WEEK ending=2026-11-22\n',encoding='utf-8')
        with self.assertRaises(ValueError):
            self.rotate('sun')
        self.assertEqual(self.active.read_bytes(),before)


if __name__ == '__main__':
    unittest.main()
