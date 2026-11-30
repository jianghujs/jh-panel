#!/usr/bin/env python3
"""Check host status collection, Filebeat 8.x and Elasticsearch delivery."""

import argparse
import base64
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from glob import glob
import json
import os
from pathlib import Path
import re
import signal
import ssl
from stat import S_ISREG
import subprocess
import sys
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request


STATUS_PATTERN = 'host-*-system-status-*.json'
DATA_DIRS = (
    Path('/home/ansible_user/jh-monitor-data'),
    Path('/home/ansible/jh-monitor-data'),
)
CRON_FILE = Path('/etc/cron.d/jh-monitor-report-collector')
MAX_SAMPLE_AGE = 15 * 60
PROGRESS_INTERVAL = 8
BULK_DETAIL_MAX_GAP = 30
DEBUG_CAPTURE_SECONDS = 120
DEBUG_DROP_IN = Path('/run/systemd/system/filebeat.service.d/99-jh-monitor-es-capture.conf')
SEND_ERRORS = re.compile(
    r'failed to connect|failed to publish|cannot index|failed to index|error publishing|'
    r'dropping event|bulk.+(?:fail|reject|error)|failed to perform any bulk|mapper_parsing_exception|'
    r'document_parsing_exception|cluster_block_exception|es_rejected_execution_exception|'
    r'security_exception|pipeline.+(?:not exist|not found)', re.I,
)
BULK_ITEM_ERROR = re.compile(r'Bulk item insert failed \(i=\d+, status=(\d{3})\):\s*(.*)', re.I | re.S)
SHARD_REFERENCE = re.compile(r'^\[([a-z0-9._-]{1,200})\]\[(\d{1,9})\]')
SHARD_CORRUPTION = re.compile(r'corrupt_?index_?exception|translog_?corrupted_?exception', re.I)
MONITOR_DATA_STREAMS = 'host-debian-*,host-pve-*,host-monitor-task-event'
ANSI_STYLES = {'heading': '1;36', '正常': '1;32', '异常': '1;31', '待确认': '1;33'}


def style(text, kind):
    if not sys.stdout.isatty() or os.environ.get('NO_COLOR') or os.environ.get('TERM') == 'dumb':
        return text
    return f'\033[{ANSI_STYLES[kind]}m{text}\033[0m'


def section(title):
    print(f'\n{style("── " + title + " ──", "heading")}\n', flush=True)


def status_line(status, message):
    print(f'  {style(f"[{status}]", status)} {message}')


def shard_health_label(status):
    kind = {'green': '正常', 'yellow': '待确认', 'red': '异常'}.get(status)
    return style(status, kind) if kind else status


def report_cron():
    status, _ = run(['systemctl', 'is-active', '--quiet', 'cron.service'])
    try:
        entries = [line for line in CRON_FILE.read_text().splitlines()
                   if not line.lstrip().startswith('#') and 'report_collector.py' in line]
    except OSError:
        entries = []
    if entries and status == 0:
        schedule = ' '.join(entries[0].split()[:5])
        status_line('正常', f'cron 服务运行中，采集计划 {schedule}')
    elif entries:
        status_line('异常', '找到采集计划，cron.service 当前未运行')
    else:
        status_line('待确认', f'{CRON_FILE} 中未找到采集计划，可检查其他调度入口')
    return bool(entries) and status != 0


def run(command, timeout=10):
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors='replace', timeout=timeout, check=False,
        )
        return result.returncode, result.stdout.strip()
    except subprocess.TimeoutExpired:
        return 124, '命令执行超时'
    except OSError as error:
        return 1, str(error)


def filebeat_process():
    _, pid = run(['systemctl', 'show', '-p', 'MainPID', '--value', 'filebeat'])
    if not pid.isdecimal() or pid == '0':
        return None, {}

    process = Path('/proc') / pid
    try:
        arguments = (process / 'cmdline').read_bytes().decode(errors='replace').split(chr(0))
    except OSError:
        return None, {}

    paths = {}
    for index, argument in enumerate(arguments[:-1]):
        name, equals, value = argument.partition('=')
        if name in ('-c', '--c', '--path.config', '--path.data', '--path.home', '--path.logs'):
            paths['-c' if name == '--c' else name] = value if equals else arguments[index + 1]
    return process, paths


def open_status_files(process, selected):
    if process is None:
        return {}

    files = {}
    for fd in (process / 'fd').iterdir():
        try:
            path = fd.readlink()
            if path not in selected and not fnmatchcase(path.name, STATUS_PATTERN):
                continue
            info = (process / 'fdinfo' / fd.name).read_text()
            position = re.search(r'^pos:\s*(\d+)', info, re.MULTILINE)
            stat = fd.stat()
            if position:
                files[(stat.st_dev, stat.st_ino)] = (path, int(position[1]), stat.st_size)
        except FileNotFoundError:
            continue
    return files


def registry_offsets(registry):
    states = {}
    active = registry / 'active.dat'
    snapshot_name = Path(active.read_text().strip()).name if active.is_file() else ''
    if snapshot_name:
        snapshot = registry / snapshot_name
        for state in json.loads(snapshot.read_text()):
            states[state['_key']] = state

    with (registry / 'log.json').open() as records:
        for line in records:
            # The running service may still be writing the last record.
            if not line.endswith('\n'):
                break
            record = json.loads(line)
            key = record.get('k')
            if key is None:
                continue
            if record.get('v') is None:
                states.pop(key, None)
            else:
                states[key] = record['v']

    offsets = {}
    for state in states.values():
        identity = state.get('FileStateOS')
        offset = state.get('offset')
        if identity and isinstance(offset, int):
            offsets[(state.get('source'), (identity['device'], identity['inode']))] = offset
    return offsets


def last_event(path):
    code, line = run(['tail', '-n', '1', '--', str(path)])
    try:
        event = json.loads(line) if code == 0 else None
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def report_file(path, stat, event, opened, offsets):
    modified = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
    print(f'\n  {style("文件", "heading")}  {path}')
    print(f'    大小 {stat.st_size:,} 字节，最近写入 {modified}')
    if event is not None:
        print(f"    最后一行 JSON 有效，采集时间 {event.get('add_time', '无 add_time 字段')}")
    else:
        status_line('异常', '最后一行无法读取或不是 JSON 对象')

    identity = (stat.st_dev, stat.st_ino)
    entry = opened.get(identity)
    if entry:
        print(f'    Filebeat 已打开，当前文件读取位置 {entry[1]:,} / {entry[2]:,} 字节')
    else:
        print('    本次检查时 Filebeat 未打开该文件，读到 EOF 后也可能已关闭')

    if offsets is None:
        return
    offset = offsets.get((str(path), identity))
    if offset is None:
        print('    registry 暂无该文件的持久化偏移')
    elif offset <= stat.st_size:
        print(f'    registry 已持久化 {offset:,} / {stat.st_size:,} 字节')
    else:
        status_line('待确认', f'registry 偏移 {offset:,} 超过检查时的文件大小 {stat.st_size:,}，可复查文件是否被截断')


def print_output(output, kind=None):
    for line in output.splitlines()[-12:]:
        line = re.sub(r'(https?://)[^/\s@]+@', r'\1[redacted]@', line)
        print('    ' + (style(line, kind) if kind else line))


def config_block(config, key, indent=0):
    prefix = ' ' * indent
    lines = config.splitlines()
    for index, line in enumerate(lines):
        if line.rstrip() != prefix + key + ':':
            continue
        block = []
        for row in lines[index + 1:]:
            if row.strip() and not row.startswith((prefix + ' ', prefix + '- ')):
                break
            block.append(row)
        return '\n'.join(block)
    return ''


def scalar(value):
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        return json.loads(value)
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def config_value(config, key, indent=0):
    match = re.search(r'^' + ' ' * indent + re.escape(key) + r':[ \t]*(.+)$', config, re.MULTILINE)
    return scalar(match[1]) if match else ''


def input_reference(config, path, main_config, config_dir):
    filebeat = config_block(config, 'filebeat')
    external = config_block(config_block(filebeat, 'config', 2), 'inputs', 4)
    pattern = config_value(external, 'path', 6)
    sources = [(str(main_config), config_block(filebeat, 'inputs', 2), 2)]
    if pattern and config_value(external, 'enabled', 6) != 'false':
        pattern = pattern.replace('${path.config}', str(config_dir))
        for name in glob(str(config_dir / pattern)):
            try:
                sources.append((name, Path(name).read_text(), 0))
            except OSError:
                continue
    for name, content, indent in sources:
        for item in re.split(r'^' + ' ' * indent + r'- ', content, flags=re.M)[1:]:
            if config_value(item, 'enabled', indent + 2) == 'false':
                continue
            paths = config_block(item, 'paths', indent + 2)
            for pattern in re.findall(r'^\s*- +([^\n]+)$', paths, re.M):
                candidate = scalar(pattern.split(' #', 1)[0])
                if fnmatchcase(str(path), candidate):
                    return name
    return ''


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def es_request(connection, path, query=None, *, method=None, timeout=4, response_type=dict):
    opener, headers, endpoint = connection
    body = json.dumps(query).encode() if query is not None else None
    request = Request(endpoint + path, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            result = json.load(response)
        if isinstance(result, response_type):
            return result, None
    except HTTPError as error:
        code = error.code
        error.close()
        return None, code
    except (OSError, URLError, ValueError):
        pass
    return None, '连接失败、超时或响应无法解析'


def report_es_write_checks(connection, target):
    section('6. ES 写入端检查（只读）')
    if connection is None:
        print('  无法从 Filebeat 配置确定 ES 地址或当前写入目标。')
        return []
    print(f'  ES 地址 {connection[2]}，按当前 UTC 月份检查 {target}')
    index = quote(target, safe='')
    findings = []

    def check(label, path, missing=''):
        result, error = es_request(connection, path)
        if error in (401, 403):
            status_line('待确认', f'{label}返回 HTTP {error}，Filebeat 凭据无法读取此项。')
        elif error == 404 and missing:
            status_line('待确认', missing)
        elif error is not None:
            detail = f'HTTP {error}' if isinstance(error, int) else error
            status_line('待确认', f'{label}查询失败，{detail}。')
        return result

    streams = check('数据流元数据', f'/_data_stream/{index}?filter_path=data_streams.name,data_streams.indices.index_name',
                    '未找到同名数据流，继续检查同名索引或别名。')
    write_index = target
    if streams:
        for stream in streams.get('data_streams', []):
            backing = stream.get('indices', [])
            if stream.get('name') == target and backing:
                write_index = backing[-1]['index_name']
                print(f'  当前写入索引 {write_index}')
                break
    if write_index == target:
        aliases = check('写入别名', f'/_alias/{index}',
                        '未找到同名别名，继续按独立索引检查。')
        if aliases:
            alias_targets = {name: item['aliases'][target] for name, item in aliases.items()
                             if target in item.get('aliases', {})}
            for name, flags in alias_targets.items():
                if flags.get('is_write_index', len(alias_targets) == 1):
                    write_index = name
                    print(f'  别名的当前写入索引 {write_index}')
                    break

    health = check('目标分片', f'/_cluster/health/{quote(write_index, safe="")}?level=indices'
                   '&timeout=3s&filter_path=status,timed_out,indices.*.status,indices.*.unassigned_primary_shards',
                   '尚未解析到目标索引，需结合 Filebeat 日志判断是否创建失败。')
    if health:
        if health.get('timed_out'):
            status_line('待确认', 'ES 健康检查超时。')
        for name, details in health.get('indices', {}).items():
            pending = details.get('unassigned_primary_shards')
            status = details.get('status', '未知')
            if pending is None:
                print(f'  分片 {name}，状态 {shard_health_label(status)}')
            else:
                print(f'  分片 {name}，状态 {shard_health_label(status)}，未分配主分片 {pending}')
            if pending or status == 'red':
                findings.append(f'{name} 有主分片不可用')

    block_names = ('write', 'read_only', 'read_only_allow_delete')
    settings = check('目标索引写入限制', f'/{quote(write_index, safe="")}/_settings?flat_settings=true'
                     '&filter_path=*.settings.index.blocks.*', '目标索引不存在，无法核对索引级写入限制。')
    if settings is not None:
        blocked = False
        for name, details in settings.items():
            for block in block_names:
                if str(details.get('settings', {}).get(f'index.blocks.{block}', '')).lower() == 'true':
                    findings.append(f'{name} 启用了 index.blocks.{block}')
                    blocked = True
        if not blocked:
            print('  未检出目标索引的显式写入限制。')

    cluster = check('集群写入限制', '/_cluster/state/blocks?filter_path=blocks.global')
    if cluster is not None:
        global_blocks = cluster.get('blocks', {}).get('global', {})
        writes = [item.get('description', '未知限制') for item in global_blocks.values()
                  if 'write' in item.get('levels', [])]
        if writes:
            findings.extend(f'集群写入限制 {item}' for item in writes)
        else:
            print('  未检出集群级写入限制。')

    nodes = check('节点写入线程池', '/_nodes/stats/thread_pool?filter_path=_nodes.failed,nodes.*.name,'
                  'nodes.*.thread_pool.write,nodes.*.thread_pool.write_coordination')
    if nodes is not None:
        print('  线程池统计（拒绝为节点启动以来的累计次数）')
        if nodes.get('_nodes', {}).get('failed'):
            status_line('待确认', '部分节点未返回线程池统计。')
        for node in nodes.get('nodes', {}).values():
            for pool in ('write', 'write_coordination'):
                stats = node.get('thread_pool', {}).get(pool)
                if stats:
                    print(f'  {node.get("name", "未知节点")} {pool}，活动 {stats.get("active", "?")}，'
                          f'排队 {stats.get("queue", "?")}，累计拒绝 {stats.get("rejected", "?")}')
    for finding in findings:
        status_line('异常', finding)
    if not findings:
        print('  已返回的检查项中未确认 ES 写入阻塞。要定位具体批量失败，仍需对应的状态码或 ES 日志。')
    return findings


def es_connections(es):
    hosts = re.findall(r'^    - ([^\n]+)$', config_block(es, 'hosts', 4), re.MULTILINE)
    if not hosts:
        raise ValueError('导出配置中未找到 ES 地址')
    ssl_config = config_block(es, 'ssl', 4)
    proxy = config_value(es, 'proxy_url', 4)
    authorities = re.findall(r'^      - ([^\n]+)$', config_block(ssl_config, 'certificate_authorities', 6), re.M)
    if config_value(ssl_config, 'certificate', 6) or config_value(ssl_config, 'certificate_authorities', 6):
        raise ValueError('Filebeat 使用自定义 TLS 证书配置，无法自动复用查询连接')
    tls = ssl.create_default_context()
    try:
        for certificate in authorities:
            tls.load_verify_locations(cafile=scalar(certificate))
    except (OSError, ValueError):
        raise ValueError('无法加载 Filebeat 配置的 ES CA 证书')
    protocols = {'http': proxy, 'https': proxy} if proxy else None
    if config_value(es, 'proxy_disable', 4) == 'true':
        protocols = {}
    opener = build_opener(NoRedirect(), HTTPSHandler(context=tls), ProxyHandler(protocols))

    headers = {'Content-Type': 'application/json'}
    api_key = config_value(es, 'api_key', 4)
    username = config_value(es, 'username', 4)
    if api_key:
        headers['Authorization'] = 'ApiKey ' + base64.b64encode(api_key.encode()).decode()
    elif username:
        password = config_value(es, 'password', 4)
        headers['Authorization'] = 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()

    for host in hosts[:3]:
        endpoint = scalar(host)
        if '://' not in endpoint:
            protocol = config_value(es, 'protocol', 4) or 'http'
            endpoint = f'{protocol}://{endpoint}'
        parsed = urlsplit(endpoint)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None:
            continue
        port = parsed.port or 9200
        hostname = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
        prefix = (parsed.path.rstrip('/') or config_value(es, 'path', 4).rstrip('/')).strip('/')
        endpoint = f'{parsed.scheme}://{hostname}:{port}'
        if prefix:
            endpoint += '/' + prefix
        yield opener, headers, endpoint


def primary_allocation(connection, index, shard):
    return es_request(connection, '/_cluster/allocation/explain?filter_path=current_state,'
                      'can_allocate,allocate_explanation,unassigned_info.reason,unassigned_info.details,'
                      'node_allocation_decisions.node_name,node_allocation_decisions.deciders,'
                      'node_allocation_decisions.store.store_exception',
                      {'index': index, 'shard': shard, 'primary': True})


def shard_corruption(allocation):
    details = allocation.get('unassigned_info', {}).get('details')
    errors = [node.get('store', {}).get('store_exception') for node in allocation.get('node_allocation_decisions', [])]
    return SHARD_CORRUPTION.search(json.dumps([details, errors]))


def write_index_health(connection, index):
    result, error = es_request(connection, f'/_cluster/health/{quote(index, safe="")}?level=indices&timeout=3s'
                               '&filter_path=timed_out,indices.*.status,indices.*.unassigned_primary_shards')
    if error is not None or result.get('timed_out'):
        return None
    return result.get('indices', {}).get(index)


def batch_repair(config, allow_rollover):
    section('ES 数据流批量检查')
    print(f'  扫描范围 {MONITOR_DATA_STREAMS}')
    es = config_block(config_block(config, 'output'), 'elasticsearch', 2)
    path = f'/_data_stream/{MONITOR_DATA_STREAMS}?filter_path=data_streams.name,data_streams.indices.index_name'
    error = '没有可查询的 ES 地址'
    for connection in es_connections(es):
        data, error = es_request(connection, path, timeout=15)
        if error is None:
            break
    if error is not None or 'data_streams' not in data:
        status_line('异常', f'无法列出监控数据流（{error or "响应缺少数据流列表"}）。请核对 ES 地址和数据流读取权限。')
        return 1

    print(f'  Elasticsearch {connection[2]}')
    streams = {item['name']: item['indices'][-1]['index_name'] for item in data['data_streams'] if item.get('indices')}
    if not streams:
        status_line('待确认', '当前凭据可见范围内没有匹配的数据流。')
        return 0

    health, error = es_request(connection, f'/_cluster/health/{MONITOR_DATA_STREAMS}?level=indices&timeout=5s'
                               '&ignore_unavailable=true&allow_no_indices=true&expand_wildcards=open,hidden'
                               '&filter_path=timed_out,indices.*.status', timeout=15)
    if error is not None or health.get('timed_out') or 'indices' not in health:
        status_line('异常', '无法完整读取索引健康状态。请核对 ES 集群状态和监控权限。')
        return 1

    states = health['indices']
    candidates = {}
    unresolved = 0
    for name, index in sorted(streams.items()):
        state = states.get(index, {}).get('status')
        if state in ('green', 'yellow'):
            continue
        if state != 'red':
            status_line('待确认', f'{name} 的当前写入索引 {index} 未返回健康状态。')
            unresolved += 1
            continue
        rows, error = es_request(connection, f'/_cat/shards/{quote(index, safe="")}'
                                 '?format=json&h=shard,prirep,state', timeout=8, response_type=list)
        if error is not None:
            status_line('待确认', f'{name} 的当前写入索引 {index} 为 red，无法读取分片。')
            unresolved += 1
            continue
        primaries = [int(row['shard']) for row in rows if row.get('prirep') == 'p' and row.get('state') == 'UNASSIGNED']
        for shard in primaries:
            allocation, error = primary_allocation(connection, index, shard)
            if error is None and allocation.get('current_state') == 'unassigned' and (
                allocation.get('can_allocate') == 'no_valid_shard_copy' or shard_corruption(allocation)
            ):
                candidates[name] = (index, shard)
                status_line('异常', f'{name} 的当前写入索引 {index}，主分片 {shard} 损坏或没有有效副本。')
                break
        if name not in candidates:
            status_line('待确认', f'{name} 的当前写入索引为 red，检查分片分配原因。')
            unresolved += 1

    section('批量检查结论')
    print(f'  已检查 {len(streams)} 个数据流，可切换写入 {len(candidates)} 个，待核对 {unresolved} 个。')
    if not candidates:
        return 0
    if not allow_rollover or not sys.stdin.isatty():
        print('  如需集中切换以上数据流，在终端重新运行 --batch-repair --apply。')
        return 0
    print('  确认后逐个 rollover，保留历史索引。')
    try:
        confirmed = input('确认切换上面列出的数据流？[y/N] ').strip().lower() in ('y', 'yes')
    except EOFError:
        confirmed = False
    if not confirmed:
        print('  已跳过写入切换。')
        return 0

    verified = 0
    for name, (old, shard) in candidates.items():
        stream_path = f'/_data_stream/{quote(name, safe="")}?filter_path=data_streams.name,data_streams.indices.index_name'
        latest, error = es_request(connection, stream_path)
        backing = next((stream['indices'] for stream in (latest or {}).get('data_streams', [])
                        if stream['name'] == name), [])
        if error is not None or not backing or backing[-1]['index_name'] != old:
            status_line('待确认', f'{name} 已切换或无法重新读取，跳过。')
            continue
        info = write_index_health(connection, old)
        if not info or info.get('status') != 'red':
            status_line('待确认', f'{name} 的当前写入索引不再确认为 red，跳过。')
            continue
        allocation, error = primary_allocation(connection, old, shard)
        if error is not None or allocation.get('current_state') != 'unassigned' or not (
            allocation.get('can_allocate') == 'no_valid_shard_copy' or shard_corruption(allocation)
        ):
            status_line('待确认', f'{name} 的主分片状态已变化或无法复核，跳过。')
            continue
        rollover, error = es_request(connection, f'/{quote(name, safe="")}/_rollover?wait_for_active_shards=1&timeout=30s',
                                     method='POST', timeout=45)
        if error is None and rollover.get('rolled_over') and rollover.get('shards_acknowledged'):
            status_line('正常', f'{name} 已切换至 {rollover.get("new_index")}，主分片已就绪。')
            verified += 1
        else:
            detail = f'HTTP {error}' if isinstance(error, int) else error or '新分片未确认就绪'
            status_line('待确认', f'{name} 的切换结果待核对（{detail}）。先查 {stream_path} 再决定是否重试。')
    print(f'\n  已确认切换且主分片就绪 {verified} / {len(candidates)} 个。复查对应主机采样是否入库。')
    return 0 if verified == len(candidates) and not unresolved else 1


def query_status(config, path, event):
    write_target = None
    host = event.get('host')
    host_id = host.get('host_id') if isinstance(host, dict) else None
    add_time = event.get('add_time')
    if not isinstance(host_id, str) or not host_id or not isinstance(add_time, str) or not add_time:
        return 'unknown', '本地记录缺少 host.host_id 或 add_time', write_target
    try:
        sample_time = datetime.strptime(add_time, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return 'unknown', '本地记录的 add_time 格式无法识别', write_target
    recent_cutoff = (sample_time - timedelta(seconds=MAX_SAMPLE_AGE)).strftime('%Y-%m-%d %H:%M:%S')

    es = config_block(config_block(config, 'output'), 'elasticsearch', 2)
    routes = config_block(es, 'indices', 4)
    log_index = '-'.join(path.name.split('-')[:4])
    route = ''
    for index, conditions in re.findall(r'^    - index: ([^\n]+)\n(.*?)(?=^    - index: |\Z)', routes, re.M | re.S):
        if config_value(conditions, 'log_index', 10) == log_index:
            route = scalar(index)
            break
    if not route:
        return 'unknown', f'导出配置中未识别到 {log_index} 的 ES 路由', write_target
    target = route.replace('%{+yyyy.MM}', '*')
    if not re.fullmatch(r'[a-z0-9._*-]+', target):
        return 'unknown', 'ES 路由使用了动态字段，无法推导查询目标', write_target
    write_index = route.replace('%{+yyyy.MM}', datetime.now(timezone.utc).strftime('%Y.%m'))
    try:
        connections = list(es_connections(es))
    except ValueError as error:
        return 'unknown', str(error), write_target

    query = {
        'size': 1,
        'sort': [{'@timestamp': {'order': 'desc', 'unmapped_type': 'date'}}],
        '_source': ['add_time'],
        'query': {'term': {'host.host_id': host_id}},
        'aggs': {
            'local_sample': {'filter': {'term': {'add_time': add_time}}},
            'recent_samples': {'filter': {'range': {'add_time': {'gte': recent_cutoff, 'lte': add_time}}}},
        },
    }
    status = '没有可查询的 ES 地址'
    for connection in connections:
        if not write_target and re.fullmatch(r'[a-z0-9._-]+', write_index):
            write_target = (connection, write_index)
        path = '/' + quote(target, safe='*') + '/_search?allow_partial_search_results=false'
        result, error = es_request(connection, path, query)
        if error is not None:
            status = f'ES 查询返回 HTTP {error}' if isinstance(error, int) else f'ES 查询{error}'
            if error in (401, 403):
                status += '，请检查 Filebeat 凭据的目标数据流读取权限'
            continue
        if write_target:
            write_target = (connection, write_index)
        try:
            hits = result['hits']['hits']
            confirmed = result['aggregations']['local_sample']['doc_count'] > 0
            recent_count = result['aggregations']['recent_samples']['doc_count']
        except (TypeError, KeyError):
            return 'unknown', 'ES 查询响应缺少入库校验结果', write_target
        latest = hits[0].get('_source', {}).get('add_time') if hits else None
        print(f'  查询目标 {target}，主机 {host_id}')
        if latest:
            print(f'  ES 最近入库记录的采集时间 {latest}')
        if confirmed:
            return 'confirmed', f'已在 ES 核对到本地采样 {add_time}', write_target
        if recent_count == 0:
            return 'delayed', f'目标数据流未查到该主机 {recent_cutoff} 至 {add_time} 的采样', write_target
        return 'pending', f'目标数据流暂未查到本地采样 {add_time}', write_target
    return 'unknown', status, write_target


def bulk_item_summary(message):
    match = BULK_ITEM_ERROR.search(message)
    if match is None:
        return None
    status, raw_error = match.groups()
    try:
        error = json.loads(raw_error)
    except ValueError:
        error = {}

    summary = [f'HTTP {status}']
    if isinstance(error, dict):
        # Reasons may include source document values. Keep only structured metadata.
        if error.get('type') == 'unavailable_shards_exception':
            reason = error.get('reason')
            reference = SHARD_REFERENCE.match(reason) if isinstance(reason, str) else None
            if reference:
                index, shard = reference.groups()
                error['index'] = error.get('index') or index
                error['shard'] = error['shard'] if error.get('shard') is not None else shard
        for key, label in (('type', '类型'), ('index', '索引'), ('shard', '分片')):
            value = str(error.get(key, ''))
            if re.fullmatch(r'[a-zA-Z0-9_.-]{1,200}', value):
                summary.append(f'{label} {value}')
        caused_by = error.get('caused_by')
        cause = caused_by.get('type', '') if isinstance(caused_by, dict) else ''
        if isinstance(cause, str) and re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}', cause):
            summary.append(f'底层类型 {cause}')
    return '，'.join(summary)


def shard_repair_steps(connection, index):
    # Resolve the owner from ES metadata instead of guessing from the .ds- name.
    resolved, error = es_request(connection, f'/_resolve/index/{quote(index, safe="")}'
                                 '?expand_wildcards=all&filter_path=indices.name,indices.data_stream')
    owner = next((item.get('data_stream') for item in (resolved or {}).get('indices', [])
                  if item.get('name') == index), None)
    if error is not None or not isinstance(owner, str) or not re.fullmatch(r'[a-z0-9._-]{1,255}', owner):
        return [f'定位 {index} 所属的数据流或写入别名。确认写入目标后，再决定如何切换。']

    stream_path = f'/_data_stream/{quote(owner, safe="")}'
    result, error = es_request(connection, stream_path + '?filter_path=data_streams.name,data_streams.indices.index_name')
    backing = next((item.get('indices', []) for item in (result or {}).get('data_streams', [])
                    if item.get('name') == owner), [])
    if error is not None or not any(item.get('index_name') == index for item in backing):
        return [f'在 Kibana Dev Tools 核对 {index} 是否属于 {owner}，以及它是否为当前写入索引。\n'
                f'GET {stream_path}']

    current = backing[-1]['index_name']
    if current != index:
        print(f'  数据流 {owner} 已切换，当前写入索引 {current}')
        current_health = report_current_write_index(connection, current)
        return [f'{index} 已是历史索引。当前写入索引 {current}，{current_health}。'
                '若仍有新的批量失败，采集最新调试日志，核对本次失败涉及的索引。']

    return [
        f'在 Kibana Dev Tools 复查 {owner} 的最后一个后备索引仍为 {index}。\n'
        f'GET {stream_path}',
        f'确认后，将 {owner} 的写入切换到新索引。旧索引继续保留。\n'
        f'POST /{owner}/_rollover?wait_for_active_shards=1',
        f'检查 rolled_over 和 shards_acknowledged 均为 true。若请求超时，先查数据流是否已切换。\n'
        f'GET {stream_path}',
    ]


def report_current_write_index(connection, index):
    path = '/' + quote(index, safe='')
    health, error = es_request(connection, f'/_cluster/health{path}?level=indices&timeout=3s'
                               '&filter_path=timed_out,indices.*.status,indices.*.unassigned_primary_shards')
    info = (health or {}).get('indices', {}).get(index, {})
    state = info.get('status')
    if error is not None or (health or {}).get('timed_out') or not state:
        status_line('待确认', '无法确认当前写入索引的分片状态。')
        health_text = '分片状态待确认'
    else:
        health_text = f'分片状态 {state}'
        pending = info.get('unassigned_primary_shards')
        if pending is not None:
            health_text += f'，未分配主分片 {pending}'
        print(f'  当前写入索引{health_text.replace(state, shard_health_label(state), 1)}')

    result, error = es_request(connection, path + '/_search?allow_partial_search_results=false', {
        'size': 1, 'track_total_hits': False, '_source': ['@timestamp'],
        'sort': [{'@timestamp': {'order': 'desc', 'unmapped_type': 'date'}}],
    })
    hits = (result or {}).get('hits', {}).get('hits')
    if error is not None or hits is None:
        status_line('待确认', '无法查询当前写入索引中的文档。')
        return f'{health_text}，实际入库待确认'
    if not hits:
        status_line('待确认', '当前写入索引暂未查到文档。')
        return f'{health_text}，暂未查到文档'
    timestamp = hits[0].get('_source', {}).get('@timestamp')
    evidence = f'已查到文档，最新事件时间 {timestamp}' if timestamp else '已查到文档'
    status_line('正常', f'当前写入索引{evidence}。')
    return f'{health_text}，{evidence}'


def report_unavailable_shards(connection, summaries, repair_steps=None):
    section('7. 批量失败涉及的 ES 分片（只读）')
    if connection is None:
        print('  无法从 Filebeat 配置确定 ES 查询地址。')
        return []

    # Only explain the shard named by the failed event, never an arbitrary shard.
    references = set()
    for summary in summaries:
        match = re.search(r'，索引 ([a-z0-9._-]{1,200})，分片 (\d{1,9})(?:，|$)', summary)
        if match:
            references.add(match.groups())
    if not references:
        health, error = es_request(connection, '/_cluster/health?level=indices&timeout=3s'
                                   '&filter_path=timed_out,indices.*.status')
        if error is not None:
            detail = f'HTTP {error}' if isinstance(error, int) else error
            status_line('待确认', f'无法查询全量索引健康状态，{detail}。')
            return []
        if health.get('timed_out'):
            status_line('待确认', '全量索引健康检查超时。')
            return []
        red = sorted(index for index, item in health.get('indices', {}).items() if item.get('status') == 'red')
        if red:
            print(f'  当前有 {len(red)} 个红色索引，其中包括 {"、".join(red[:5])}。')
            print('  批量错误未提供索引和分片编号，这些索引仅供排查。')
        else:
            print('  批量错误未提供索引和分片编号。返回的健康状态中未发现红色索引。')
        return []

    findings = []
    for index, shard in sorted(references):
        print(f'  批量写入失败涉及索引 {index}，分片 {shard}')
        result, error = primary_allocation(connection, index, int(shard))
        if error is not None:
            detail = f'HTTP {error}' if isinstance(error, int) else error
            status_line('待确认', f'无法读取主分片分配详情，{detail}。')
            continue
        state = result.get('current_state', '未知')
        allocation = result.get('can_allocate', '未知')
        print(f'  主分片当前状态 {state}，可否分配 {allocation}')
        unassigned = result.get('unassigned_info', {})
        reason = unassigned.get('reason')
        if reason:
            print(f'  未分配原因 {reason}')
        if result.get('allocate_explanation'):
            print_output(result['allocate_explanation'][:500])
        nodes = result.get('node_allocation_decisions', [])
        corruption = shard_corruption(result)
        label = f'{index} 分片 {shard}'
        if corruption:
            status_line('异常', f'ES 返回了存储损坏异常 {corruption[0]}。')
            findings.append((f'{label} 有分片存储损坏证据（{corruption[0]}）',
                             '核对健康副本和可用快照。确认可恢复范围前保留现有数据。'))
        elif allocation == 'no_valid_shard_copy':
            findings.append((f'{label} 当前没有可用分片副本，损坏原因尚待确认',
                             '核对原数据节点是否恢复、数据盘是否挂载，以及是否有可用快照。'))
        elif state == 'unassigned':
            detail = f'{reason or "原因未知"}，can_allocate={allocation}'
            findings.append((f'{label} 主分片未分配（{detail}）',
                             '按分配规则处理；优先恢复节点、磁盘或分配条件。'))
        elif state == 'started':
            print('  主分片当前已启动。日志反映的是批量请求失败时的状态。')
            findings.append((f'{label} 写入时不可用，当前主分片已启动',
                             '复跑检测，确认 Filebeat 偏移推进，且新的采样已入库。'))
        if repair_steps is not None and state == 'unassigned' and (corruption or allocation == 'no_valid_shard_copy'):
            repair_steps.extend(shard_repair_steps(connection, index))
        for node in nodes[:5]:
            for decision in node.get('deciders', []):
                if decision.get('decision') in ('NO', 'THROTTLE'):
                    print_output(f'{node.get("node_name", "未知节点")} {decision.get("decider", "未知规则")} '
                                 f'{decision["decision"]}，{decision.get("explanation", "")[:350]}')
    return findings


def recent_filebeat_logs(log_dir, cutoff, pattern, deadline=None):
    def read(command):
        timeout = deadline - monotonic() if deadline is not None else 10
        return run(command, timeout=timeout)[1] if timeout > 0 else ''

    output = read([
        'journalctl', '-u', 'filebeat', '--since', f'@{int(cutoff)}', '--no-pager', '-o', 'json',
        '-r', '-n', '120', '-g', pattern,
    ])
    recent = []
    for line in output.splitlines():
        try:
            entry = json.loads(line)
            message = entry.get('MESSAGE', '')
            timestamp = int(entry['__REALTIME_TIMESTAMP']) / 1e6
            payload = json.loads(message) if isinstance(message, str) and message.startswith('{') else {'message': message}
            if timestamp >= cutoff:
                recent.append((timestamp, 'journal', payload))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue

    try:
        log_files = sorted(log_dir.glob('filebeat*.ndjson'), key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        log_files = []
    for path in log_files[:3]:
        content = read(['tail', '-n', '200', '--', str(path)])
        for line in content.splitlines():
            try:
                payload = json.loads(line)
                timestamp = datetime.fromisoformat(payload['@timestamp'].replace('Z', '+00:00')).timestamp()
            except (ValueError, TypeError, KeyError):
                continue
            if timestamp >= cutoff:
                recent.append((timestamp, path.name, payload))

    return sorted(recent, key=lambda item: item[0], reverse=True)


def report_recent_errors(log_dir):
    section('5. 近期 Filebeat 发送、拒绝和队列日志')
    recent = recent_filebeat_logs(log_dir, time() - 30 * 60, '(?i)' + SEND_ERRORS.pattern + '|non-zero metrics')
    messages = set()
    bulk_items = set()
    metrics_found = False
    master_missing = False
    bulk_failed = False
    latest_bulk_failure = None
    latest_bulk_detail = None
    for timestamp, source, payload in recent:
        if not isinstance(payload, dict):
            continue
        when = datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S')
        message = payload.get('message')
        if isinstance(message, str) and SEND_ERRORS.search(message):
            summary = bulk_item_summary(message)
            if summary:
                if latest_bulk_detail is None:
                    latest_bulk_detail = timestamp
                if summary not in bulk_items and len(bulk_items) < 5:
                    print_output(f'{when} [{source}] 批量单条写入失败，{summary}', '异常')
                    bulk_items.add(summary)
                continue
            master_missing |= 'master_not_discovered_exception' in message
            if 'temporary bulk send failure' in message.lower():
                bulk_failed = True
                if latest_bulk_failure is None:
                    latest_bulk_failure = timestamp
            # Index rejection details can contain the original event body.
            message = re.split(r'\s*[: ]+event[ =:{]', message, maxsplit=1)[0][:420]
            if message not in messages and len(messages) < 3:
                print_output(f'{when} [{source}] {message}', '异常')
            messages.add(message)
        if not metrics_found and isinstance(payload.get('monitoring'), dict):
            metrics = payload['monitoring'].get('metrics', {}).get('libbeat', {})
            events = metrics.get('output', {}).get('events', {})
            pipeline = metrics.get('pipeline', {})
            active = pipeline.get('events', {}).get('active')
            queue = pipeline.get('queue', {}).get('filled', {}).get('pct')
            if events or active is not None or queue is not None:
                print(f'  {when} 全部输入的最近一次指标，已确认 {events.get("acked", 0)}，'
                      f'失败 {events.get("failed", 0)}，丢弃 {events.get("dropped", 0)}')
                if active is not None or queue is not None:
                    queue_text = f'{queue:.0%}' if isinstance(queue, (int, float)) else '未知'
                    print(f'  管道活动事件 {active if active is not None else "未知"}，队列填充 {queue_text}')
                metrics_found = True
    if not messages and not bulk_items:
        print(f'  journal 和 {log_dir} 的近期文件中未发现匹配的写入错误')
    fresh_detail_needed = bulk_failed and (
        latest_bulk_detail is None or latest_bulk_failure - latest_bulk_detail > BULK_DETAIL_MAX_GAP
    )
    if fresh_detail_needed:
        status_line('待确认', '最新批量失败缺少同时段的单条详情，历史错误不能确定最新失败涉及的索引。')
    if not metrics_found:
        print('  未取得近期队列指标，将依据文件偏移和 ES 入库记录判断')
    return master_missing, bulk_failed, sorted(bulk_items), fresh_detail_needed


def debug_is_enabled(process):
    arguments = (process / 'cmdline').read_bytes().decode(errors='replace').strip(chr(0)).split(chr(0))
    selectors = ''
    for index, argument in enumerate(arguments):
        option, equals, value = argument.partition('=')
        if option in ('-d', '--d'):
            selectors = value if equals else next(iter(arguments[index + 1:index + 2]), '')
    return bool({'*', 'elasticsearch'}.intersection(selectors.split(',')))


def restart_filebeat():
    for action in (['daemon-reload'], ['restart', 'filebeat.service']):
        status, output = run(['systemctl', *action], timeout=60)
        if status:
            print_output(output)
            raise RuntimeError(f'systemctl {" ".join(action)} 失败')


def capture_bulk_errors(log_dir):
    section('临时采集 Filebeat Elasticsearch 调试日志')
    if not sys.stdin.isatty():
        print('  请在终端运行脚本，以便确认是否临时开启调试。')
        return []
    if DEBUG_DROP_IN.exists():
        print(f'  已存在临时配置 {DEBUG_DROP_IN}，请检查是否有另一轮采集正在运行。')
        return []
    process, _ = filebeat_process()
    if process is None:
        print('  Filebeat 服务未运行，跳过调试采集。')
        return []
    try:
        already_enabled = debug_is_enabled(process)
        environ = (process / 'environ').read_bytes().decode(errors='replace').split(chr(0)) if not already_enabled else []
    except OSError as error:
        print(f'  无法读取 Filebeat 启动参数，{error}')
        return []
    if not already_enabled:
        status, unit = run(['systemctl', 'show', '-p', 'ExecStart', '--value', 'filebeat.service'])
        if status or not re.search(r'(?:^|\s)\$BEAT_LOG_OPTS(?:\s|$)', unit):
            print('  Filebeat 服务的启动命令未使用 $BEAT_LOG_OPTS，无法临时开启调试。')
            return []
        print('  开启和恢复调试各会重启一次 Filebeat，采集原有流量，可能短暂打断上报。')
    else:
        print('  Filebeat 已开启 Elasticsearch 调试，将使用现有调试设置。')
    print(f'  最多等待 {DEBUG_CAPTURE_SECONDS} 秒，调试明细会保留在主机的 Filebeat 日志中。')
    try:
        answer = input('确认采集调试日志？[y/N] ').strip().lower()
    except EOFError:
        answer = ''
    if answer not in ('y', 'yes'):
        print('  已跳过调试采集。')
        return []

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    created = False
    summaries = []
    previous_term = signal.signal(signal.SIGTERM, interrupt)
    try:
        started = time()
        if not already_enabled:
            old_options = next((item.split('=', 1)[1] for item in environ if item.startswith('BEAT_LOG_OPTS=')), '')
            if '\n' in old_options or '\r' in old_options:
                raise RuntimeError('现有 BEAT_LOG_OPTS 包含换行')
            options = (old_options + ' -d elasticsearch').strip()
            options = options.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
            DEBUG_DROP_IN.parent.mkdir(parents=True, exist_ok=True)
            # Defer interrupts until ownership of the new file is recorded.
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
            try:
                descriptor = os.open(DEBUG_DROP_IN, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
                with os.fdopen(descriptor, 'w') as drop_in:
                    drop_in.write(f'[Service]\nEnvironment="BEAT_LOG_OPTS={options}"\n')
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
            restart_filebeat()
            current, _ = filebeat_process()
            if current is None or not debug_is_enabled(current):
                raise RuntimeError('重启后未检测到 elasticsearch 调试参数')

        print('  正在等待新的批量写入错误，可按 Ctrl+C 结束采集。', flush=True)
        deadline = monotonic() + DEBUG_CAPTURE_SECONDS
        while monotonic() < deadline:
            for timestamp, source, payload in recent_filebeat_logs(log_dir, started, '(?i)Bulk item insert failed', deadline):
                message = payload.get('message') if isinstance(payload, dict) else None
                summary = bulk_item_summary(message) if isinstance(message, str) else None
                if summary and summary not in summaries:
                    when = datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S')
                    print_output(f'{when} [{source}] 批量单条写入失败，{summary}', '异常')
                    summaries.append(summary)
                if len(summaries) == 5:
                    break
            if summaries:
                break
            sleep(min(4, max(0, deadline - monotonic())))
        if not summaries:
            print('  等待期间未捕获到新的批量单条写入错误。')
    except KeyboardInterrupt:
        print('\n  已中断调试采集。')
    except FileExistsError:
        print(f'  检测到已有临时配置 {DEBUG_DROP_IN}，请检查是否有另一轮采集正在运行。')
    except (OSError, RuntimeError) as error:
        status_line('异常', f'调试采集失败，{error}')
    finally:
        # Ignore repeated interrupts while restoring the original service settings.
        previous_int = signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if created:
                DEBUG_DROP_IN.unlink(missing_ok=True)
                restart_filebeat()
                status_line('正常', '已撤销临时调试配置并恢复原启动参数。')
        except (OSError, RuntimeError) as error:
            status_line('异常', f'未能恢复 Filebeat，{error}')
            print(f'  请检查 {DEBUG_DROP_IN}、systemctl daemon-reload 和 systemctl restart filebeat.service。')
            raise SystemExit(1)
        finally:
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGTERM, previous_term)
    return summaries


def report_progress(process, registry, sample, identity, position, committed):
    print(f'  {PROGRESS_INTERVAL} 秒后复查同一个文件的读取位置和 registry 偏移', flush=True)
    sleep(PROGRESS_INTERVAL)
    try:
        current = sample.stat()
        if (current.st_dev, current.st_ino) != identity:
            print('  样本文件已更换，跳过偏移比较')
            return
        entry = open_status_files(process, {sample}).get(identity)
        new_position = entry[1] if entry else None
        new_committed = registry_offsets(registry).get((str(sample), identity))
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f'  无法复查偏移，{error}')
        return
    position_text = f'{position} → {new_position}' if position is not None and new_position is not None else '无法连续观测'
    offset_text = f'{committed if committed is not None else "无记录"} → {new_committed if new_committed is not None else "无记录"}'
    print(f'  读取位置 {position_text} 字节，registry 偏移 {offset_text}')
    if new_committed is not None and (committed is None or new_committed > committed):
        status_line('正常', 'registry 偏移有推进，复查 ES 样本是否开始写入。')
    elif committed == new_committed:
        status_line('待确认', f'{PROGRESS_INTERVAL} 秒内 registry 偏移未推进。')


def report_conclusion(host_id, target, evidence, status, conclusions, actions, repair_steps):
    banner = f'══════ 链路检测完成 · {status} ══════'
    print(f'\n{style(banner, status)}')
    section('基本信息')
    print(f'- 监控主机：{host_id}')
    if target:
        connection, index = target
        print(f'- Elasticsearch：{connection[2]}')
        print(f'- 主机状态写入目标：{index}')
    print(f'- 样本入库核对：{evidence}')
    section('问题结论')
    for conclusion in conclusions:
        label, separator, message = conclusion.partition('：')
        print(f'  {style(f"[{status}]", status)} {style(label, status) if separator else label}')
        if separator:
            print(f'    {message}')
        print()
    if repair_steps:
        section('修复指引（手动执行）')
        for number, step in enumerate(dict.fromkeys(repair_steps), 1):
            description, _, command = step.partition('\n')
            print(f'  {style(f"{number}.", "heading")} {description}')
            if command:
                print(f'     {style(command, "heading")}')
            print()
    if actions:
        print(style('── 后续操作指引 ──', 'heading'))
        print()
        for number, action in enumerate(dict.fromkeys(actions), 1):
            print(f'  {style(f"{number}.", "heading")} {action}')
    print(f'\n{style("═" * 28, status)}')


def main():
    parser = argparse.ArgumentParser(description='主机到云监控链路检测')
    parser.add_argument('--file', type=Path, help='指定用于 ES 入库核对的主机状态文件')
    parser.add_argument('--es-check', action='store_true', help='强制执行 ES 写入端只读检查')
    parser.add_argument('--debug-capture', action='store_true', help='询问是否临时采集 Filebeat Elasticsearch 调试日志')
    parser.add_argument('--batch-repair', action='store_true', help='集中检查当前 ES 集群中的监控数据流')
    parser.add_argument('--apply', action='store_true', help='与 --batch-repair 同用，确认后切换写入索引')
    args = parser.parse_args()
    if args.apply and not args.batch_repair:
        parser.error('--apply 需要和 --batch-repair 一起使用')
    if os.geteuid() != 0:
        parser.error('请以 root 运行，以便读取 Filebeat 进程和 registry')

    process, paths = filebeat_process()
    config_dir = Path(paths.get('--path.config', '/etc/filebeat'))
    config = config_dir / paths.get('-c', 'filebeat.yml')
    data_dir = Path(paths.get('--path.data', '/var/lib/filebeat'))
    registry = data_dir / 'registry' / 'filebeat'
    beat_options = [
        '-c', str(config), '--path.config', str(config_dir), '--path.data', str(data_dir),
        '-e', '-E', 'logging.level=critical',
    ]
    if '--path.home' in paths:
        beat_options.extend(['--path.home', paths['--path.home']])
    if args.batch_repair:
        status, exported = run(['filebeat', 'export', 'config', *beat_options])
        if status:
            status_line('异常', '无法读取 Filebeat 的 ES 输出配置。')
            return 1
        try:
            return batch_repair(exported, args.apply)
        except (ValueError, OSError) as error:
            status_line('异常', str(error))
            return 1

    candidates = {path for directory in DATA_DIRS for path in directory.glob(STATUS_PATTERN) if path.is_file()}
    if args.file:
        candidates = {args.file}
    try:
        files = [(path.absolute(), path.stat()) for path in candidates]
    except OSError as error:
        parser.error(str(error))
    if any(not S_ISREG(info.st_mode) for _, info in files):
        parser.error('--file 必须指向普通文件')
    files.sort(key=lambda item: item[1].st_mtime, reverse=True)
    files = files[:4]

    section('主机到云监控链路检测')
    print('依次检查定时采集、本地状态文件、Filebeat、ES 连接与入库、近期发送异常。')
    section('1. 定时采集')
    cron_failed = report_cron()
    section('2. 本地状态文件')
    event = None
    local_problem = ''
    if files:
        sample, sample_stat = files[0]
        event = last_event(sample)
        print(f'  核对样本 {sample}')
        age = int(time() - sample_stat.st_mtime)
        if event is None:
            local_problem = '最新采样文件为空、不可读或最后一行 JSON 格式异常'
        elif args.file is None and age > MAX_SAMPLE_AGE:
            local_problem = '最近的采样文件超过 15 分钟未写入'
        if local_problem:
            status_line('异常', local_problem)
        else:
            status_line('正常', '文件最后一行可解析为 JSON 对象')
    else:
        local_problem = '默认目录未找到主机状态文件'
        status_line('异常', f'{local_problem}，可用 --file 指定文件')

    section('3. Filebeat 服务、输入和读取进度')
    if process:
        status_line('正常', f'Filebeat 运行中，PID {process.name}')
    else:
        status_line('异常', '未获取到 filebeat.service 的运行进程')
    print(f'  主配置 {config}')
    config_status, output = run(['filebeat', 'test', 'config', *beat_options])
    if config_status:
        status_line('异常', 'Filebeat 配置校验失败')
        print_output(output)
    else:
        status_line('正常', 'Filebeat 配置校验通过')
    exported = ''
    matched_input = ''
    if not config_status:
        status, output = run(['filebeat', 'export', 'config', *beat_options])
        if status == 0:
            exported = output
            if files:
                try:
                    matched_input = input_reference(exported, sample, config, config_dir)
                except ValueError:
                    pass
                if matched_input:
                    status_line('正常', f'样本路径匹配到 {matched_input}')
                else:
                    status_line('待确认', '未识别到匹配样本的输入路径')
        else:
            print('  无法读取 Filebeat 导出的有效配置')

    try:
        opened = open_status_files(process, {path for path, _ in files})
    except OSError as error:
        print(f'  无法读取 Filebeat 打开的文件列表 {error}')
        opened = {}
    try:
        offsets = registry_offsets(registry)
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f'  无法读取 registry {registry}，{error}')
        offsets = None

    for path, stat in files:
        report_file(path, stat, event if path == sample else last_event(path), opened, offsets)
    selected = {(stat.st_dev, stat.st_ino) for _, stat in files}
    for identity, (path, position, size) in opened.items():
        if identity not in selected:
            print(f'  Filebeat 还打开了 {path}，读取位置 {position} / {size} 字节')

    section('4. Elasticsearch 输出连接和实际入库')
    output_status = None
    if not config_status:
        output_status, output = run([
            'filebeat', 'test', 'output', *beat_options,
            '-E', 'output.elasticsearch.timeout=8s',
        ], timeout=12)
        if output_status == 0:
            status_line('正常', 'ES 输出连接测试通过')
        else:
            status_line('异常', 'ES 输出连接测试失败')
        print_output('\n'.join(line for line in output.splitlines() if '"log.logger":"add_cloud_metadata"' not in line))
        if output_status == 0:
            print('  此检查只验证连接和握手，实际写入以下方入库核对为准。')
    ingest, evidence = 'unknown', '缺少可查询的采样或 Filebeat 输出配置'
    write_target = None
    if exported and event is not None:
        try:
            ingest, evidence, write_target = query_status(exported, sample, event)
        except (ValueError, OSError):
            evidence = '无法复用 Filebeat 的 ES 输出配置完成入库查询'
    print()
    status_line({'confirmed': '正常', 'delayed': '异常'}.get(ingest, '待确认'), f'入库核对：{evidence}')
    if ingest in ('pending', 'delayed'):
        identity = (sample_stat.st_dev, sample_stat.st_ino)
        committed = offsets.get((str(sample), identity)) if offsets is not None else None
        entry = opened.get(identity)
        if ingest == 'delayed' and output_status == 0 and process and offsets is not None and (entry or committed is not None):
            position = entry[1] if entry else None
            report_progress(process, registry, sample, identity, position, committed)

    log_dir = Path(paths.get('--path.logs', '/var/log/filebeat'))
    master_missing, bulk_failed, bulk_items, fresh_detail_needed = report_recent_errors(log_dir)
    es_findings = []
    if args.es_check or (output_status == 0 and (bulk_failed or bulk_items or ingest == 'delayed')):
        es_findings = report_es_write_checks(*(write_target or (None, None)))
    if args.debug_capture or (fresh_detail_needed and process is not None):
        captured = capture_bulk_errors(log_dir)
        if captured:
            bulk_items = sorted(set(bulk_items + captured))
            fresh_detail_needed = False
    shard_errors = [item for item in bulk_items if '类型 unavailable_shards_exception' in item]
    shard_findings = []
    repair_steps = []
    if shard_errors:
        shard_findings = report_unavailable_shards(write_target[0] if write_target else None, shard_errors, repair_steps)
    if repair_steps:
        repair_steps.extend([
            '重跑菜单第 3 项，确认 registry 偏移推进，并核对最新主机采样是否进入 ES。',
            '历史日志单独处理。优先找可用快照或健康副本，确认恢复范围后再决定是否清理旧索引。',
        ])

    problems = []
    if cron_failed or local_problem:
        problems.append(('主机采集', local_problem or '采集 cron 服务未运行',
                         '查看 cron 和 report-collector.log，确认采集脚本能生成新记录。'))
    if config_status or process is None:
        problems.append(('Filebeat 服务', '服务未运行或配置校验失败', '检查服务状态及 Filebeat 配置错误。'))
    if es_findings:
        problems.append(('ES 写入端', '；'.join(es_findings), '在 ES 上核查上述分片或写入限制的产生原因。'))
    if output_status:
        if master_missing:
            problems.append(('Filebeat → ES', 'ES 集群未发现主节点，Filebeat 输出失败',
                             '检查 ES 集群的主节点选举和节点间连通性，恢复后重新检测。'))
        else:
            problems.append(('Filebeat → ES', '输出连接或 ES 握手失败',
                             '先处理输出测试和发送日志中的错误，再复查积压是否消化。'))
    elif ingest == 'delayed':
        if committed is not None and committed >= sample_stat.st_size:
            next_step = 'registry 已到文件末尾。检查文档拒绝、丢弃和是否写到了其他索引。'
        elif entry or committed is not None:
            next_step = 'Filebeat 已打开文件或已登记偏移。结合偏移复查和队列指标检查积压，以及 ES 写入拒绝。'
        else:
            next_step = '尚无样本文件的读取证据。先核对 Filebeat 输入路径、启用状态和读取权限。'
        problems.append(('主机状态入库', evidence, next_step))
    if shard_errors:
        problems.append(('ES 分片', '已记录的批量写入曾因分片不可用收到 HTTP 503',
                         '按报错时间和索引核对 ES 日志。该批次可能混合多个输入。'))
        for finding, action in shard_findings:
            problems.append(('ES 分片分配', finding, action))
        if not shard_findings:
            problems.append(('分片损坏待确认', '现有证据只能确认分片在写入时不可用',
                             '核对第 7 节的索引线索和 ES 节点日志，确认损坏及备份情况后再决定恢复方式。'))
    if fresh_detail_needed and bulk_items:
        problems.append(('最新批量写入失败', '缺少同时段的单条详情，当前失败索引待确认',
                         '使用 --debug-capture 重新捕获状态码、错误类型和索引。'))
    if (bulk_failed or bulk_items) and not output_status:
        if bulk_items:
            other_errors = [item for item in bulk_items if item not in shard_errors]
            if other_errors:
                problems.append(('Filebeat 批量写入', '；'.join(other_errors),
                                 '结合日志时间和索引核对 ES 日志。'))
        else:
            problems.append(('Filebeat 批量写入', '出现需要重试的批量写入失败',
                             '获取 Filebeat 的单条写入状态码和错误类型，再按对应时间核对 ES 日志。'))

    if problems:
        status = '异常'
        conclusions = [f'{stage}：{problem}' for stage, problem, _ in problems]
        actions = [next_step for _, _, next_step in problems]
    elif ingest == 'confirmed':
        status = '正常'
        conclusions = ['本地采集到 ES 入库链路已验证。']
        actions = []
    elif ingest == 'pending':
        status = '待确认'
        conclusions = [evidence]
        if committed is not None and committed >= sample_stat.st_size:
            actions = ['registry 已到达文件末尾，检查发送错误和索引路由。']
        elif identity in opened or committed is not None:
            actions = ['Filebeat 已识别样本文件，复查读取和发送进度。']
        elif matched_input:
            actions = ['输入路径匹配，复查 Filebeat 输入与扫描日志。']
        else:
            actions = ['暂无样本文件的读取证据，核对 Filebeat 输入路径及启用状态。']
    else:
        status = '待确认'
        conclusions = [evidence]
        actions = []
    host = event.get('host') if event else None
    host_id = host.get('host_id') if isinstance(host, dict) else None
    report_conclusion(host_id or '未知', write_target, evidence, status, conclusions, actions, repair_steps)


if __name__ == '__main__':
    sys.exit(main())
