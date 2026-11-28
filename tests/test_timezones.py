import contextlib
import io
import os
from datetime import date, timedelta
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import extract_logs as e
from archive_logs import archive_logs


def line(ts, msg):
    return f'{ts} - Qidian - INFO - {msg}\n'


def instance(ts, end=None, user='test-user', failure=False, expired='2026-12-04 15:59:59'):
    return (line(ts, 'QDjob程序启动，当前版本为: v1.4.4')
            + line(ts, f'开始处理用户: {user}')
            + line(ts, '开始执行任务: 签到任务')
            + line(end or ts, '任务[签到任务]执行完成: 签到成功')
            + (line(end or ts, '任务[章节卡任务]因验证码失败: 测试') if failure else '')
            + line(end or ts, '任务[章节卡信息推送]执行完成: ')
            + '章节卡余额: 50 (共4张)\n'
            + f'最快过期: 20点 x 1张, 过期时间: {expired}\n')


class TestTimezones(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'qidian.log'

    def write(self, text):
        self.path.write_text(text, encoding='utf-8')

    def run_main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return e.main([str(self.path), *args])

    def test_utc_date_rollover(self):
        self.write(instance('2026-11-26 17:41:16,658', '2026-11-26 17:54:16,666'))
        self.assertEqual(e.parse_log_file(self.path, date(2026,11,26)), [])
        a, = e.parse_log_file(self.path, date(2026,11,27))
        self.assertEqual(a['start_time'].isoformat(), '2026-11-27T01:41:16.658000+08:00')
        self.assertEqual(a['duration'], timedelta(seconds=780, microseconds=8000))
        self.assertIn('2026-12-04 23:59:59 (北京时间)', e.format_summary(a))

    def test_mixed_timezones_no_double_conversion(self):
        self.write(instance('2026-11-26 17:41:16,658')
                   + '# QDJOB_RUN timezone=Asia/Shanghai id=1-1\n'
                   + instance('2026-11-27 02:17:00,123', expired='2026-12-05 23:59:59'))
        a,b = e.parse_log_file(self.path, date(2026,11,27))
        self.assertEqual(a['start_time'].hour, 1)
        self.assertEqual(b['start_time'].hour, 2)
        self.assertIn('2026-12-05 23:59:59 (北京时间)', e.format_summary(b))

    def test_local_midnight_and_month_boundary(self):
        self.write('# QDJOB_RUN timezone=Asia/Shanghai id=1-1\n'
                   + instance('2026-11-30 23:59:59,100','2026-12-01 00:01:00,100'))
        a, = e.parse_log_file(self.path, date(2026,11,30))
        self.assertEqual(a['duration'], timedelta(seconds=61))
        self.assertEqual(a['end_time'].date(), date(2026,12,1))
        self.assertEqual(e.parse_log_file(self.path, date(2026,12,1)), [])

    def test_legacy_explicit_local(self):
        self.write(instance('2026-11-27 00:17:00,000'))
        a, = e.parse_log_file(self.path, legacy_tz='Asia/Shanghai')
        self.assertEqual(a['start_time'].hour, 0)

    def test_host_tz_does_not_affect_results(self):
        self.write(instance('2026-11-26 17:41:16,658'))
        old = os.environ.get('TZ')
        try:
            values=[]
            for zone in ['UTC', 'Asia/Shanghai', 'America/Los_Angeles']:
                os.environ['TZ'] = zone
                time.tzset()
                values.append(e.format_summary(e.parse_log_file(self.path)[0]))
            self.assertEqual(len(set(values)), 1)
        finally:
            if old is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old
            time.tzset()

    def test_archive_rotation_and_idempotence(self):
        old = instance('2026-11-26 17:41:16,658')
        self.write(old)
        fresh = Path(self.tmp.name) / 'fresh'
        fresh.mkdir()
        (fresh/'qidian.log.2026-11-30').write_text(line('2026-11-30 23:59:00,000','QDjob程序启动')
                                                  + line('2026-11-30 23:59:01,000','开始处理用户: test'),encoding='utf-8')
        (fresh/'qidian.log').write_text(line('2026-12-01 00:01:00,000','任务[签到任务]执行完成: 签到成功'),encoding='utf-8')
        archive_logs(fresh,self.path,'Asia/Shanghai','1-1')
        once = self.path.read_bytes()
        archive_logs(fresh,self.path,'Asia/Shanghai','1-1')
        self.assertEqual(self.path.read_bytes(),once)
        self.assertTrue(once.startswith(old.encode()))
        a,b = e.parse_log_file(self.path)
        self.assertEqual(b['duration'], timedelta(minutes=2))
        self.assertEqual(b['users'][0]['tasks']['签到任务']['status'],'成功')

    def test_archive_diagnostic_does_not_change_prior_duration(self):
        self.write(instance('2026-11-26 17:41:16,658'))
        fresh = Path(self.tmp.name) / 'fresh'; fresh.mkdir()
        (fresh/'qidian.log').write_text(line('2026-11-27 02:00:00,000','diagnostic'),encoding='utf-8')
        with self.assertRaises(RuntimeError):
            archive_logs(fresh,self.path,'Asia/Shanghai','1-1')
        a, = e.parse_log_file(self.path)
        self.assertEqual(a['duration'],timedelta(0))
        self.assertIn('diagnostic',self.path.read_text())

    def test_archive_missing_file_preserves_history(self):
        self.write(instance('2026-11-26 17:41:16,658'))
        before=self.path.read_bytes()
        with self.assertRaises(RuntimeError):
            archive_logs(Path(self.tmp.name)/'missing',self.path,'Asia/Shanghai','1-1')
        self.assertEqual(self.path.read_bytes(),before)

    def test_legacy_marker_and_dry_run(self):
        raw=instance('2026-11-26 17:41:16,658',failure=True)
        first,rest=raw.split('\n',1)
        self.write(first+'\n'+line('2026-11-26 17:41:16,658','[NOTIFIED] old')+rest)
        old=self.path.read_bytes()
        with patch.object(e,'send_telegram') as tg, patch.object(e,'send_email_alert') as email:
            self.assertEqual(self.run_main('--send','--alert-email'),0)
            self.assertEqual(self.run_main('--include-notified'),0)
            tg.assert_not_called(); email.assert_not_called()
        self.assertEqual(old,self.path.read_bytes())

    def test_retry_across_date_only_failed_channel(self):
        self.write(instance('2026-11-26 17:41:16,658',failure=True))
        opts=['--send','--bot-token','fake','--chat-id','fake','--alert-email',
              '--smtp-user','fake','--smtp-password','fake','--email-to','fake']
        with patch.object(e,'send_telegram') as tg, patch.object(e,'send_email_alert',side_effect=OSError) as mail:
            self.assertEqual(self.run_main(*opts),1)
            tg.assert_called_once(); mail.assert_called_once()
        self.assertEqual(e.parse_log_file(self.path)[0]['channels'], {'tg'})
        # Later workflow has no day filter; retries only email for this historical instance.
        with patch.object(e,'send_telegram') as tg, patch.object(e,'send_email_alert') as mail:
            self.assertEqual(self.run_main(*opts),0)
            tg.assert_not_called(); mail.assert_called_once()
        self.assertEqual(e.parse_log_file(self.path)[0]['channels'], {'tg','email'})
        with patch.object(e,'send_telegram') as tg, patch.object(e,'send_email_alert') as mail:
            self.assertEqual(self.run_main(*opts),0)
            tg.assert_not_called(); mail.assert_not_called()

    def test_tg_failure_email_success(self):
        self.write(instance('2026-11-26 17:41:16,658',failure=True))
        with patch.object(e,'send_telegram',side_effect=OSError), patch.object(e,'send_email_alert'):
            self.assertEqual(self.run_main('--send','--bot-token','fake','--chat-id','fake','--alert-email',
                  '--smtp-user','fake','--smtp-password','fake','--email-to','fake'),1)
        self.assertEqual(e.parse_log_file(self.path)[0]['channels'], {'email'})

    def test_missing_credentials_not_marked(self):
        self.write(instance('2026-11-26 17:41:16,658',failure=True))
        with patch.dict(os.environ,{},clear=True), patch.object(e,'send_telegram') as tg:
            self.assertEqual(self.run_main('--send'),1)
            tg.assert_not_called()
        self.assertEqual(e.parse_log_file(self.path)[0]['channels'],set())

    def test_no_email_needed_for_success(self):
        self.write(instance('2026-11-26 17:41:16,658'))
        with patch.object(e,'send_telegram') as tg, patch.object(e,'send_email_alert') as mail:
            self.assertEqual(self.run_main('--send','--bot-token','fake','--chat-id','fake','--alert-email'),0)
            tg.assert_called_once();mail.assert_not_called()
        self.assertEqual(e.parse_log_file(self.path)[0]['channels'], {'tg'})

    def test_same_second_distinct_markers(self):
        self.write(instance('2026-11-26 17:41:16,658')+instance('2026-11-26 17:41:16,659'))
        a,b=e.parse_log_file(self.path)
        e.mark_notified(self.path,b,'tg')
        a,b=e.parse_log_file(self.path)
        self.assertEqual(a['channels'],set())
        self.assertEqual(b['channels'],{'tg'})

    def test_multiuser_and_retry(self):
        t='2026-11-26 17:41:16,658'
        self.write(instance(t,user='one',failure=True)
                   +line(t,'开始处理用户: two')
                   +line(t,'开始执行任务: 章节卡任务')
                   +line(t,'验证码处理失败: 测试')
                   +line(t,'任务[章节卡任务]第1次执行失败(任务未完成)，正在重试...')
                   +line(t,'任务[章节卡任务]执行完成: 任务已完成'))
        a,=e.parse_log_file(self.path)
        self.assertEqual([u['username'] for u in a['users']],['one','two'])
        self.assertEqual(len(e.alert_failures(a)),1)
        self.assertEqual(a['users'][1]['tasks']['章节卡任务']['status'],'成功')



if __name__=='__main__':
    unittest.main()
