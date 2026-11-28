#!/usr/bin/env python3
"""只读扫描 MySQL INVOKER 视图，生成供人工执行的 SQL。"""

import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import warnings
from datetime import datetime
from pathlib import Path


SYSTEM_SCHEMAS = {"mysql", "information_schema", "performance_schema", "sys"}
SERVER_DIR = Path("/www/server")
PANEL_DIR = SERVER_DIR / "jh-panel"
MYSQL_PLUGINS = (
    ("mysql-apt", "mysql.db", "get_db_list_page"),
    ("mysql-yum", "mysql.db", "get_db_list"),
    ("mysql", "mysql.db", "get_db_list"),
    ("mariadb", "mariadb.db", "get_db_list"),
)
MYSQL_ERRORS = {
    1044: "账号无权访问目标库",
    1045: "登录失败，请检查账号、密码及来源地址授权",
    1142: "账号权限不足，请检查视图的 SHOW VIEW 和 SELECT 权限",
    1146: "对象已不存在",
    1356: "视图依赖或权限异常",
    2002: "无法连接数据库",
    2003: "无法连接数据库，请检查地址和端口",
    2005: "无法解析数据库地址",
    2013: "查询期间连接中断",
    2026: "TLS 连接失败",
    2059: "客户端无法加载认证插件",
}
FIELD_ESCAPES = {b"\\": b"\\", b"0": b"\0", b"n": b"\n", b"t": b"\t", b"r": b"\r"}
# SHOW CREATE VIEW 在 binary 结果模式下返回原建视图客户端编码的 DDL。
# 只接受可可靠识别头部引号的编码，避免多字节字符的尾字节被当成反引号。
VIEW_CODECS = {b"utf8mb4": "utf-8", b"utf8mb3": "utf-8", b"utf8": "utf-8",
               b"latin1": "cp1252", b"ascii": "ascii"}
QUOTED_IDENTIFIER = rb"`(?:``|[^`])+`"
VIEW_HEADER = re.compile(
    rb"CREATE ALGORITHM=(?:UNDEFINED|MERGE|TEMPTABLE) DEFINER=(?P<user>" + QUOTED_IDENTIFIER
    + rb"|``)@(?P<host>" + QUOTED_IDENTIFIER + rb"|``) SQL SECURITY (?P<security>INVOKER) VIEW "
    + rb"(?P<view>" + QUOTED_IDENTIFIER + rb")(?: (?=AS )|(?=\s*\())"
)


def option_value(value):
    escapes = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b"}
    return '"' + "".join(escapes.get(char, char) for char in value) + '"'


def query(client, sql, columns):
    args, env = client
    result = subprocess.run(args, input=sql.encode("utf-8") + b";\n", env=env,
                            capture_output=True, timeout=30, check=False)
    if result.returncode:
        # 客户端错误可能包含输入值或 SQL，只展示错误码和对应说明。
        match = re.search(rb"(?m)^ERROR (\d+)\b", result.stderr)
        if not match:
            raise ValueError("MySQL 客户端运行失败（退出码 {}）".format(result.returncode))
        code = int(match[1])
        raise ValueError("MySQL {}：{}".format(code, MYSQL_ERRORS.get(code, "查询失败")))
    if not result.stdout:
        return []
    if not result.stdout.endswith(b"\n"):
        raise ValueError("MySQL 返回了不完整的查询结果")
    rows = []
    for line in result.stdout[:-1].split(b"\n"):
        fields = line.split(b"\t")
        if len(fields) != columns:
            raise ValueError("MySQL 返回了无法识别的字段")
        rows.append(tuple(re.sub(rb"\\([\\0ntr])", lambda m: FIELD_ESCAPES[m[1]], field)
                          for field in fields))
    return rows


def select_schemas(client):
    rows = query(client, "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                 "ORDER BY BINARY SCHEMA_NAME", 1)
    visible = [row[0].decode("utf-8") for row in rows]
    schemas = [name for name in visible if name not in SYSTEM_SCHEMAS]
    if not schemas:
        return []
    print("|- 当前账号可见的业务库：")
    for i, name in enumerate(schemas, 1):
        print("   {}. {}".format(i, display(name)))
    selection = input("请输入库编号（多个用逗号隔开，回车扫描全部业务库）：").strip()
    if not selection:
        return schemas
    try:
        indices = {int(i) for i in selection.replace("，", ",").split(",")}
    except ValueError:
        raise ValueError("请输入列表中的库编号") from None
    if min(indices) < 1 or max(indices) > len(schemas):
        raise ValueError("所选库不在当前账号可见的业务库列表中")
    return [schemas[i - 1] for i in sorted(indices)]


def find_views(client, schemas):
    if not schemas:
        return []
    # 按原始字节比较，避免引号、排序规则或库名大小写影响扫描范围。
    selected = ", ".join("X'{}'".format(name.encode("utf-8").hex()) for name in schemas)
    rows = query(client, "SELECT TABLE_SCHEMA, TABLE_NAME, DEFINER FROM information_schema.VIEWS "
                 "WHERE SECURITY_TYPE = 'INVOKER' AND BINARY TABLE_SCHEMA IN ({}) "
                 "ORDER BY BINARY TABLE_SCHEMA, BINARY TABLE_NAME".format(selected), 3)
    return [tuple(value.decode("utf-8") for value in row) for row in rows]


def display(value):
    return json.dumps(value, ensure_ascii=False)


def identifier(value):
    return "`" + value.replace("`", "``") + "`"


def alter_view(client, schema, view, definer):
    rows = query(client, "SET SESSION sql_mode = ''; SET SESSION sql_quote_show_create = 1; "
                 "SET SESSION character_set_results = binary; "
                 "USE {}; SHOW CREATE VIEW {}".format(identifier(schema), identifier(view)), 4)
    if len(rows) != 1 or rows[0][0] != view.encode("utf-8"):
        raise ValueError("SHOW CREATE VIEW 没有返回目标视图")
    _, ddl, charset, collation = rows[0]
    codec = VIEW_CODECS.get(charset)
    if not codec or not re.fullmatch(rb"[a-zA-Z0-9_]+", collation):
        raise ValueError("无法可靠还原视图字符集或排序规则")
    match = VIEW_HEADER.match(ddl)
    if not match or b"\0" in ddl or ddl.endswith(b";"):
        raise ValueError("无法识别视图定义，或安全模式已变更")

    def decode_identifier(name):
        return match[name][1:-1].replace(b"``", b"`").decode(codec)

    if decode_identifier("view") != view or "{}@{}".format(
            decode_identifier("user"), decode_identifier("host")) != definer:
        raise ValueError("视图名称或原定义者与扫描清单不一致")

    start, end = match.span("security")
    sql = b"ALTER" + ddl[len(b"CREATE"):start] + b"DEFINER" + ddl[end:]
    # 保留 DDL 的原始字节，包括字符串引入符和二进制字面值。
    return ("USE {};\n".format(identifier(schema)).encode("utf-8")
            + b"SET SESSION character_set_client = " + charset
            + b", SESSION collation_connection = " + collation + b";\n"
            + sql + b";\nSET SESSION character_set_client = utf8mb4;\n")


def export_sql(host, port, schemas, statements, skipped):
    header = (
        "-- MySQL INVOKER 视图修改 SQL\n"
        "-- 扫描目标：{}，端口 {}\n"
        "-- 扫描时间：{}\n"
        "-- 扫描范围（当前账号可见）：{}\n"
        "-- 生成 {} 条，跳过 {} 项。{}\n"
        "-- 请核对实例、最新视图定义及原定义者权限后手动执行。\n"
        "-- 视图定义按原字节保存，请勿转码。使用 mysql --binary-mode --default-character-set=utf8mb4 导入。\n\n"
        "SET @jh_invoker_old_mode = @@session.sql_mode,\n"
        "    @jh_invoker_old_client = @@session.character_set_client,\n"
        "    @jh_invoker_old_collation = @@session.collation_connection;\n"
        "SET SESSION sql_mode = '', SESSION character_set_client = utf8mb4;\n"
        "SET SESSION collation_connection = utf8mb4_general_ci;\n\n"
    ).format(display(host), port, datetime.now().astimezone().isoformat(timespec="seconds"),
             ", ".join(map(display, schemas)), len(statements), skipped,
             "结果不完整，请查看扫描输出。" if skipped else "")
    footer = (b"\nSET SESSION sql_mode = @jh_invoker_old_mode,\n"
              b"    SESSION character_set_client = @jh_invoker_old_client,\n"
              b"    SESSION collation_connection = @jh_invoker_old_collation;\n")
    path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="mysql_invoker_views_", suffix=".sql",
                                         dir="/tmp", delete=False) as output:
            path = output.name
            output.write(header.encode("utf-8"))
            for statement in statements:
                output.write(statement + b"\n")
            output.write(footer)
    except (OSError, KeyboardInterrupt):
        if path:
            os.unlink(path)
        raise
    return path


def error_message(error):
    if isinstance(error, UnicodeError):
        return "MySQL 返回了无法可靠识别的字符编码"
    if isinstance(error, subprocess.TimeoutExpired):
        return "MySQL 查询超时"
    if isinstance(error, OSError):
        return "本地 I/O 失败：{}".format(error.strerror or "未知错误")
    return str(error)


def default_mysql_password(host, port, user):
    password = os.environ.get("MYSQL_PASSWORD")
    if password:
        return password, "MYSQL_PASSWORD"
    if host not in {"127.0.0.1", "localhost", "::1"} or user != "root":
        return "", ""

    for plugin, config_name, list_action in MYSQL_PLUGINS:
        entry = PANEL_DIR / "plugins" / plugin / "index.py"
        if not (SERVER_DIR / plugin / config_name).is_file() or not entry.is_file():
            continue
        command = [sys.executable, str(entry)]
        try:
            options = dict(cwd=PANEL_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, check=True, timeout=5)
            plugin_port = subprocess.run(command + ["my_port"], **options).stdout.strip()
            if plugin_port != str(port).encode("ascii"):
                continue
            config = subprocess.run(command + [list_action], **options).stdout
            data = json.loads(config)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        info = data.get("info") if isinstance(data, dict) else None
        password = info.get("root_pwd") if isinstance(info, dict) else None
        if isinstance(password, str) and password:
            return password, plugin
    return "", ""


def main():
    print("========== 扫描 MySQL INVOKER 视图并生成修改 SQL ==========")
    mysql = shutil.which("mysql")
    if not mysql:
        print("未找到 mysql 客户端，请安装后重试。", file=sys.stderr)
        return 1
    stage = "读取连接参数"
    try:
        host = input("数据库地址（默认 127.0.0.1）：").strip() or "127.0.0.1"
        port_text = input("数据库端口（默认 33067）：").strip() or "33067"
        if not re.fullmatch(r"[0-9]{1,5}", port_text) or not 1 <= int(port_text) <= 65535:
            raise ValueError("请输入 1 到 65535 之间的端口")
        port = int(port_text)
        user = input("数据库账号（默认 root）：") or "root"
        default_password, source = default_mysql_password(host, port, user)
        prompt = ("数据库密码（无回显，回车使用 {} 的默认密码）：".format(source)
                  if source else "数据库密码（无回显，空密码直接回车）：")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass(prompt) or default_password
        del default_password

        with tempfile.TemporaryDirectory(prefix="jh_mysql_scan_", dir="/tmp") as private:
            stage = "准备 MySQL 客户端"
            config_path = os.path.join(private, "client.cnf")
            with os.fdopen(os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", encoding="utf-8") as config:
                config.write("[client]\npassword={}\n".format(option_value(password)))
            del password
            env = os.environ.copy()
            env.pop("MYSQL_PWD", None)
            env.pop("MYSQL_PASSWORD", None)
            env["MYSQL_TEST_LOGIN_FILE"] = os.path.join(private, "no-login-file")
            client = ([mysql, "--defaults-file=" + config_path, "--protocol=TCP", "--host=" + host,
                       "--port=" + str(port), "--user=" + user, "--batch", "--skip-column-names",
                       "--binary-mode", "--skip-force", "--skip-reconnect", "--local-infile=0",
                       "--default-character-set=utf8mb4", "--connect-timeout=5"], env)
            stage = "连接实例或读取库列表"
            print("|- 目标实例：{}，端口 {}。结果仅覆盖当前账号可见的库和视图。".format(
                display(host), port))
            schemas = select_schemas(client)
            stage = "读取视图清单"
            print("|- 扫描范围：{}".format(", ".join(map(display, schemas)) or "没有可见业务库"))
            views = find_views(client, schemas)
            if not views:
                print("|- 当前可见范围未发现 SQL SECURITY INVOKER 视图。")
                return 0

            statements = []
            for schema, view, definer in views:
                label = "{}.{}（原定义者 {}）".format(display(schema), display(view), display(definer))
                try:
                    statements.append(alter_view(client, schema, view, definer))
                except (ValueError, OSError, subprocess.TimeoutExpired) as error:
                    print("|- 跳过 {}：{}".format(label, error_message(error)), file=sys.stderr)
                else:
                    print("|- 已生成 {}".format(label))

        skipped = len(views) - len(statements)
        print("|- 命中 {} 个视图，已生成 {} 条，跳过 {} 项。".format(
            len(views), len(statements), skipped))
        if statements:
            stage = "写入 SQL 文件"
            path = export_sql(host, port, schemas, statements, skipped)
            print("|- SQL 文件：{}".format(path))
            print("|- 请审阅后手动执行，当前实例的视图没有被修改。")
        else:
            print("|- 没有可导出的语句。", file=sys.stderr)
        return int(bool(skipped))
    except getpass.GetPassWarning:
        print("无法关闭密码回显，请在交互终端运行。", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print("\n操作已取消。", file=sys.stderr)
        return 130
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        print("|- {}失败：{}".format(stage, error_message(error)), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
