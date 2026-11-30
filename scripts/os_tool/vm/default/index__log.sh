#!/bin/bash
set -e

source "${OS_TOOL_ROOT:-/www/server/jh-panel/scripts/os_tool}/tools.sh"

# 检查/usr/bin/dialog是否存在
if ! [ -x "/usr/bin/dialog" ]; then
    echo "/usr/bin/dialog不存在，正在尝试自动安装..."
    apt-get update
    apt-get install dialog -y
    hash -r
    if ! [ -x "/usr/bin/dialog" ]; then
        echo "安装dialog失败，请手动安装后再运行脚本。"
        exit 1
    fi
fi

# # 为当前目录及其子目录下的所有.sh文件添加执行权限
# for file in $(find . -name "*.sh"); do
#     chmod +x "$file"
# done

show_menu() {
    echo "==================vm os-tools=================="
    echo "请选择日志分析监测修复工具:"
    echo "1. 诊断Filebeat到ES写入链路（自动开启debug、触发测试写入并汇总常见问题）"
    echo "2. 修复Filebeat写入ES的mapping字段类型冲突（更新模板、rollover、可选清理registry）"
    echo "3. 检测主机到云监控链路（检查采集和 ES 入库，可确认后临时开启 Filebeat 调试）"
    echo "4. 批量检查并修复监控数据流（确认后切换损坏的写入索引）"
    echo "5. 采集 ES 分片损坏排查日志（在 ES 宿主机执行）"
    echo "========================================================"
}

# 显示菜单
show_menu

# 读取用户的选择
read -p "请输入选项数字（默认1）: " choice
choice=${choice:-"1"}

# 根据用户的选择执行对应的操作
case $choice in
1)
    download_and_run log__diagnose_filebeat_es.sh
    ;;
2)
    download_and_run log__fix_filebeat_es_mapping_conflict.sh
    ;;
3)
    download_and_run_py log__diagnose_cloud_monitor.py
    ;;
4)
    download_and_run_py log__diagnose_cloud_monitor.py --batch-repair --apply
    ;;
5)
    download_and_run_py log__collect_es_corruption_evidence.py
    ;;
esac
