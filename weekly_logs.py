#!/usr/bin/env python3
"""Close Beijing-calendar weeks without cutting QDjob runs or losing notification state."""
import argparse
import hashlib
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import extract_logs as logs

ACTIVE = 'qidian.log'
ARCHIVE_NAME = re.compile(r'qidian\.log\.(\d{4}-\d{2}-\d{2})')
WEEK_HEADER = '# QDJOB_WEEK ending='


@dataclass
class Block:
    text: str
    zone: str
    run_id: Optional[str]
    start: Optional[datetime]
    first_time: Optional[datetime]

    def day(self, fallback):
        stamp = self.start or self.first_time
        return stamp.astimezone(logs.BEIJING).date() if stamp else fallback

    def render(self):
        # A moved untagged legacy run must not inherit a preceding run's local zone.
        if self.run_id is not None:
            return self.text
        digest = hashlib.sha256(self.text.encode('utf-8')).hexdigest()
        return f'# QDJOB_RUN timezone={self.zone} id=legacy-{digest}\n' + self.text


def sunday(day):
    return day + timedelta(days=6 - day.weekday())


def managed_archives(directory):
    """Only files with our explicit header are managed weekly logs, not old daily rotations."""
    result = {}
    for path in Path(directory).glob('qidian.log.*'):
        match = ARCHIVE_NAME.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        # Read bytes first: an old daily log need not be valid UTF-8 to be preserved.
        with path.open('rb') as stream:
            header = stream.readline().rstrip(b'\r\n')
        if not header.startswith(WEEK_HEADER.encode()):
            continue
        ending = date.fromisoformat(match[1])
        if header != (WEEK_HEADER + ending.isoformat()).encode() or ending.weekday() != 6:
            raise ValueError(f'周归档头与文件名不一致: {path.name}')
        result[ending] = path
    return dict(sorted(result.items()))


def blocks(text, legacy_tz='UTC'):
    """Keep raw lines, including diagnostics, multiline messages and notification markers.

    A tagged invocation is indivisible. Untagged history is divided at startup lines.
    A prefix with no startup is retained with its first timestamp (if available).
    """
    zone = legacy_tz
    tz = ZoneInfo(zone)
    run_id = None
    lines = []
    start = first = None
    result = []

    def flush():
        if lines:
            result.append(Block(''.join(lines), zone, run_id, start, first))

    for line in text.splitlines(keepends=True):
        boundary = logs.BOUNDARY.fullmatch(line.rstrip('\r\n'))
        startup = logs.is_start(line)
        if boundary or (startup and run_id is None and start is not None):
            flush()
            lines = []
            start = first = None
        if boundary:
            zone, run_id = boundary.groups()
            tz = ZoneInfo(zone)
        timestamp = logs.parse_timestamp(line, tz)
        if timestamp is not None and first is None:
            first = timestamp
        if startup and start is None:
            start = timestamp
        lines.append(line)
    flush()
    return result


def archive_blocks(path, legacy_tz):
    # Header is an archive-level marker, not a log record.
    text = logs.read_text(path)
    return blocks(text.partition('\n')[2], legacy_tz)


def find_run(active, run_id, legacy_tz='UTC'):
    """Find the invocation across active and managed weekly logs (not legacy rotations)."""
    active = Path(active)
    candidates = []
    if active.is_file():
        candidates.extend(b for b in blocks(logs.read_text(active), legacy_tz) if b.run_id == run_id)
    # Search exact provenance lines before fully parsing an archive.
    for path in managed_archives(active.parent).values():
        text = logs.read_text(path)
        if any((m := logs.BOUNDARY.fullmatch(line)) and m[2] == run_id for line in text.splitlines()):
            candidates.extend(b for b in blocks(text.partition('\n')[2], legacy_tz) if b.run_id == run_id)
    if len(candidates) > 1:
        raise RuntimeError('同一运行 ID 出现在多个日志段，拒绝重复归档')
    return candidates[0] if candidates else None


def concatenate(chunks):
    result = []
    for chunk in chunks:
        if not chunk:
            continue
        if result and not result[-1].endswith('\n'):
            result.append('\n')
        result.append(chunk)
    return ''.join(result)


def preserve_collision(path):
    """Move an old, non-managed daily rotation out of the weekly filename namespace."""
    directory = path.parent / 'legacy'
    directory.mkdir(exist_ok=True)
    target = directory / path.name
    suffix = 0
    while target.exists() or target.is_symlink():
        suffix += 1
        target = directory / f'{path.name}.{suffix}'
    # Do not replace an existing legacy file; the workflow serializes writers.
    path.rename(target)
    print(f'旧轮转文件已保留到 legacy/{target.name}，不自动导入或补发。')


def rotate_weekly(active, run_id, legacy_tz='UTC'):
    """Close completed weeks and the week of an actual Sunday invocation.

    Use the recorded Beijing start date, not the UTC schedule or processing time.
    On a missed Sunday, the next successful archive operation closes older weeks.
    Same-Sunday re-runs append to the existing weekly archive.
    Raw logs must be committed before this multi-file operation, and its changes
    must be committed together only on success.
    """
    active = Path(active)
    if active.name != ACTIVE:
        raise ValueError('周归档要求活动文件名为 qidian.log')
    run = find_run(active, run_id, legacy_tz)
    if run is None or run.start is None:
        raise RuntimeError('找不到本次运行的启动记录，无法确定归档日期')
    run_day = run.start.astimezone(logs.BEIJING).date()
    run_sunday = sunday(run_day)
    archives = managed_archives(active.parent)
    if not active.is_file():
        print('本次运行已位于周归档中，无活动日志需要轮转。')
        return

    source = logs.read_text(active)
    groups, remaining = {}, []
    for block in blocks(source, legacy_tz):
        ending = sunday(block.day(run_day))
        close = ending < run_sunday or (ending == run_sunday and run_day.weekday() == 6)
        if close or ending in archives:
            groups.setdefault(ending, []).append(block)
        else:
            remaining.append(block)
    if not groups:
        print(f'北京时间 {run_day}：保留本周活动日志。')
        return

    # Build every replacement before mutating anything. Old daily rotations may
    # share the same name: preserve them separately rather than overwrite/import.
    plan = []
    for ending, items in sorted(groups.items()):
        target = active.with_name(f'{ACTIVE}.{ending.isoformat()}')
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RuntimeError(f'归档路径不是普通文件: {target.name}')
        old = logs.read_text(archives[ending]) if ending in archives else f'{WEEK_HEADER}{ending.isoformat()}\n'
        existing_ids = {b.run_id for b in archive_blocks(target, legacy_tz)} if ending in archives else set()
        new_ids = set()
        rendered = []
        for block in items:
            chunk = block.render()
            identifier = logs.BOUNDARY.fullmatch(chunk.splitlines()[0])[2]
            if identifier in existing_ids or identifier in new_ids:
                raise RuntimeError(f'发现重复的运行标识，保留原始日志: {target.name}')
            new_ids.add(identifier)
            rendered.append(chunk)
        plan.append((target, target.exists() and ending not in archives, concatenate([old, *rendered])))

    # Weekly files contain original raw records, with provenance and channel marks.
    # Git's final commit is the transaction boundary across these files.
    for target, collision, content in plan:
        if collision:
            preserve_collision(target)
        logs.atomic_write(target, content)
        print(f'已更新周归档 {target.name}')
    if remaining:
        logs.atomic_write(active, concatenate(b.render() for b in remaining))
    else:
        active.unlink()
        print('本周活动日志已关闭；下一次新周运行将创建 qidian.log。')


def notify_directory(directory, log_timezone='UTC', options=()):
    """Retry only pending channels in all managed weekly logs and the active log."""
    directory = Path(directory)
    paths = list(managed_archives(directory).values())
    active = directory / ACTIVE
    if active.is_file():
        paths.append(active)
    failed = False
    for path in paths:
        print(f'处理日志: {path.name}')
        try:
            status = logs.main([str(path), '--log-timezone', log_timezone, *options])
            failed |= bool(status)
        except Exception as exc:
            # Do not expose log content or credentials through unexpected exceptions.
            print(f'{path.name}: 日志处理失败 ({type(exc).__name__})', file=sys.stderr)
            failed = True
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    rotate = sub.add_parser('rotate')
    rotate.add_argument('active')
    rotate.add_argument('--run-id', required=True)
    rotate.add_argument('--log-timezone', default='UTC')
    notify = sub.add_parser('notify')
    notify.add_argument('directory')
    notify.add_argument('--log-timezone', default='UTC')
    notify.add_argument('--send', action='store_true')
    notify.add_argument('--alert-email', action='store_true')
    notify.add_argument('--include-notified', action='store_true')
    notify.add_argument('--today-only', action='store_true')
    notify.add_argument('--date', type=date.fromisoformat)
    args = parser.parse_args(argv)
    if args.command == 'rotate':
        rotate_weekly(args.active, args.run_id, args.log_timezone)
        return 0
    if args.include_notified and (args.send or args.alert_email):
        parser.error('--include-notified 只能用于本地预览')
    options = [flag for flag in ('--send', '--alert-email', '--include-notified', '--today-only')
               if getattr(args, flag[2:].replace('-', '_'))]
    if args.date:
        options += ['--date', args.date.isoformat()]
    return notify_directory(args.directory, args.log_timezone, options)


if __name__ == '__main__':
    sys.exit(main())
