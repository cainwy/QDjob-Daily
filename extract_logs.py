#!/usr/bin/env python3
"""QDjob log summaries. Untagged historical logs default to UTC; output dates are Beijing dates."""
import argparse
import json
import os
import re
import smtplib
import ssl
import sys
import tempfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo('Asia/Shanghai')
TASKS = ["每周自动兑换章节卡", "签到任务", "激励碎片任务", "章节卡任务",
         "游戏中心任务", "每日抽奖任务", "章节卡信息推送"]
KNOWN_TASKS = set(TASKS) | {'广告加点任务', '天降福利任务', '阅读时长上报'}
PREFIX = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) - Qidian - [A-Z]+ - (.*)$')
BOUNDARY = re.compile(r'^# QDJOB_RUN timezone=([^ ]+) id=([^ ]+)$')
START = 'QDjob程序启动'
LEGACY = '[NOTIFIED]'
CHANNEL_MARKERS = {'tg': '[NOTIFIED:TG]', 'email': '[NOTIFIED:EMAIL]'}


def get_beijing_date():
    return datetime.now(BEIJING).date()


def parse_timestamp(line, source_tz=timezone.utc):
    m = PREFIX.match(line)
    if m:
        return datetime.strptime(m[1], '%Y-%m-%d %H:%M:%S,%f').replace(tzinfo=source_tz)
    return None


def bj_text(ts):
    return ts.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S') + ' (北京时间)'


def atomic_write(path, content):
    """Replace the file atomically, including when inserting notification markers."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_text(path):
    with open(path, encoding='utf-8', newline='') as f:
        return f.read()


def is_start(line):
    m = PREFIX.match(line)
    return bool(m and m[2].startswith(START))


def split_instances(text, legacy_tz='UTC'):
    """Split by actual startup and explicit run boundaries, never by calendar day."""
    zone = ZoneInfo(legacy_tz)
    instances = []
    current = None
    for idx, line in enumerate(text.splitlines(keepends=True)):
        boundary = BOUNDARY.fullmatch(line.rstrip('\r\n'))
        if boundary:
            current = None
            zone = ZoneInfo(boundary[1])
            continue
        if is_start(line):
            current = dict(index=len(instances), line_index=idx, raw_start=line,
                           zone=zone, lines=[])
            instances.append(current)
        if current is not None:
            current['lines'].append(line)
    return instances


def new_user(username):
    return dict(username=username, tasks=dict.fromkeys(TASKS), chapter_balance='',
                chapter_expire='', login_failed=False)


def parse_user_lines(lines, zone):
    """Keep each user's task results separate and keep only final task outcomes."""
    users = {}
    user = None
    active_task = None
    captcha_seen = False
    for line in lines:
        m = PREFIX.match(line)
        msg = m[2] if m else line.strip()
        if msg.startswith((LEGACY, *CHANNEL_MARKERS.values())):
            continue
        name = re.search(r'^开始处理用户:\s*(.+)$', msg)
        if name:
            user = users.setdefault(name[1].strip(), new_user(name[1].strip()))
            active_task, captcha_seen = None, False
            continue
        # Older logs can lack the explicit user-start line. The first user tag is a fallback.
        if user is None:
            name = re.search(r'用户\s*\[([^\]]+)\]', msg)
            if name:
                user = users.setdefault(name[1], new_user(name[1]))
            else:
                continue
        task_start = re.match(r'开始执行任务:\s*(.+)', msg)
        if task_start:
            active_task, captcha_seen = task_start[1].strip(), False
        if active_task and ('验证码' in msg) and ('失败' in msg or '跳过验证码处理' in msg):
            captcha_seen = True
        if ('登录已失效' in msg or '因未登录强行停止' in msg
                or re.fullmatch(r'用户\s*\[[^\]]+\]未登录', msg)
                or '刷新cookies后福利中心仍登录失效' in msg):
            user['login_failed'] = True
        result = re.match(r'任务\[([^\]]+)\]执行(完成|失败|异常)(.*)', msg)
        special = re.match(r'任务\[([^\]]+)\](因验证码(?:中断|失败)|因未登录(?:强行停止所有任务|中断|失败)|主动停止|返回格式错误|因接口超时终止)(.*)', msg)
        if result and result[1] in KNOWN_TASKS:
            task, state, reason = result[1], result[2], result[3].lstrip(':：，, ').strip()
            if state != '完成' and task == active_task and captcha_seen and '验证码' not in reason:
                reason = f'因验证码: {reason or "任务执行失败"}'
            user['tasks'][task] = {'status': '成功' if state == '完成' else '失败', 'reason': reason}
        elif special and special[1] in KNOWN_TASKS:
            task, kind = special[1], special[2]
            reason = special[3].lstrip(':：，, ').strip()
            user['tasks'][task] = {'status': '失败', 'reason': f'{kind}: {reason}'.rstrip(': ')}
        balance = re.search(r'章节卡余额:\s*[^\s]+\s*\(共\d+张\)', msg)
        if balance:
            user['chapter_balance'] = balance[0]
        expire = re.search(r'(最快过期:\s*.*?,\s*过期时间:\s*)(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', msg)
        if expire:
            ts = datetime.strptime(expire[2], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone)
            user['chapter_expire'] = expire[1] + bj_text(ts)
        if '当前账号没有章节卡' in msg:
            user['chapter_balance'] = '当前账号没有章节卡'
            user['chapter_expire'] = ''
    if not users:
        users['unknown'] = new_user('unknown')
    for u in users.values():
        if u['login_failed']:
            for task in TASKS:
                if u['tasks'][task] is None:
                    u['tasks'][task] = {'status': '失败', 'reason': '未登录中断（未执行）'}
    return list(users.values())


def parse_log_file(file_path, filter_date=None, legacy_tz='UTC'):
    result = []
    for inst in split_instances(read_text(file_path), legacy_tz):
        zone, lines = inst['zone'], inst['lines']
        start = parse_timestamp(lines[0], zone)
        if filter_date is not None and start.astimezone(BEIJING).date() != filter_date:
            continue
        channels = set()
        end = start
        for line in lines:
            m = PREFIX.match(line)
            if not m:
                continue
            msg = m[2]
            if msg.startswith(LEGACY):
                # Old marker cannot distinguish channels. Do not resend old history automatically.
                channels.update(CHANNEL_MARKERS)
                continue
            marker = next((c for c, mark in CHANNEL_MARKERS.items() if msg.startswith(mark)), None)
            if marker:
                channels.add(marker)
                continue
            ts = parse_timestamp(line, zone)
            if ts is not None:
                end = ts
        inst.update(start_time=start.astimezone(BEIJING), end_time=end.astimezone(BEIJING),
                    duration=end.astimezone(timezone.utc) - start.astimezone(timezone.utc),
                    channels=channels, users=parse_user_lines(lines, zone))
        result.append(inst)
    return result


def format_summary(inst):
    seconds = int(inst['duration'].total_seconds())
    hours, rem = divmod(seconds, 3600)
    minutes, sec = divmod(rem, 60)
    duration = f'{hours}h{minutes:02d}m{sec:02d}s' if hours else f'{minutes}m{sec:02d}s'
    lines = [f"📅 运行时间: {bj_text(inst['start_time'])}",
             f"⏱️ 总耗时: {duration}"]
    for u in inst['users']:
        lines.extend([f"👤 用户: {u['username']}", '📋 任务执行结果:'])
        for task, info in u['tasks'].items():
            if info is None:
                lines.append(f'  • {task}: ⚪ 未执行')
            elif info['status'] == '成功':
                lines.append(f'  • {task}: ✅ 成功')
            else:
                lines.append(f"  • {task}: ❌ 失败 ({info['reason'] or '未知原因'})")
        if u['chapter_balance'] or u['chapter_expire']:
            lines.append('📚 章节卡信息:')
            lines.extend(f'  {s}' for s in (u['chapter_balance'], u['chapter_expire']) if s)
        else:
            lines.append('📚 章节卡信息: 无')
    return '\n'.join(lines)


def alert_failures(inst):
    failures = []
    for u in inst['users']:
        for task, info in u['tasks'].items():
            if info and info['status'] == '失败' and any(k in info['reason'] for k in ('验证码', '未登录')):
                failures.append(dict(time=bj_text(inst['start_time']), username=u['username'],
                                     task=task, reason=info['reason']))
    return failures


def mark_notified(path, inst, channel, legacy_tz='UTC'):
    """Match an instance by ordinal and exact raw startup line (including milliseconds)."""
    text = read_text(path)
    all_instances = split_instances(text, legacy_tz)
    current = all_instances[inst['index']]
    if current['raw_start'].rstrip('\r\n') != inst['raw_start'].rstrip('\r\n'):
        raise RuntimeError('日志在通知期间发生变化，拒绝写入错误实例')
    mark = CHANNEL_MARKERS[channel]
    if any((m := PREFIX.match(l)) and m[2].startswith((LEGACY, mark)) for l in current['lines']):
        return
    raw_ts = PREFIX.match(current['raw_start'])[1]
    marker = f'{raw_ts} - Qidian - INFO - {mark} 通知服务已接受, 通知时间: {bj_text(datetime.now(BEIJING))}\n'
    lines = text.splitlines(keepends=True)
    pos = current['line_index']
    if not lines[pos].endswith(('\n', '\r')):
        lines[pos] += '\n'
    lines.insert(pos + 1, marker)
    atomic_write(path, ''.join(lines))
    inst['channels'].add(channel)


def send_telegram(text, bot_token, chat_id):
    # Plain text avoids HTML errors caused by unescaped log content; split oversized summaries.
    # 1800 Python characters also stays below 4096 UTF-16 units, including emoji.
    for offset in range(0, len(text), 1800):
        data = json.dumps({'chat_id': chat_id, 'text': text[offset:offset + 1800]}).encode()
        req = Request(f'https://api.telegram.org/bot{bot_token}/sendMessage', data=data,
                      headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urlopen(req, timeout=30) as resp:
                if not json.load(resp).get('ok'):
                    raise RuntimeError('Telegram API 未确认发送成功')
        except HTTPError as exc:
            raise RuntimeError(f'Telegram HTTP {exc.code}') from None
        except URLError:
            raise RuntimeError('Telegram 网络请求失败') from None


def send_email_alert(failed_tasks, smtp_user, smtp_password, email_to):
    msg = EmailMessage()
    msg['Subject'] = f"QDjob 验证码/登录失败报警 - {bj_text(datetime.now(BEIJING))}"
    msg['From'], msg['To'] = smtp_user, email_to
    lines = ['以下任务因验证码或登录问题执行失败：']
    for f in failed_tasks:
        lines.extend(['', f"时间: {f['time']}", f"用户: {f['username']}",
                      f"任务: {f['task']}", f"失败原因: {f['reason']}"])
    msg.set_content('\n'.join(lines))
    with smtplib.SMTP_SSL('smtp.163.com', 465, timeout=30, context=ssl.create_default_context()) as server:
        server.login(smtp_user, smtp_password)
        if server.send_message(msg):
            raise RuntimeError('SMTP 拒绝收件人')


def main(argv=None):
    parser = argparse.ArgumentParser(description='提取 QDjob 日志摘要并推送（统一北京时间）')
    parser.add_argument('log_file')
    parser.add_argument('--today-only', action='store_true', help='按实例启动的北京时间筛选今天')
    parser.add_argument('--date', type=date.fromisoformat, help='按实例启动的北京时间筛选 YYYY-MM-DD')
    parser.add_argument('--log-timezone', default='UTC', help='无时区标记的历史日志来源时区，默认 UTC')
    parser.add_argument('--include-notified', action='store_true', help='只预览：包括历史已通知实例')
    parser.add_argument('--send', action='store_true')
    parser.add_argument('--bot-token', default=os.getenv('BOTTOKEN'))
    parser.add_argument('--chat-id', default=os.getenv('CHATID'))
    parser.add_argument('--alert-email', action='store_true')
    parser.add_argument('--smtp-user', default=os.getenv('SMTP_USER'))
    parser.add_argument('--smtp-password', default=os.getenv('SMTP_PASSWORD'))
    parser.add_argument('--email-to', default=os.getenv('EMAIL_TO'))
    parser.add_argument('--state-file', help='兼容旧参数；状态仍保存在日志内，不读取此文件')
    args = parser.parse_args(argv)
    if args.include_notified and (args.send or args.alert_email):
        parser.error('--include-notified 只能用于本地预览')
    target = args.date or (get_beijing_date() if args.today_only else None)
    instances = parse_log_file(args.log_file, target, args.log_timezone)
    if not instances:
        print('未找到匹配的日志实例。')
        return 0
    failed = False
    dry_run = not (args.send or args.alert_email)
    attempted = 0
    for inst in instances:
        failures = alert_failures(inst)
        tg_pending = 'tg' not in inst['channels']
        email_pending = bool(failures) and 'email' not in inst['channels']
        if dry_run:
            if args.include_notified or tg_pending or email_pending:
                print(format_summary(inst), '\n')
            continue
        for channel, needed, config, sender in (
            ('tg', args.send and tg_pending, (args.bot_token, args.chat_id),
             lambda: send_telegram(format_summary(inst), args.bot_token, args.chat_id)),
            ('email', args.alert_email and email_pending, (args.smtp_user, args.smtp_password, args.email_to),
             lambda: send_email_alert(failures, args.smtp_user, args.smtp_password, args.email_to)),
        ):
            if not needed:
                continue
            attempted += 1
            if not all(config):
                print(f'错误：{channel} 通知配置不完整，保留待通知状态。', file=sys.stderr)
                failed = True
                continue
            try:
                sender()
                mark_notified(args.log_file, inst, channel, args.log_timezone)
                print(f'{channel}: {bj_text(inst["start_time"])} 通知服务已接受并写入标记。')
            except Exception as exc:
                # Do not print arbitrary API exception contents: they may contain tokens or account data.
                print(f'{channel}: {bj_text(inst["start_time"])} 发送或保存标记失败 ({type(exc).__name__})。', file=sys.stderr)
                failed = True
    print(f'匹配 {len(instances)} 个实例；本次尝试 {attempted} 次渠道通知。')
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
