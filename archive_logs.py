#!/usr/bin/env python3
"""Archive only fresh QDjob logs, preserving all old bytes and time-zone provenance."""
import argparse
import re
from pathlib import Path
from zoneinfo import ZoneInfo
from extract_logs import atomic_write, read_text, is_start


def archive_logs(source_dir, target, source_timezone, run_id):
    source_dir, target = Path(source_dir), Path(target)
    ZoneInfo(source_timezone)
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', run_id):
        raise ValueError('Invalid run ID')
    boundary = f'# QDJOB_RUN timezone={source_timezone} id={run_id}'
    previous = read_text(target) if target.exists() else ''
    if boundary in previous.splitlines():
        print('本次运行已归档，不重复追加。')
        return
    # Python TimedRotatingFileHandler uses YYYY-MM-DD suffixes; chronological order is essential.
    files = sorted(p for p in source_dir.glob('qidian.log.*')
                   if p.is_file() and re.fullmatch(r'qidian\.log\.\d{4}-\d{2}-\d{2}', p.name))
    active = source_dir / 'qidian.log'
    if active.is_file():
        files.append(active)
    chunks = [read_text(p) for p in files]
    fresh = ''.join(c + ('\n' if c and not c.endswith('\n') else '') for c in chunks)
    if not fresh.strip():
        raise RuntimeError('本次 QDjob 未产生任何日志，历史日志保持不变')
    if previous and not previous.endswith('\n'):
        previous += '\n'
    atomic_write(target, previous + boundary + '\n' + fresh)
    if not any(is_start(line) for line in fresh.splitlines()):
        # Retain diagnostics but fail the workflow; boundary prevents attaching to an older run.
        raise RuntimeError('已归档诊断日志，但本次没有 QDjob 启动记录')
    print(f'已归档本次日志（{len(files)} 个文件），来源时区 {source_timezone}。')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('source_dir')
    p.add_argument('target')
    p.add_argument('--timezone', required=True)
    p.add_argument('--run-id', required=True)
    a = p.parse_args()
    archive_logs(a.source_dir, a.target, a.timezone, a.run_id)
