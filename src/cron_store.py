#!/usr/bin/env python3
"""cron 任务存储：SQLite，纯标准库，无第三方依赖。

任务模型（对齐 Hermes 的 cron 抽象）：
  name     任务名（唯一，用作句柄）
  expr     5 段 cron 表达式：分 时 日 月 周
  prompt   到点喂给 LLM 的提示词（LLM 仍无工具、无执行能力）
  channel  结果推送渠道（feishu）
  chat_id  推送目标会话
  enabled  是否启用
  last_run 上次执行时间（"YYYY-MM-DD HH:MM"），用于同分钟去重
"""
import os
import sqlite3

_DB_DIR = "/var/lib/personal-agent"
_DB_PATH = os.path.join(_DB_DIR, "cron.db")


def _conn():
    os.makedirs(_DB_DIR, exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, timeout=10)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            name      TEXT UNIQUE NOT NULL,
            expr      TEXT NOT NULL,
            prompt    TEXT NOT NULL,
            channel   TEXT NOT NULL DEFAULT 'feishu',
            chat_id   TEXT NOT NULL,
            enabled   INTEGER NOT NULL DEFAULT 1,
            last_run  TEXT
        )
        """
    )
    conn.commit()
    return conn


def add(name, expr, prompt, channel, chat_id):
    """新增任务；同名已存在则返回 False。"""
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO jobs (name, expr, prompt, channel, chat_id) VALUES (?,?,?,?,?)",
            (name, expr, prompt, channel, chat_id),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


def remove(name):
    conn = _conn()
    try:
        cur = conn.execute("DELETE FROM jobs WHERE name = ?", (name,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_enabled(name, enabled):
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE jobs SET enabled = ? WHERE name = ?", (1 if enabled else 0, name)
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_all():
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT name, expr, prompt, channel, chat_id, enabled, last_run "
            "FROM jobs ORDER BY id"
        ).fetchall()
        return [
            {
                "name": r[0], "expr": r[1], "prompt": r[2], "channel": r[3],
                "chat_id": r[4], "enabled": bool(r[5]), "last_run": r[6],
            }
            for r in rows
        ]
    finally:
        conn.close()


def mark_run(name, stamp):
    conn = _conn()
    try:
        conn.execute("UPDATE jobs SET last_run = ? WHERE name = ?", (stamp, name))
        conn.commit()
    finally:
        conn.close()


# ---------------- cron 表达式匹配（5 段，标准语法） ----------------

def _field_match(field, value):
    if field == "*":
        return True
    for part in field.split(","):
        part = part.strip()
        if part.startswith("*/"):
            try:
                step = int(part[2:])
            except ValueError:
                continue
            if step > 0 and value % step == 0:
                return True
        elif "-" in part:
            try:
                lo, hi = part.split("-", 1)
                if int(lo) <= value <= int(hi):
                    return True
            except ValueError:
                continue
        elif part.isdigit():
            if int(part) == value:
                return True
    return False


def expr_matches(expr, dt):
    """dt 为 datetime；周字段 0/7 = 周日（与标准 cron 一致）。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        return False
    dow = (dt.weekday() + 1) % 7  # Python Mon=0 -> cron Sun=0
    return (
        _field_match(parts[0], dt.minute)
        and _field_match(parts[1], dt.hour)
        and _field_match(parts[2], dt.day)
        and _field_match(parts[3], dt.month)
        and (_field_match(parts[4], dow) or (dow == 0 and _field_match(parts[4], 7)))
    )


def validate_expr(expr):
    """粗校验：5 段、每段只含数字/*/,-/。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        return False, "必须是 5 段：分 时 日 月 周"
    for i, p in enumerate(parts):
        if not p:
            return False, f"第 {i+1} 段为空"
        for ch in p:
            if not (ch.isdigit() or ch in "*/,-"):
                return False, f"第 {i+1} 段含非法字符「{ch}」"
    return True, ""
