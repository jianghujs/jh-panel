## Context

VM 脚本库已有按实例连接数据库、按业务库生成 SQL 的工具。MySQL 通过 `information_schema.VIEWS.SECURITY_TYPE` 标记视图的权限模式；`INVOKER` 使用调用者的权限，`DEFINER` 使用视图原定义者的权限。这个标记可用于列出候选项，具体访问失败的原因以及是否应该转换，仍由运维结合业务判断。

## Goals / Non-Goals

**Goals:** 在一个 MySQL 5.7 或 8.0 实例上只读扫描业务库，按库汇报并导出可供人工审阅的 `ALTER VIEW` 文件。

**Non-Goals:** 跨服务器编排、自动执行变更、诊断底层权限或跨库依赖、变更 `DEFINER` 账号与授权、处理存储过程或函数。

## Decisions

### 1. 沿用 VM 整理工具入口，一次连接一个实例

新增 `scripts/os_tool/vm/default/arrange__scan_mysql_invoker_views.py`，用 `index__arrange.sh` 的 `download_and_run_py` 入口。脚本使用 Python 标准库和 `mysql` 客户端。交互输入地址、端口、账号与密码，默认地址 `127.0.0.1`、端口 `33067`，允许切换到 `3306` 等实际端口。显式使用 TCP，以免客户端回退到本机 socket。密码无回显，客户端通过仅当前用户可读的临时选项文件获取凭据，退出时清理；错误信息和产物不带密码。

密码留空时优先使用环境变量 `MYSQL_PASSWORD`。未设置该变量时，且目标是本机已安装面板数据库的端口、账号为 `root`，按 `mysql-apt`、`mysql-yum`、`mysql`、`mariadb` 的顺序读取插件返回的 `info.root_pwd`。密码提示只显示来源，输入新密码可覆盖默认值。

### 2. 从元数据筛选候选视图

先获取当前账号可见的库列表，排除 `mysql`、`information_schema`、`performance_schema`、`sys`。支持全部可见业务库或选定业务库，显式指定不可见的库时报错。对选中库查询 `information_schema.VIEWS`，筛选 `SECURITY_TYPE = 'INVOKER'`，按库名、视图名排序。脚本列出符合条件的视图，即使该视图没有跨库引用；无需读取视图的数据或分析 `SELECT` 的依赖关系。

### 3. 根据 `SHOW CREATE VIEW` 生成完整 `ALTER VIEW`

MySQL 的 `ALTER VIEW` 需要带上 `AS SELECT ...`。读取 `SHOW CREATE VIEW` 的完整定义，校验返回的是目标对象且安全模式仍为 `INVOKER`。解析 DDL 头部并只转换语句类型和 `SQL SECURITY` 子句；保留 `ALGORITHM`、原 `DEFINER`、列定义、查询表达式和 `WITH CHECK OPTION`。以目标库为默认库输出 `USE`，保留未限定对象名的解析上下文；库名和视图名按 MySQL 标识符规则引用。

客户端结果按字段解码，保留视图定义中的制表符、换行、引号及反斜杠。识别头部时尊重引用边界，避免匹配到定义者账号、视图名或查询文本内出现的同名字符串。使用 `character_set_results=binary` 读取定义的原始字节，导出时为每条语句设置原客户端字符集和连接排序规则。文件保留原字节，需用 `mysql --binary-mode --default-character-set=utf8mb4` 导入。当前可可靠解析 UTF-8、latin1 和 ASCII 客户端编码的定义；遇到其他编码或无法识别的定义，记录原因并跳过该视图。

### 4. 扫描状态和 SQL 文件一起交付

终端显示实例、扫描范围、每个候选的库名、视图名、原定义者和生成状态。存在可生成的语句时，在 `/tmp` 新建仅当前用户可读的 `.sql` 文件，打印路径，注明目标实例、扫描时间和范围。成功扫描但没有命中时明确提示，且不生成空 SQL。连接或清单查询失败时不生成文件；个别视图读取或转换失败时继续处理其他候选，报告失败项，返回非零状态，有成功语句时在文件头注明结果不完整。

## Risks / Trade-offs

- 扫描账号看不到全部元数据 → 明示结果仅覆盖当前账号可见的库和视图；查询失败和没有匹配项分别报告。
- 保留的原定义者不存在、权限不足或拥有超出预期的访问权限 → 手动执行前核对定义者和视图暴露的数据范围。执行账号还需要 `ALTER VIEW` 所要求的权限，包括在需要时保留其他账号为定义者的权限。
- 视图在扫描后被修改 → 生成文件记录实例和扫描时间，执行前核对最新 `SHOW CREATE VIEW`；原始定义可用于人工恢复。

## Migration Plan

随脚本库发布脚本和菜单入口，在隔离实例验证后交付。安装无需数据库迁移；人工应用 SQL 前保存原始视图定义。

## Open Questions

无。
