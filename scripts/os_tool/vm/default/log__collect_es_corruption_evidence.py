#!/usr/bin/env python3
"""Collect ES shard corruption evidence from the Linux host running Elasticsearch."""

import argparse
from collections import deque
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile


UTC = timezone.utc
ES_ERRORS = (
    r'corrupt.?index|translog.?corrupt|checksum|codec footer|eofexception|failed to recover|'
    r'failed shard|failed to open (?:index|shard)|no_valid_shard_copy|'
    r'i/o error|input/output error|read-only file system|no space left on device'
)
KERNEL_ERRORS = (
    r'i/o error|buffer i/o|input/output error|blk_update_request|critical medium error|'
    r'nvme.*(?:timeout|reset|abort|error|offline)|ata[0-9].*(?:error|reset|failed)|'
    r'sd .*?(?:reset|offline|reject|sense key|medium error)|device.?mapper.*(?:error|fail)|'
    r'ext[234]-fs.*(?:error|abort|corrupt|read-only)|xfs.*(?:error|corrupt|shutdown)|'
    r'btrfs.*(?:error|corrupt|checksum)|zfs.*(?:error|fault)|md[0-9].*(?:degrad|fail)|'
    r'machine check|hardware error|edac.*(?:error|ecc)|out of memory|oom-kill|killed process'
)
POWER_EVENTS = r'systemd-shutdown|shutting down|reboot:|linux version|unexpected shutdown|power fail|on battery|ups.*(?:battery|power)|watchdog.*(?:reset|reboot)'
TIMESTAMP = re.compile(r'^(?:\[|\{\s*"@timestamp"\s*:\s*")?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)')
SENSITIVE = re.compile(r'(?i)("?(?:password|passwd|authorization|api[_-]?key|access[_-]?token|secret)"?\s*[:=]\s*).*$')


def run(command, timeout=15):
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors='replace', timeout=timeout)
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, '', f'命令超时（{timeout} 秒）'
    except OSError as error:
        return 1, '', str(error)


def parse_time(value):
    value = re.sub(r'([.,]\d{6})\d+', r'\1', value).replace(',', '.').replace('Z', '+00:00')
    value = re.sub(r'([+-]\d{2})(\d{2})$', r'\1:\2', value)
    fraction = re.search(r'\.\d{1,5}(?=[+-]|$)', value)
    if fraction:
        value = value[:fraction.start()] + fraction[0].ljust(7, '0') + value[fraction.end():]
    parsed = datetime.fromisoformat(value)
    # Elasticsearch log4j logs without a zone use the node's local time.
    return parsed.astimezone(UTC)


def redact(line):
    line = re.sub(r'(?i)(https?://)[^/\s@]+@', r'\1[redacted]@', line)
    line = SENSITIVE.sub(r'\1[redacted]', line)
    return line.rstrip()[:2500]


def log_detail(line):
    payload_start = line.find('{')
    if payload_start != -1:
        try:
            record = json.loads(line[payload_start:])
        except ValueError:
            pass
        else:
            if isinstance(record, dict) and 'message' in record:
                keys = ('@timestamp', 'log.level', 'elasticsearch.node.name', 'message',
                        'error.type', 'error.message', 'error.stack_trace')
                return '\n'.join(f'{key} {record[key]}' for key in keys if record.get(key))
    return line


def excerpts(lines, since, until, pattern):
    """Keep the first and newest matches, with timestamps from the originating record."""
    first, latest = [], deque(maxlen=30)
    timestamp = None
    timestamp_text = ''
    count = 0
    for line in lines:
        match = TIMESTAMP.search(line[:180])
        if match:
            try:
                timestamp = parse_time(match[1])
            except ValueError:
                timestamp = None
            timestamp_text = match[1]
        if not pattern.search(line) or (timestamp is not None and not since <= timestamp <= until):
            continue
        detail = '\n'.join(redact(part) for part in log_detail(line).splitlines()[:18])
        detail = f'[{timestamp_text or "时间未知"}] {detail}'
        count += 1
        if len(first) < 15:
            first.append(detail)
        else:
            latest.append(detail)
    omitted = count - len(first) - len(latest)
    if omitted:
        first.append(f'… 中间另有 {omitted} 条匹配 …')
    return count, first + list(latest)


def save_command(report, label, command, timeout=15):
    code, output, error = run(command, timeout=timeout)
    report.write(f'\n--- {label} ---\n')
    if output:
        report.write('\n'.join(redact(line) for line in output.splitlines()) + '\n')
    if code:
        # smartctl uses exit bits for hardware findings as well as command failures.
        report.write(f'[命令退出码 {code}] {redact(error)}\n')
    elif not output:
        report.write('无记录。\n')
    return code, output


def save_excerpts(report, name, lines, since, until, pattern):
    count, matches = excerpts(lines, since, until, pattern)
    report.write(f'\n--- {name}（匹配 {count} 条）---\n')
    if matches:
        report.write('\n'.join(matches) + '\n')
    return count


def main():
    parser = argparse.ArgumentParser(description='在 ES 节点收集分片损坏排查证据')
    parser.add_argument('--since', help='开始时间，默认最近 7 天，格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS')
    parser.add_argument('--until', help='结束时间，默认现在，时间默认按系统时区解释')
    parser.add_argument('--container', action='append', default=[], help='指定 Elasticsearch Docker 容器，可重复')
    parser.add_argument('--es-log', type=Path, action='append', default=[], help='额外的 ES 日志文件或目录，可重复')
    parser.add_argument('--data-path', type=Path, action='append', default=[], help='额外的 ES 数据目录，可重复')
    parser.add_argument('--device', type=Path, action='append', default=[], help='指定物理磁盘读取 SMART，例如 /dev/sda，可重复')
    args = parser.parse_args()
    now = datetime.now(UTC)
    try:
        since = parse_time(args.since) if args.since else now - timedelta(days=7)
        until = parse_time(args.until) if args.until else now
    except ValueError:
        parser.error('无法解析时间，请使用 YYYY-MM-DD HH:MM:SS 或带时区的 ISO 8601 时间')
    if since >= until:
        parser.error('开始时间必须早于结束时间')
    for device in args.device:
        if not device.is_absolute() or not device.is_block_device() or Path('/dev') not in device.resolve().parents:
            parser.error(f'{device} 必须是 /dev 下的块设备')

    print('==================== ES 分片损坏证据采集 ====================', flush=True)
    print('1. ES 服务、容器和损坏日志\n2. 内核、重启和供电事件\n3. 数据目录、磁盘和可选 SMART', flush=True)
    es_pattern = re.compile(ES_ERRORS, re.I)
    window = ['--since', f'@{int(since.timestamp())}', '--until', f'@{int(until.timestamp())}']
    journal = ['journalctl', '--no-pager', '--utc', '-o', 'short-iso-precise']
    data_paths = {Path('/var/lib/elasticsearch'), *args.data_path}
    log_paths = {Path('/var/log/elasticsearch'), *args.es_log}
    sources = set()
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', buffering=1,
                                     prefix='es-corruption-', suffix='.txt', delete=False) as report:
        report.write('Elasticsearch 分片损坏排查报告\n')
        report.write(f'主机 {socket.gethostname()}\n采集范围 UTC {since.isoformat()} 至 {until.isoformat()}\n')
        report.write(f'本机时区 {datetime.now().astimezone():%Z %z}\n')
        report_path = report.name

        print('\n── 1. Elasticsearch 日志 ──', flush=True)
        save_command(report, 'ES systemd 服务状态', ['systemctl', 'show', 'elasticsearch.service', '-p',
                     'LoadState,ActiveState,ActiveEnterTimestamp,ExecMainStartTimestamp,ExecMainExitTimestamp,Result,NRestarts'])
        code, output, error = run([*journal, '-u', 'elasticsearch.service', *window, '-g', '(?i)' + ES_ERRORS, '-n', '300'])
        if save_excerpts(report, 'ES journal（最近 300 条匹配内）', output.splitlines(), since, until, es_pattern):
            sources.add('ES journal')
        if code and error:
            report.write(f'[journal 退出码 {code}] {redact(error.splitlines()[0])}\n')

        if shutil.which('docker'):
            code, running, error = run(['docker', 'ps', '-a', '--format', '{{.Names}}\t{{.Image}}'])
            containers = set(args.container)
            if code == 0:
                for row in running.splitlines():
                    name, _, image = row.partition('\t')
                    if 'elasticsearch' in image.lower() or 'elasticsearch' in name.lower():
                        containers.add(name)
            else:
                report.write(f'\nDocker 容器查询失败 {redact(error)}\n')
            for name in sorted(containers):
                if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', name):
                    report.write('跳过格式无法识别的容器名称。\n')
                    continue
                template = ('name={{.Name}} driver={{.HostConfig.LogConfig.Type}} '
                            'restarts={{.RestartCount}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}} '
                            'started={{.State.StartedAt}} finished={{.State.FinishedAt}}\n'
                            '{{range .Mounts}}{{println .Destination .Source}}{{end}}')
                _, mounts = save_command(report, f'Docker 容器 {name} 状态与挂载',
                                         ['docker', 'inspect', '--type', 'container', '--format', template, name])
                for row in mounts.splitlines()[1:]:
                    destination, _, source = row.partition(' ')
                    if source and destination == '/usr/share/elasticsearch/data':
                        data_paths.add(Path(source))
                    elif source and destination == '/usr/share/elasticsearch/logs':
                        log_paths.add(Path(source))
                code, logs, stderr = run(['docker', 'logs', '--timestamps', '--tail', '12000',
                                          '--since', since.isoformat(), '--until', until.isoformat(), name], timeout=25)
                rows = (logs + '\n' + stderr).splitlines()
                # Docker returns stdout and stderr separately. Merge the timestamped streams.
                rows.sort(key=lambda row: row.split(' ', 1)[0])
                if save_excerpts(report, f'Docker {name}（最近 12000 行内）', rows, since, until, es_pattern):
                    sources.add('Docker 日志')
                if code:
                    report.write(f'[Docker 日志退出码 {code}] {redact(stderr.splitlines()[-1]) if stderr else ""}\n')
        elif args.container:
            report.write('\n未找到 docker 命令，未读取指定容器。\n')

        files = {}
        for path in sorted(log_paths):
            try:
                if path.is_file():
                    files[path] = path.stat().st_mtime
                elif path.is_dir():
                    for file in path.iterdir():
                        if file.name.endswith(('.log', '.log.gz', '_server.json', '_server.json.gz')) and file.is_file():
                            files[file] = file.stat().st_mtime
            except OSError as error:
                report.write(f'扫描 {path} 失败 {redact(str(error))}\n')
        # Check file contents against the time window, including copied or rotated logs.
        candidates = sorted(files, key=files.get, reverse=True)
        report.write(f'\nES 文件日志候选 {len(candidates)} 个，最多读取最新 12 个，支持 .gz。\n')
        for path in candidates[:12]:
            try:
                open_file = gzip.open if path.suffix == '.gz' else open
                with open_file(path, 'rt', encoding='utf-8', errors='replace') as source:
                    if save_excerpts(report, str(path), source, since, until, es_pattern):
                        sources.add('ES 文件日志')
            except (OSError, EOFError) as error:
                report.write(f'读取 {path} 失败 {redact(str(error))}\n')

        print('── 2. 内核异常、启动和关机记录 ──', flush=True)
        save_command(report, '可用的 journal 启动记录', ['journalctl', '--list-boots', '--no-pager', '--utc'])
        save_command(report, '内核存储、文件系统、内存异常（最多 150 条，包含可查询的旧启动）',
                     [*journal, *window, '_TRANSPORT=kernel', '-g', '(?i)' + KERNEL_ERRORS, '-n', '150'])
        save_command(report, '重启、关机、供电及 UPS 事件（最多 100 条）',
                     [*journal, *window, '-g', '(?i)' + POWER_EVENTS, '-n', '100'])
        if shutil.which('last'):
            save_command(report, 'wtmp 重启和关机记录（最近 25 条）', ['last', '-x', '-F', '-n', '25', 'reboot', 'shutdown'])

        print('── 3. 数据目录及底层设备 ──', flush=True)
        save_command(report, '块设备与文件系统（当前）', ['lsblk', '-o', 'NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT,MODEL,ROTA'])
        for path in sorted(data_paths):
            if path.is_dir():
                save_command(report, f'数据路径 {path} 的挂载', ['findmnt', '-T', str(path), '-o', 'TARGET,SOURCE,FSTYPE'])
                save_command(report, f'数据路径 {path} 的磁盘空间', ['df', '-hT', '--', str(path)])
        if args.device and shutil.which('smartctl'):
            for device in args.device:
                save_command(report, f'{device} 的 SMART 健康、属性及错误日志', ['smartctl', '-H', '-A', '-l', 'error', str(device)])
        else:
            report.write('\nSMART 未采集。可用 --device 指定物理磁盘，需系统已有 smartctl。\n')

        report.write('\n==================== 采集结论 ====================\n')
        matched = '、'.join(sorted(sources)) if sources else '未匹配到 ES 损坏或恢复记录'
        report.write(f'ES 证据来源 {matched}\n')
        report.write('日志可能因轮转、权限、容器日志配置或非持久化 journal 而缺失。旧启动缺少关机记录时，仍需核对宿主机、UPS 或硬件日志。\n')

    print('\n==================== 采集完成 ====================')
    print(f'报告文件 {report_path}')
    print('请先核对报告内容，再发送报告文件。')


if __name__ == '__main__':
    main()
