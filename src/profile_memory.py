"""按 profile 隔离的长期记忆：复用 risk-agent-extension 的三张业务表。

只存结构化业务记忆，不做自由文本 facts：
  customer_businesses  业务级（business_name + business_group / business_process /
                       three_flow_graph / three_flow_table / roles 及运营字段）
  business_steps       步骤级（step_no / step_name / carrier / from_role / to_role /
                       from_controllable / to_controllable / other_visible_roles /
                       from_multiple / to_multiple）
  step_risks           风险级（step_id / risk_name / risk_scheme）
隔离列从 openid 换成 profile；表名、字段名和枚举口径保持一致。
  carrier      1信息流 / 2资金流 / 3服务流 / 4物流（0=未指定）
  risk_scheme  1直接攻击 / 2劫持 / 3伪造（0=未指定）

SQLite 路径由 NOPASS_MEMORY_DB 指定，默认 /var/lib/nopass-agent/memory.db。
模型只通过 memory 工具读写；用户说「清除记忆」或取消关注时删除对应 profile 数据。
"""
import logx
import json
import os
import sqlite3
import threading
import time

DEFAULT_MEMORY_DB = "/var/lib/nopass-agent/memory.db"

STEP_FIELDS = (
    "step_no", "step_name", "carrier", "from_role", "to_role",
    "from_controllable", "to_controllable", "other_visible_roles",
    "from_multiple", "to_multiple",
)
BOOL_STEP_FIELDS = (
    "from_controllable", "to_controllable", "from_multiple", "to_multiple",
)
INT_STEP_FIELDS = ("step_no", "carrier")

# customer_businesses 可写字段（business_name 是主键之一，单独传）
BIZ_FIELDS = (
    "business_group", "business_process", "three_flow_graph", "three_flow_table",
    "roles", "stage", "classification_id", "business_id", "std_info",
    "business_mode", "risk_mode", "risk_solution", "general_answer",
    "risk_scope", "end_reason", "follow_up_question",
)


def _norm_text(val):
    if val is None:
        return None
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


def _norm_step(raw):
    """把模型/JSON 里的步骤 dict 规整为可入库的列值。"""
    step = {}
    for key in STEP_FIELDS:
        val = raw.get(key)
        if key in BOOL_STEP_FIELDS:
            step[key] = 1 if (val is True or str(val).strip().lower()
                              in ("true", "1", "yes", "是")) else 0
        elif key == "other_visible_roles":
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except (ValueError, TypeError):
                    val = [p for p in str(val).replace("，", ",").split(",") if p.strip()]
            step[key] = json.dumps(
                [str(x) for x in val] if isinstance(val, list) else [],
                ensure_ascii=False)
        elif key == "carrier":
            try:
                num = int(val)
            except (TypeError, ValueError):
                num = 0
            step[key] = num if 1 <= num <= 4 else 0
        elif key == "step_no":
            try:
                step[key] = int(val)
            except (TypeError, ValueError):
                step[key] = 0
        else:
            step[key] = str(val) if val is not None else ""
    return step


def _norm_scheme(val):
    """risk_scheme 规整为枚举：1直接攻击 / 2劫持 / 3伪造，其余记 0。"""
    try:
        num = int(val)
        if num in (1, 2, 3):
            return num
    except (TypeError, ValueError):
        pass
    text = str(val or "")
    if "直接" in text:
        return 1
    if "劫持" in text:
        return 2
    if "伪造" in text:
        return 3
    return 0


def _flatten_risks(items):
    """接受 step_risks 行或 risk-agent 的 step_detail 分组，摊平成三元组列表。"""
    rows = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            step_id = int(item.get("step_id") or 0)
        except (TypeError, ValueError):
            step_id = 0
        detail = item.get("risk_detail")
        if isinstance(detail, list):
            for r in detail:
                if not isinstance(r, dict):
                    continue
                name = str(r.get("risk_name") or "").strip()
                if name:
                    rows.append((step_id, name, _norm_scheme(r.get("risk_scheme"))))
        else:
            name = str(item.get("risk_name") or "").strip()
            if name:
                rows.append((step_id, name, _norm_scheme(item.get("risk_scheme"))))
    return rows


class ProfileMemory:
    def __init__(self, db_path=None):
        self.db_path = db_path or os.getenv("NOPASS_MEMORY_DB") or DEFAULT_MEMORY_DB
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS customer_businesses (
                    profile TEXT NOT NULL,
                    business_name TEXT NOT NULL,
                    business_group TEXT,
                    business_process TEXT,
                    three_flow_graph TEXT,
                    three_flow_table TEXT,
                    roles TEXT,
                    stage TEXT NOT NULL DEFAULT 'O',
                    classification_id TEXT,
                    business_id TEXT,
                    std_info TEXT,
                    business_mode TEXT,
                    risk_mode TEXT,
                    risk_solution TEXT,
                    general_answer TEXT,
                    risk_scope TEXT,
                    end_reason TEXT,
                    follow_up_question TEXT,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (profile, business_name)
                );
                CREATE TABLE IF NOT EXISTS business_steps (
                    profile TEXT NOT NULL,
                    business_name TEXT NOT NULL,
                    step_no INTEGER NOT NULL,
                    step_name TEXT,
                    carrier INTEGER NOT NULL DEFAULT 0,
                    from_role TEXT,
                    to_role TEXT,
                    from_controllable INTEGER NOT NULL DEFAULT 0,
                    to_controllable INTEGER NOT NULL DEFAULT 0,
                    other_visible_roles TEXT,
                    from_multiple INTEGER NOT NULL DEFAULT 0,
                    to_multiple INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (profile, business_name, step_no)
                );
                CREATE TABLE IF NOT EXISTS step_risks (
                    profile TEXT NOT NULL,
                    business_name TEXT NOT NULL,
                    step_id INTEGER NOT NULL,
                    risk_name TEXT NOT NULL,
                    risk_scheme INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (profile, business_name, step_id, risk_name)
                );
                CREATE INDEX IF NOT EXISTS idx_cb_profile ON customer_businesses(profile);
                CREATE INDEX IF NOT EXISTS idx_bs_profile ON business_steps(profile);
                CREATE INDEX IF NOT EXISTS idx_sr_profile ON step_risks(profile);
                """
            )
            self.conn.commit()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    # ---- customer_businesses ----
    def get_business(self, profile, business_name):
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM customer_businesses WHERE profile=? AND business_name=?",
                (profile, business_name),
            ).fetchone()
        return dict(row) if row else None

    def list_businesses(self, profile):
        with self.lock:
            rows = self.conn.execute(
                "SELECT business_name, business_group, business_process,"
                " three_flow_graph, three_flow_table, roles, stage, updated_at"
                " FROM customer_businesses WHERE profile=? ORDER BY updated_at DESC",
                (profile,),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_business(self, profile, business_name, **fields):
        data = {}
        for k, v in fields.items():
            if k in BIZ_FIELDS:
                data[k] = _norm_text(v) if k in (
                    "three_flow_graph", "three_flow_table", "roles") else v
        with self.lock:
            row = self.conn.execute(
                "SELECT 1 FROM customer_businesses WHERE profile=? AND business_name=?",
                (profile, business_name),
            ).fetchone()
            if row:
                if data:
                    sets = ", ".join(f"{k}=?" for k in data)
                    self.conn.execute(
                        f"UPDATE customer_businesses SET {sets}, updated_at=? "
                        "WHERE profile=? AND business_name=?",
                        (*data.values(), int(time.time()), profile, business_name),
                    )
                else:
                    self.conn.execute(
                        "UPDATE customer_businesses SET updated_at=? "
                        "WHERE profile=? AND business_name=?",
                        (int(time.time()), profile, business_name),
                    )
            else:
                cols = ["profile", "business_name", "updated_at"] + list(data)
                vals = [profile, business_name, int(time.time())] + list(data.values())
                self.conn.execute(
                    f"INSERT INTO customer_businesses({','.join(cols)}) "
                    f"VALUES({','.join('?' for _ in cols)})", vals,
                )
            self.conn.commit()
        return self.get_business(profile, business_name)

    def delete_business(self, profile, business_name):
        with self.lock:
            cur = self.conn.execute(
                "DELETE FROM customer_businesses WHERE profile=? AND business_name=?",
                (profile, business_name),
            )
            self.conn.execute(
                "DELETE FROM business_steps WHERE profile=? AND business_name=?",
                (profile, business_name),
            )
            self.conn.execute(
                "DELETE FROM step_risks WHERE profile=? AND business_name=?",
                (profile, business_name),
            )
            self.conn.commit()
            return cur.rowcount

    def clear_profile(self, profile):
        with self.lock:
            total = 0
            for table in ("customer_businesses", "business_steps", "step_risks"):
                cur = self.conn.execute(
                    f"DELETE FROM {table} WHERE profile=?", (profile,))
                total += cur.rowcount
            self.conn.commit()
            return total

    # ---- business_steps ----
    def replace_steps(self, profile, business_name, steps):
        normalized = []
        for raw in steps if isinstance(steps, list) else []:
            if isinstance(raw, dict) and raw.get("step_no") is not None:
                normalized.append(_norm_step(raw))
        normalized.sort(key=lambda s: s.get("step_no") or 0)
        with self.lock:
            self.conn.execute(
                "DELETE FROM business_steps WHERE profile=? AND business_name=?",
                (profile, business_name),
            )
            now = int(time.time())
            for step in normalized:
                self.conn.execute(
                    "INSERT OR REPLACE INTO business_steps"
                    "(profile, business_name, step_no, step_name, carrier, from_role,"
                    " to_role, from_controllable, to_controllable, other_visible_roles,"
                    " from_multiple, to_multiple, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (profile, business_name, step.get("step_no") or 0,
                     step.get("step_name") or "", step.get("carrier") or 0,
                     step.get("from_role") or "", step.get("to_role") or "",
                     step.get("from_controllable") or 0,
                     step.get("to_controllable") or 0,
                     step.get("other_visible_roles") or "[]",
                     step.get("from_multiple") or 0,
                     step.get("to_multiple") or 0, now),
                )
            self.conn.commit()
        return len(normalized)

    def get_steps(self, profile, business_name):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM business_steps WHERE profile=? AND business_name=?"
                " ORDER BY step_no", (profile, business_name),
            ).fetchall()
        steps = []
        for row in rows:
            step = dict(row)
            for key in BOOL_STEP_FIELDS:
                step[key] = bool(step.get(key))
            try:
                step["other_visible_roles"] = json.loads(
                    step.get("other_visible_roles") or "[]")
            except (ValueError, TypeError):
                step["other_visible_roles"] = []
            steps.append(step)
        return steps

    # ---- step_risks ----
    def replace_risks(self, profile, business_name, risk_items):
        rows = _flatten_risks(risk_items)
        with self.lock:
            self.conn.execute(
                "DELETE FROM step_risks WHERE profile=? AND business_name=?",
                (profile, business_name),
            )
            now = int(time.time())
            for step_id, risk_name, risk_scheme in rows:
                self.conn.execute(
                    "INSERT OR REPLACE INTO step_risks"
                    "(profile, business_name, step_id, risk_name, risk_scheme, updated_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (profile, business_name, step_id, risk_name, risk_scheme, now),
                )
            self.conn.commit()
        return len(rows)

    def get_risks(self, profile, business_name):
        with self.lock:
            rows = self.conn.execute(
                "SELECT step_id, risk_name, risk_scheme FROM step_risks"
                " WHERE profile=? AND business_name=? ORDER BY step_id, risk_name",
                (profile, business_name),
            ).fetchall()
        return [dict(r) for r in rows]


_STORES = {}
_STORES_LOCK = threading.Lock()


def get_store(db_path=None):
    path = db_path or os.getenv("NOPASS_MEMORY_DB") or DEFAULT_MEMORY_DB
    with _STORES_LOCK:
        store = _STORES.get(path)
        if store is None:
            store = ProfileMemory(path)
            _STORES[path] = store
        return store


def clear_profile_memory(profile, db_path=None):
    """删除某个 profile 的全部长期记忆；失败只记日志返回 False。"""
    profile = (profile or "").strip()
    if not profile:
        return False
    try:
        get_store(db_path).clear_profile(profile)
        return True
    except Exception as exc:
        logx.log_event("error", stage="profile_memory_clear", profile=profile, error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                       message=f"[长期记忆] 清除失败 profile={profile}: {exc}")
        return False


def handle_tool(args, ctx):
    """memory 工具 handler。返回给模型的文本（JSON 或错误说明）。"""
    profile = str((ctx or {}).get("profile") or "").strip()
    if not profile:
        return "当前会话没有 profile，不能读写长期记忆。"
    args = args if isinstance(args, dict) else {}
    action = str(args.get("action") or "").strip().lower()
    name = str(args.get("business_name") or "").strip()
    try:
        st = get_store()
        if action == "get":
            if name:
                return json.dumps({
                    "business": st.get_business(profile, name),
                    "steps": st.get_steps(profile, name),
                    "risks": st.get_risks(profile, name),
                }, ensure_ascii=False)
            return json.dumps({"businesses": st.list_businesses(profile)},
                              ensure_ascii=False)
        if action == "save":
            if not name:
                return "save 需要 business_name。"
            biz = args.get("business")
            fields = {}
            if isinstance(biz, dict):
                fields.update(biz)
            for key in BIZ_FIELDS:
                if key in args and key not in fields:
                    fields[key] = args.get(key)
            # 三张表以 business_name 关联，先确认业务行存在
            st.upsert_business(profile, name, **fields)
            out = {"business_name": name, "saved_business": True}
            if "steps" in args:
                out["steps"] = st.replace_steps(profile, name, args.get("steps"))
            if "risks" in args:
                out["risks"] = st.replace_risks(profile, name, args.get("risks"))
            return json.dumps(out, ensure_ascii=False)
        if action == "delete":
            if not name:
                return "delete 需要 business_name。"
            n = st.delete_business(profile, name)
            return json.dumps({"business_name": name, "deleted_business": n},
                              ensure_ascii=False)
        if action == "clear":
            n = st.clear_profile(profile)
            return json.dumps({"cleared_rows": n}, ensure_ascii=False)
        return "action 只支持 get / save / delete / clear。"
    except Exception as exc:
        return f"长期记忆操作失败：{exc}"
