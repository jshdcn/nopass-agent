#!/bin/bash
# personal-agent 日常维护（系统 crontab 调度，北京时间凌晨 4 点）
# 迁移自 hermes cleanup.sh：
#   保留通用项（snap/apt/journald/pip 缓存//tmp 过期文件）
#   去掉 hermes/npm/uv/vscode-server 专属项
#   新增自产日志（cron.log）轮转
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin

echo "===== maintenance $(date '+%F %T') ====="

# 1. Snap 冗余版本（disabled）
sudo snap list --all 2>/dev/null | awk '/disabled/{print $1, $3}' | while read snapname revision; do
    sudo snap remove "$snapname" --revision="$revision" 2>/dev/null
done

# 2. apt 缓存与孤立包
sudo apt-get clean
sudo apt-get autoremove -y >/dev/null 2>&1

# 3. journald 保留 2 天
sudo journalctl --vacuum-time=2d >/dev/null 2>&1

# 4. pip 缓存
rm -rf /home/ubuntu/.cache/pip/* 2>/dev/null

# 5. /tmp 过期文件（+7 天；systemd-tmpfiles 之外的兜底）
find /tmp -type f -mtime +7 -delete 2>/dev/null

# 6. 自产日志轮转：cron.log 超 10MB 转存，轮转件保留 7 天
LOGDIR=/var/lib/personal-agent
if [ -f "$LOGDIR/cron.log" ] && [ "$(stat -c%s "$LOGDIR/cron.log" 2>/dev/null || echo 0)" -gt 10485760 ]; then
    mv "$LOGDIR/cron.log" "$LOGDIR/cron.log.$(date +%Y%m%d%H%M%S)"
fi
find "$LOGDIR" -name "cron.log.*" -mtime +7 -delete 2>/dev/null

echo "===== done ====="
