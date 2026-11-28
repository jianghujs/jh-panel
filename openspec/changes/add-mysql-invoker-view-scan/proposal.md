## Why

部分 MySQL 视图使用 `SQL SECURITY INVOKER` 引用其他数据库的对象。应用账号只有本库权限时，查询这些视图可能失败；运维需要先找出候选视图，再按需改用视图定义者的权限。

## What Changes

- 在 VM 脚本库的“整理工具”菜单增加“扫描 MySQL INVOKER 视图并生成修改 SQL”。每次连接一个实例，默认扫描当前账号可见的所有业务库，也可以只扫描指定库。
- 按库列出 `INVOKER` 视图及其定义者，生成改为 `SQL SECURITY DEFINER` 的 `.sql` 文件，供运维审阅后手动执行。扫描过程只读。
- 生成 SQL 时保留原有定义者和视图定义；无法完整读取或可靠转换的视图单独报告。

## Capabilities

### New Capabilities

- `mysql-invoker-view-scan`: 在指定 MySQL 实例扫描 `INVOKER` 视图，汇报结果并导出供审阅的修改 SQL。

### Modified Capabilities

## Impact

- 涉及 `scripts/os_tool/vm/default/` 下的扫描脚本和 `index__arrange.sh` 菜单。
- 首期目标为面板使用的 MySQL 5.7 和 8.0，扫描依赖 MySQL 客户端。候选清单受连接账号的元数据权限限制。
- 手动执行后，视图通过原定义者访问底层对象；执行前需要确认原定义者账号存在、拥有所需权限，并确认允许视图调用方读取视图暴露的数据。
