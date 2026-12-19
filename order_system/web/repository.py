from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from order_system.database import Database

from .security import hash_password, verify_password


REQUIRED_WEB_PROCESSES = ["\u538b\u94f8", "\u51b2\u538b", "\u4e0a\u8272", "\u6bdb\u8fb9", "\u5305\u88c5", "\u5370\u5237/UV", "\u8f66\u7ec7\u5e26", "\u956d\u96d5", "\u6811\u8102", "\u4f4e\u6e29\u950c\u5408\u91d1", "\u76ae\u9769", "\u78e8\u77f3"]
REQUIRED_WEB_FACTORIES = [("\u538b\u94f8", "\u957f\u8425"), ("\u4e0a\u8272", "\u7530\u592a\u6b66"), ("\u4e0a\u8272", "\u7f57\u6d77\u71d5"), ("\u4e0a\u8272", "\u9646\u6d77\u519b"), ("\u6bdb\u8fb9", "\u6797\u4e16\u57f9"), ("\u956d\u96d5", "\u5f20\u5c55\u5c71"), ("\u76ae\u9769", "\u8001\u96f7")]
REQUIRED_WEB_FACTORIES.append(("\u538b\u94f8", "\u5353\u8fc8"))
PLATING_SECONDARY_PROCESSES = {"打铜底", "清洗", "退镀", "封油", "＋雾漆", "＋喷漆", "＋雾金", "＋雾黑", "其他"}
PLATING_REMARKS = {"多款", "异形", "配件", "返工", "补数", "称重"}

FINANCE_PAYABLES_CTE = """
WITH finance_payables AS (
    SELECT 'outsource:' || r.id AS id, r.id AS source_id, 'outsource' AS payment_source,
           r.order_id, r.order_no, o.product_name, r.process_name, r.factory_name,
           r.product_quantity, r.spare_quantity, r.quantity, r.unit_price,
           r.processing_fee, r.length_mm, r.width_mm, r.thickness_mm, r.density,
           r.weight, r.material_unit_price, r.color_count, r.plate_fee, r.mold_fee,
           r.amount, r.outsource_date, r.paid_status, r.remark
    FROM outsource_records r
    LEFT JOIN orders o ON o.id = r.order_id
    UNION ALL
    SELECT 'plating:' || w.id AS id, w.id AS source_id, 'plating' AS payment_source,
           w.order_id, w.order_no, o.product_name, '电镀' AS process_name,
           COALESCE(NULLIF(w.operator_name, ''), '电镀') AS factory_name,
           w.quantity AS product_quantity, 0 AS spare_quantity, w.quantity,
           w.unit_price, 0 AS processing_fee, 0 AS length_mm, 0 AS width_mm,
           0 AS thickness_mm, 0 AS density, 0 AS weight, 0 AS material_unit_price,
           NULL AS color_count, 0 AS plate_fee, 0 AS mold_fee,
           COALESCE(w.manual_amount, w.quantity * w.unit_price) AS amount,
           date(w.reported_at, '+8 hours') AS outsource_date, w.paid_status,
           TRIM(COALESCE(w.material, '') || CASE WHEN TRIM(COALESCE(w.spec, '')) <> '' THEN '、' || w.spec ELSE '' END || CASE WHEN TRIM(COALESCE(w.note_text, '')) <> '' THEN '；' || w.note_text ELSE '' END) AS remark
    FROM workshop_records w
    LEFT JOIN orders o ON o.id = w.order_id
    WHERE w.department_key = 'plating'
)
"""

ORDER_COLUMNS = [
    "order_type", "salesman", "order_no", "product_name", "order_date",
    "delivery_date", "quantity", "spare_quantity", "quantity_unit", "unit_price", "price_tiers_json", "extra_fee",
    "paid_status", "shipped_status", "shipped_at", "invoice_status", "order_prefix_no", "customer_code", "customer_name",
    "production_no", "bi_no", "width_mm",
    "diameter_mm", "height_mm", "thickness_mm", "size_as_sample", "materials_json",
    "material_note", "material_note_red", "plating_json", "plating_note",
    "plating_note_red", "accessories_json", "accessories_note",
    "accessories_note_red", "polishing_json", "polishing_note",
    "polishing_note_red", "coloring_json", "coloring_text", "coloring_note",
    "coloring_note_red", "resin_json", "resin_note", "resin_note_red",
    "packaging_json", "packaging_rule", "packaging_note", "packaging_note_red",
    "back_mode", "back_mode_note", "back_mode_note_red", "global_note",
    "global_note_font_size", "global_note_red", "image_paths_json", "component_parts_json",
]



def normalize_scanned_order_no(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip()


def infer_mold_material_from_order(order: sqlite3.Row) -> str:
    text = " ".join(
        str(order[key] or "")
        for key in ("materials_json", "material_note", "product_name")
        if key in order.keys()
    )
    for keyword, material in (
        ("\u950c\u5408\u91d1", "\u950c"),
        ("\u950c", "\u950c"),
        ("\u94c1", "\u94c1"),
        ("\u94dc", "\u94dc"),
    ):
        if keyword in text:
            return material
    return ""


def scanned_order_no_base_candidate(value: Any) -> str:
    clean = normalize_scanned_order_no(value)
    match = re.fullmatch(r"(TWD\d+-\d{9})-\d+", clean)
    return match.group(1) if match else ""


def price_tiers_from_json(value: Any) -> list[dict[str, float]]:
    try:
        raw_items = json.loads(str(value or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    tiers: list[dict[str, float]] = []
    if not isinstance(raw_items, list):
        return []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            quantity = float(item.get("quantity") or 0)
            unit_price = float(item.get("unit_price") or 0)
        except (TypeError, ValueError):
            continue
        if quantity > 0 and unit_price >= 0:
            tiers.append({"quantity": quantity, "unit_price": unit_price})
    return tiers


def order_receivable_amount(row: dict[str, Any]) -> float:
    tiers = price_tiers_from_json(row.get("price_tiers_json"))
    if tiers:
        base = sum(item["quantity"] * item["unit_price"] for item in tiers)
    else:
        base = float(row.get("quantity") or 0) * float(row.get("unit_price") or 0)
    return base + float(row.get("extra_fee") or 0)


def price_tier_label(value: Any) -> str:
    tiers = price_tiers_from_json(value)
    if not tiers:
        return ""
    return "、".join(f"{item['quantity']:g}×{item['unit_price']:g}" for item in tiers)

class Repository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.legacy = Database(db_path)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        self.legacy.initialize()
        with self.connect(write=True) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS web_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    display_name TEXT,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'sales',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_login_at TEXT
                );
                CREATE TABLE IF NOT EXISTS order_edit_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL,
                    order_no TEXT NOT NULL,
                    requester_id INTEGER NOT NULL,
                    requester_name TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    request_type TEXT NOT NULL DEFAULT 'edit',
                    supplement_quantity INTEGER,
                    workshop_record_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reviewer_id INTEGER,
                    reviewer_name TEXT,
                    review_note TEXT,
                    reviewed_at TEXT,
                    consumed_at TEXT,
                    created_order_id INTEGER,
                    created_order_no TEXT,
                    proposed_payload_json TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS order_no_reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_no TEXT NOT NULL UNIQUE,
                    order_date TEXT NOT NULL,
                    order_prefix_no INTEGER NOT NULL,
                    reserved_by INTEGER,
                    used_order_id INTEGER,
                    used_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS workshop_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL,
                    order_no TEXT NOT NULL,
                    department_key TEXT NOT NULL,
                    department_name TEXT NOT NULL,
                    material TEXT,
                    size_text TEXT,
                    spec TEXT,
                    note_text TEXT,
                    record_type TEXT NOT NULL DEFAULT 'normal',
                    quantity INTEGER NOT NULL DEFAULT 1,
                    unit_price REAL NOT NULL DEFAULT 0,
                    manual_amount REAL,
                    mold_fee REAL NOT NULL DEFAULT 0,
                    shipped_status INTEGER NOT NULL DEFAULT 0,
                    paid_status INTEGER NOT NULL DEFAULT 0,
                    operator_id INTEGER,
                    operator_name TEXT,
                    reported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    username TEXT,
                    action TEXT NOT NULL,
                    detail TEXT,
                    ip TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_orders_lookup
                    ON orders(order_no, order_date, id);
                CREATE INDEX IF NOT EXISTS idx_outsource_lookup
                    ON outsource_records(order_no, process_name, factory_name, outsource_date);
                CREATE INDEX IF NOT EXISTS idx_audit_created_at
                    ON audit_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_order_edit_requests_status
                    ON order_edit_requests(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_order_edit_requests_order_user
                    ON order_edit_requests(order_id, requester_id, status, consumed_at);
                CREATE INDEX IF NOT EXISTS idx_order_no_reservations_lookup
                    ON order_no_reservations(order_date, order_prefix_no, order_no);
                CREATE INDEX IF NOT EXISTS idx_workshop_records_lookup
                    ON workshop_records(order_id, department_key, reported_at DESC);
                CREATE INDEX IF NOT EXISTS idx_workshop_records_order_no
                    ON workshop_records(order_no, department_key, reported_at DESC);
                """
            )
            existing_user_columns = {row[1] for row in conn.execute("PRAGMA table_info(web_users)").fetchall()}
            if "display_name" not in existing_user_columns:
                conn.execute("ALTER TABLE web_users ADD COLUMN display_name TEXT")
            existing_request_columns = {row[1] for row in conn.execute("PRAGMA table_info(order_edit_requests)").fetchall()}
            if "request_type" not in existing_request_columns:
                conn.execute("ALTER TABLE order_edit_requests ADD COLUMN request_type TEXT NOT NULL DEFAULT 'edit'")
            if "supplement_quantity" not in existing_request_columns:
                conn.execute("ALTER TABLE order_edit_requests ADD COLUMN supplement_quantity INTEGER")
            if "workshop_record_id" not in existing_request_columns:
                conn.execute("ALTER TABLE order_edit_requests ADD COLUMN workshop_record_id INTEGER")
            if "created_order_id" not in existing_request_columns:
                conn.execute("ALTER TABLE order_edit_requests ADD COLUMN created_order_id INTEGER")
            if "created_order_no" not in existing_request_columns:
                conn.execute("ALTER TABLE order_edit_requests ADD COLUMN created_order_no TEXT")
            if "proposed_payload_json" not in existing_request_columns:
                conn.execute("ALTER TABLE order_edit_requests ADD COLUMN proposed_payload_json TEXT")
            existing_workshop_columns = {row[1] for row in conn.execute("PRAGMA table_info(workshop_records)").fetchall()}
            if "shipped_status" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN shipped_status INTEGER NOT NULL DEFAULT 0")
            if "quantity" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
            if "material" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN material TEXT")
            if "size_text" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN size_text TEXT")
            if "spec" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN spec TEXT")
            if "note_text" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN note_text TEXT")
            if "record_type" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN record_type TEXT NOT NULL DEFAULT 'normal'")
            if "mold_fee" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN mold_fee REAL NOT NULL DEFAULT 0")
            if "manual_amount" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN manual_amount REAL")
            if "paid_status" not in existing_workshop_columns:
                conn.execute("ALTER TABLE workshop_records ADD COLUMN paid_status INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "UPDATE web_users SET display_name = username "
                "WHERE display_name IS NULL OR TRIM(display_name) = ''"
            )
            conn.execute(
                "UPDATE outsource_records SET process_name = '压铸' WHERE process_name IN ('压铸亚胚', '压铸压胚')"
            )
            conn.execute(
                "UPDATE outsource_factories SET process_name = '压铸' WHERE process_name IN ('压铸亚胚', '压铸压胚')"
            )
            conn.execute(
                """UPDATE outsource_factories
                   SET factory_name = '田太武'
                   WHERE process_name = '上色' AND factory_name = '谭仁珍'"""
            )
            conn.execute(
                """UPDATE outsource_records
                   SET factory_name = '田太武'
                   WHERE process_name = '上色' AND factory_name = '谭仁珍'"""
            )
            conn.execute(
                """
                DELETE FROM outsource_factories
                 WHERE id NOT IN (
                    SELECT MIN(id) FROM outsource_factories
                     GROUP BY process_name, factory_name
                 )
                """
            )
            conn.execute("DELETE FROM outsource_processes WHERE process_name IN ('压铸亚胚', '压铸压胚')")
            conn.execute(
                """UPDATE order_edit_requests
                   SET requester_name = (
                       SELECT COALESCE(NULLIF(display_name, ''), username)
                       FROM web_users WHERE web_users.id = order_edit_requests.requester_id
                   )
                   WHERE EXISTS (SELECT 1 FROM web_users WHERE web_users.id = order_edit_requests.requester_id)"""
            )
            conn.execute(
                """UPDATE order_edit_requests
                   SET reviewer_name = (
                       SELECT COALESCE(NULLIF(display_name, ''), username)
                       FROM web_users WHERE web_users.id = order_edit_requests.reviewer_id
                   )
                   WHERE reviewer_id IS NOT NULL
                     AND EXISTS (SELECT 1 FROM web_users WHERE web_users.id = order_edit_requests.reviewer_id)"""
            )
            conn.execute(
                """UPDATE order_no_reservations
                   SET used_order_id = (
                           SELECT o.id
                           FROM orders o
                           WHERE o.order_no = order_no_reservations.order_no
                           ORDER BY o.id DESC
                           LIMIT 1
                       ),
                       used_at = COALESCE(used_at, CURRENT_TIMESTAMP)
                   WHERE used_order_id IS NULL
                     AND EXISTS (
                         SELECT 1
                         FROM orders o
                         WHERE o.order_no = order_no_reservations.order_no
                     )"""
            )
            conn.executemany(
                "INSERT OR IGNORE INTO outsource_processes (process_name) VALUES (?)",
                [(name,) for name in REQUIRED_WEB_PROCESSES],
            )
            conn.executemany(
                """
                INSERT INTO outsource_factories (process_name, factory_name)
                SELECT ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM outsource_factories
                    WHERE process_name = ? AND factory_name = ?
                )
                """,
                [(process, factory, process, factory) for process, factory in REQUIRED_WEB_FACTORIES],
            )
        with sqlite3.connect(self.db_path, timeout=10) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA wal_autocheckpoint=500")

    def list_customers(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT code, name FROM customers WHERE active = 1 ORDER BY code"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _customer_for_code(conn: sqlite3.Connection, code: int) -> sqlite3.Row:
        row = conn.execute(
            "SELECT code, name FROM customers WHERE code = ? AND active = 1", (code,)
        ).fetchone()
        if not row:
            raise ValueError("请选择客户名称列表中的有效客户")
        return row

    def user_count(self) -> int:
        with self.connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM web_users").fetchone()[0])

    def create_user(self, username: str, password: str, role: str = "sales", display_name: str = "") -> int:
        username = username.strip()
        display_name = display_name.strip() or username
        if role not in {"admin", "sales", "finance", "outsource", "production", "workshop", "plating"}:
            raise ValueError("无效角色")
        minimum_length = 8 if role == "plating" else 10
        if not username or len(password) < minimum_length:
            raise ValueError(f"用户名不能为空，密码至少需要 {minimum_length} 位")
        with self.connect(write=True) as conn:
            cursor = conn.execute(
                "INSERT INTO web_users (username, display_name, password_hash, role) VALUES (?, ?, ?, ?)",
                (username, display_name, hash_password(password), role),
            )
            return int(cursor.lastrowid)

    def set_password(self, username: str, password: str) -> None:
        username = username.strip()
        with self.connect(write=True) as conn:
            user = conn.execute("SELECT role FROM web_users WHERE username = ?", (username,)).fetchone()
            if not user:
                raise ValueError("账号不存在")
            minimum_length = 8 if str(user["role"] or "") == "plating" else 10
            if len(password) < minimum_length:
                raise ValueError(f"密码至少需要 {minimum_length} 位")
            cursor = conn.execute(
                "UPDATE web_users SET password_hash = ? WHERE username = ?",
                (hash_password(password), username),
            )
            if cursor.rowcount != 1:
                raise ValueError("账号不存在")
    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM web_users WHERE username = ? AND active = 1",
                (username.strip(),),
            ).fetchone()
        if not row or not verify_password(password, str(row["password_hash"])):
            return None
        user = dict(row)
        with self.connect(write=True) as conn:
            conn.execute(
                "UPDATE web_users SET last_login_at = ? WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), user["id"]),
            )
        return user

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, username, COALESCE(NULLIF(display_name, ''), username) AS display_name, role, active FROM web_users WHERE id = ? AND active = 1",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def audit(self, user: dict[str, Any], action: str, detail: str = "", ip: str = "") -> None:
        with self.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO audit_log (user_id, username, action, detail, ip) VALUES (?, ?, ?, ?, ?)",
                (user.get("id"), user.get("username"), action, detail[:1000], ip[:100]),
            )

    def pending_message_count(self) -> int:
        with self.connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM order_edit_requests WHERE status = 'pending'"
            ).fetchone()[0])

    def dashboard(self) -> dict[str, Any]:
        today = datetime.now().date().isoformat()
        with self.connect() as conn:
            order_count = int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
            today_count = int(conn.execute(
                "SELECT COUNT(*) FROM orders WHERE order_date = ?", (today,)
            ).fetchone()[0])
            unpaid_count = int(conn.execute(
                "SELECT COUNT(*) FROM orders WHERE paid_status = 0"
            ).fetchone()[0])
            outsource_unpaid = int(conn.execute(
                "SELECT COUNT(*) FROM outsource_records WHERE paid_status = 0"
            ).fetchone()[0])
            recent = conn.execute(
                "SELECT id, order_no, product_name, salesman, delivery_date FROM orders "
                "ORDER BY id DESC LIMIT 8"
            ).fetchall()
        return {
            "order_count": order_count,
            "today_count": today_count,
            "unpaid_count": unpaid_count,
            "outsource_unpaid": outsource_unpaid,
            "recent": [dict(row) for row in recent],
        }

    def pending_edit_request_count(self) -> int:
        with self.connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM order_edit_requests WHERE status = 'pending'"
            ).fetchone()[0])

    def list_edit_requests(self, status: str = "pending", requester_id: int | None = None) -> list[dict[str, Any]]:
        status = status.strip()
        user_filter = "" if requester_id is None else " AND r.requester_id = ?"
        args: list[Any] = [status, status]
        if requester_id is not None:
            args.append(int(requester_id))
        with self.connect() as conn:
            rows = conn.execute(
                f"""SELECT r.*, o.product_name, o.customer_name, o.salesman
                    FROM order_edit_requests r
                    LEFT JOIN orders o ON o.id = r.order_id
                    WHERE (? = '' OR r.status = ?){user_filter}
                    ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END,
                             r.created_at DESC, r.id DESC
                    LIMIT 200""",
                args,
            ).fetchall()
        return [dict(row) for row in rows]

    def replenishment_records(
        self,
        reported_from: str = "",
        reported_to: str = "",
        salesman: str | None = None,
        page: int = 1,
        page_size: int = 40,
    ) -> dict[str, Any]:
        reported_from = str(reported_from or "").strip()
        reported_to = str(reported_to or "").strip()
        page = max(int(page or 1), 1)
        page_size = max(int(page_size or 40), 1)
        offset = (page - 1) * page_size
        where = (
            "WHERE r.request_type = 'replenishment' AND r.status = 'approved' "
            "AND r.created_order_id IS NOT NULL "
            "AND (? = '' OR date(COALESCE(r.reviewed_at, r.created_at), '+8 hours') >= ?) "
            "AND (? = '' OR date(COALESCE(r.reviewed_at, r.created_at), '+8 hours') <= ?)"
        )
        args: list[Any] = [reported_from, reported_from, reported_to, reported_to]
        if salesman is not None:
            where += " AND COALESCE(o.salesman, '') = ?"
            args.append(str(salesman or "").strip())
        with self.connect() as conn:
            total = int(conn.execute(
                f"""SELECT COUNT(*)
                    FROM order_edit_requests r
                    LEFT JOIN orders o ON o.id = r.order_id
                    {where}""",
                args,
            ).fetchone()[0])
            rows = conn.execute(
                f"""SELECT r.id, r.order_id, r.order_no, r.created_order_id,
                           r.created_order_no AS serial_no,
                           r.supplement_quantity AS quantity,
                           r.requester_name, r.reason,
                           COALESCE(r.reviewed_at, r.created_at) AS occurred_at,
                           o.salesman
                    FROM order_edit_requests r
                    LEFT JOIN orders o ON o.id = r.order_id
                    {where}
                    ORDER BY COALESCE(r.reviewed_at, r.created_at) DESC, r.id DESC
                    LIMIT ? OFFSET ?""",
                (*args, page_size, offset),
            ).fetchall()
        return {
            "rows": [dict(row) for row in rows],
            "total": total,
            "page": page,
            "pages": max(1, (total + page_size - 1) // page_size),
        }

    def _check_edit_request_allowed(self, conn: sqlite3.Connection, order_id: int, user: dict[str, Any]) -> sqlite3.Row:
        order = conn.execute(
            "SELECT id, order_no, salesman FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not order:
            raise ValueError("订单不存在")
        if str(user.get("role") or "") == "sales":
            user_names = {
                str(user.get("username") or "").strip(),
                str(user.get("display_name") or "").strip(),
            }
            if str(order["salesman"] or "").strip() not in user_names:
                raise ValueError("只能申请修改自己的订单")
        return order

    def _pending_edit_request_exists(self, conn: sqlite3.Connection, order_id: int, user_id: int) -> bool:
        return bool(conn.execute(
            """SELECT id FROM order_edit_requests
               WHERE order_id = ? AND requester_id = ? AND status = 'pending'
                 AND request_type = 'edit'
               LIMIT 1""",
            (order_id, int(user_id or 0)),
        ).fetchone())

    def create_edit_request(self, order_id: int, user: dict[str, Any], reason: str) -> int:
        reason = reason.strip()
        if not reason:
            raise ValueError("请填写修改原因")
        if len(reason) > 1000:
            raise ValueError("修改原因不能超过 1000 个字")
        with self.connect(write=True) as conn:
            order = self._check_edit_request_allowed(conn, order_id, user)
            if self._pending_edit_request_exists(conn, order_id, int(user.get("id") or 0)):
                raise ValueError("这张订单已有待审批的修改申请")
            cursor = conn.execute(
                """INSERT INTO order_edit_requests
                   (order_id, order_no, requester_id, requester_name, reason, request_type)
                   VALUES (?, ?, ?, ?, ?, 'edit')""",
                (order_id, str(order["order_no"]), int(user.get("id") or 0), str(user.get("display_name") or user.get("username") or ""), reason),
            )
            return int(cursor.lastrowid)

    def create_proposed_edit_request(
        self,
        order_id: int,
        user: dict[str, Any],
        payload: dict[str, Any],
        change_summary: str,
    ) -> int:
        change_summary = str(change_summary or "").strip()
        if not change_summary:
            raise ValueError("没有检测到修改内容")
        if len(change_summary) > 1000:
            change_summary = change_summary[:997] + "..."
        with self.connect(write=True) as conn:
            order = self._check_edit_request_allowed(conn, order_id, user)
            if self._pending_edit_request_exists(conn, order_id, int(user.get("id") or 0)):
                raise ValueError("这张订单已有待审批的修改申请")
            cursor = conn.execute(
                """INSERT INTO order_edit_requests
                   (order_id, order_no, requester_id, requester_name, reason, request_type, proposed_payload_json)
                   VALUES (?, ?, ?, ?, ?, 'edit', ?)""",
                (
                    order_id,
                    str(order["order_no"]),
                    int(user.get("id") or 0),
                    str(user.get("display_name") or user.get("username") or ""),
                    change_summary,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return int(cursor.lastrowid)

    def create_replenishment_request(self, order_id: int, user: dict[str, Any], quantity: int, reason: str) -> int:
        quantity = int(quantity or 0)
        reason = str(reason or "").strip()
        if quantity <= 0:
            raise ValueError("补数数量必须大于 0")
        if not reason:
            raise ValueError("请填写补数原因")
        if len(reason) > 1000:
            raise ValueError("补数原因不能超过 1000 个字")
        with self.connect(write=True) as conn:
            order = conn.execute(
                "SELECT id, order_no FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            if not order:
                raise ValueError("订单不存在")
            existing = conn.execute(
                """SELECT id FROM order_edit_requests
                   WHERE order_id = ? AND requester_id = ? AND status = 'pending'
                     AND request_type = 'replenishment'
                   LIMIT 1""",
                (order_id, int(user.get("id") or 0)),
            ).fetchone()
            if existing:
                raise ValueError("这张订单已有待审批的补数申请")
            requester_name = str(user.get("display_name") or user.get("username") or "")
            cursor = conn.execute(
                """INSERT INTO order_edit_requests
                   (order_id, order_no, requester_id, requester_name, reason, request_type, supplement_quantity)
                   VALUES (?, ?, ?, ?, ?, 'replenishment', ?)""",
                (
                    order_id,
                    str(order["order_no"]),
                    int(user.get("id") or 0),
                    requester_name,
                    reason,
                    quantity,
                ),
            )
            return int(cursor.lastrowid)

    def create_workshop_quantity_request(
        self,
        record_id: int,
        department_key: str,
        user: dict[str, Any],
        quantity: int,
        unit_price: float,
        reason: str,
        mold_fields: dict[str, str] | None = None,
    ) -> int:
        quantity = int(quantity or 0)
        reason = str(reason or "").strip()
        department_key = str(department_key or "").strip()
        if quantity <= 0:
            raise ValueError("数量必须大于 0")
        if unit_price < 0:
            raise ValueError("金额不能小于 0")
        if not reason:
            raise ValueError("请填写修改原因")
        if len(reason) > 1000:
            raise ValueError("修改原因不能超过 1000 个字")
        with self.connect(write=True) as conn:
            record = conn.execute(
                """SELECT w.id, w.order_id, w.order_no, w.department_key, w.department_name, w.quantity, w.unit_price, w.material, w.size_text, w.spec
                   FROM workshop_records w
                   WHERE w.id = ? AND (? = '' OR w.department_key = ?)""",
                (int(record_id), department_key, department_key),
            ).fetchone()
            if not record:
                raise ValueError("车间报到记录不存在")
            details = {}
            changes = []
            if department_key == "mold" and mold_fields:
                for key, label in (("material", "材质"), ("size_text", "尺寸"), ("spec", "规格")):
                    if (record[key] or "") != mold_fields[key]:
                        details[key] = mold_fields[key]
                        changes.append(f"{label}从{record[key] or '空'}修改为{details[key] or '空'}")
            if not changes and int(record["quantity"] or 1) == quantity and abs(float(record["unit_price"] or 0) - unit_price) < 1e-9:
                raise ValueError("记录没有变化")
            existing = conn.execute(
                """SELECT id FROM order_edit_requests
                   WHERE workshop_record_id = ? AND requester_id = ? AND status = 'pending'
                     AND request_type = 'workshop_quantity'
                   LIMIT 1""",
                (int(record_id), int(user.get("id") or 0)),
            ).fetchone()
            if existing:
                raise ValueError("这条刻模记录已有待审批的数量修改申请")
            old_quantity = int(record["quantity"] or 1)
            old_unit_price = float(record["unit_price"] or 0)
            if old_quantity != quantity:
                changes.append(f"数量从{old_quantity}修改为{quantity}")
            if abs(old_unit_price - unit_price) >= 1e-9:
                changes.append(f"金额从{old_unit_price:g}修改为{unit_price:g}")
            summary = f"{record['department_name']}" + "，".join(changes) + f"；原因：{reason}"
            cursor = conn.execute(
                """INSERT INTO order_edit_requests
                   (order_id, order_no, requester_id, requester_name, reason, request_type,
                    supplement_quantity, workshop_record_id, proposed_payload_json)
                   VALUES (?, ?, ?, ?, ?, 'workshop_quantity', ?, ?, ?)""",
                (
                    int(record["order_id"]),
                    str(record["order_no"]),
                    int(user.get("id") or 0),
                    str(user.get("display_name") or user.get("username") or ""),
                    summary[:1000],
                    quantity,
                    int(record_id),
                    json.dumps({"quantity": quantity, "unit_price": unit_price, **details}, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return int(cursor.lastrowid)

    def _create_replenishment_order(self, conn: sqlite3.Connection, request_row: sqlite3.Row) -> tuple[int, str]:
        source = conn.execute("SELECT * FROM orders WHERE id = ?", (int(request_row["order_id"]),)).fetchone()
        if not source:
            raise ValueError("订单不存在")
        quantity = int(request_row["supplement_quantity"] or 0)
        if quantity <= 0:
            raise ValueError("补数数量必须大于 0")
        payload = {column: source[column] for column in ORDER_COLUMNS}
        prefix_no = int(payload.get("customer_code") or payload.get("order_prefix_no") or 1)
        source_order_no = str(source["order_no"] or "")
        replenishment_base_no = source_order_no[3:] if source_order_no.upper().startswith("TWD") else source_order_no
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            candidate_order_no = f"{letter}{replenishment_base_no}"
            if not conn.execute("SELECT 1 FROM orders WHERE order_no = ?", (candidate_order_no,)).fetchone():
                payload["order_no"] = candidate_order_no
                break
        else:
            raise ValueError("该订单补数单号已用尽 A-Z")
        payload["order_type"] = f"补数单（{request_row['requester_name']}）"
        payload["quantity"] = quantity
        payload["spare_quantity"] = 0
        payload["unit_price"] = 0
        payload["price_tiers_json"] = "[]"
        payload["extra_fee"] = 0
        reason = str(request_row["reason"] or "").strip()
        if reason:
            reason_line = f"\u8865\u6570\u539f\u56e0\uff1a{reason}"
            existing_note = str(payload.get("global_note") or "").strip()
            payload["global_note"] = f"{existing_note}\n{reason_line}" if existing_note else reason_line
            payload["global_note_red"] = 1
        payload["paid_status"] = 0
        payload["shipped_status"] = 0
        payload["invoice_status"] = 0
        payload["order_prefix_no"] = prefix_no
        payload["customer_code"] = prefix_no
        values = [payload.get(column) for column in ORDER_COLUMNS]
        placeholders = ", ".join("?" for _ in ORDER_COLUMNS)
        cursor = conn.execute(
            f"INSERT INTO orders ({', '.join(ORDER_COLUMNS)}) VALUES ({placeholders})",
            values,
        )
        return int(cursor.lastrowid), str(payload["order_no"])

    def review_edit_request(
        self,
        request_id: int,
        admin: dict[str, Any],
        approved: bool,
        note: str = "",
    ) -> str:
        status = "approved" if approved else "rejected"
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM order_edit_requests WHERE id = ?", (request_id,)
            ).fetchone()
            if not row:
                raise ValueError("申请不存在")
            if str(row["status"]) != "pending":
                raise ValueError("该申请已处理")
            created_order_id = None
            created_order_no = None
            request_type = str(row["request_type"] or "edit")
            if approved and request_type == "replenishment":
                created_order_id, created_order_no = self._create_replenishment_order(conn, row)
            elif approved and request_type == "edit" and row["proposed_payload_json"]:
                payload = json.loads(str(row["proposed_payload_json"]))
                if not self._update_order_with_payload(conn, int(row["order_id"]), payload, int(row["requester_id"] or 0) or None):
                    raise ValueError("订单不存在")
            elif approved and request_type == "workshop_quantity":
                payload = json.loads(str(row["proposed_payload_json"] or "{}"))
                quantity = int(payload.get("quantity") or row["supplement_quantity"] or 0)
                unit_price = float(payload.get("unit_price") or 0)
                if quantity <= 0:
                    raise ValueError("数量必须大于 0")
                cursor = conn.execute(
                    """UPDATE workshop_records SET quantity = ?, unit_price = ?,
                       material = COALESCE(?, material), size_text = COALESCE(?, size_text),
                       spec = COALESCE(?, spec) WHERE id = ? AND order_id = ?""",
                    (quantity, unit_price, payload.get("material"), payload.get("size_text"), payload.get("spec"),
                     int(row["workshop_record_id"] or 0), int(row["order_id"])),
                )
                if cursor.rowcount != 1:
                    raise ValueError("车间报到记录不存在")
            elif approved and request_type == "plating_update":
                payload = self._clean_plating_record_values(json.loads(str(row["proposed_payload_json"] or "{}")))
                cursor = conn.execute(
                    """UPDATE workshop_records
                       SET material = ?, spec = ?, size_text = ?, note_text = ?,
                           quantity = ?, unit_price = ?, manual_amount = ?
                       WHERE id = ? AND order_id = ? AND department_key = 'plating'""",
                    (
                        payload["process_name"], payload["process_name_2"], payload["size_text"], payload["remark"],
                        payload["quantity"], payload["unit_price"], payload["amount"],
                        int(row["workshop_record_id"] or 0), int(row["order_id"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("电镀记录不存在")
            elif approved and request_type == "plating_delete":
                cursor = conn.execute(
                    """DELETE FROM workshop_records
                       WHERE id = ? AND order_id = ? AND department_key = 'plating'""",
                    (int(row["workshop_record_id"] or 0), int(row["order_id"])),
                )
                if cursor.rowcount != 1:
                    raise ValueError("电镀记录不存在")
            elif approved and request_type == "workshop_update":
                payload = self._clean_workshop_record_request_values(json.loads(str(row["proposed_payload_json"] or "{}")))
                cursor = conn.execute(
                    """UPDATE workshop_records
                       SET quantity = ?, unit_price = ?, mold_fee = ?, note_text = ?, record_type = ?
                       WHERE id = ? AND order_id = ? AND department_key = 'uv'""",
                    (
                        payload["quantity"], payload["unit_price"], payload["mold_fee"],
                        payload["note_text"], payload["record_type"],
                        int(row["workshop_record_id"] or 0), int(row["order_id"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("UV记录不存在")
            elif approved and request_type == "workshop_delete":
                cursor = conn.execute(
                    "DELETE FROM workshop_records WHERE id = ? AND order_id = ? AND department_key = 'uv'",
                    (int(row["workshop_record_id"] or 0), int(row["order_id"])),
                )
                if cursor.rowcount != 1:
                    raise ValueError("UV记录不存在")
            conn.execute(
                """UPDATE order_edit_requests
                   SET status = ?, reviewer_id = ?, reviewer_name = ?, review_note = ?,
                       reviewed_at = CURRENT_TIMESTAMP, created_order_id = ?, created_order_no = ?
                   WHERE id = ?""",
                (
                    status,
                    int(admin.get("id") or 0),
                    str(admin.get("display_name") or admin.get("username") or ""),
                    note.strip()[:1000],
                    created_order_id,
                    created_order_no,
                    request_id,
                ),
            )
            return created_order_no or str(row["order_no"])

    def edit_request_for_edit(self, request_id: int, order_id: int, user_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM order_edit_requests
                   WHERE id = ? AND order_id = ? AND requester_id = ?
                     AND status = 'approved' AND consumed_at IS NULL
                     AND request_type = 'edit'
                   LIMIT 1""",
                (request_id, order_id, user_id),
            ).fetchone()
        return dict(row) if row else None
    def approved_edit_request(self, order_id: int, user_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM order_edit_requests
                   WHERE order_id = ? AND requester_id = ? AND status = 'approved'
                     AND consumed_at IS NULL
                     AND request_type = 'edit'
                   ORDER BY reviewed_at DESC, id DESC LIMIT 1""",
                (order_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def approved_edit_order_ids(self, user_id: int) -> set[int]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT DISTINCT order_id FROM order_edit_requests
                   WHERE requester_id = ? AND status = 'approved' AND consumed_at IS NULL
                     AND request_type = 'edit'""",
                (user_id,),
            ).fetchall()
        return {int(row[0]) for row in rows}

    def consume_edit_request(self, request_id: int) -> None:
        with self.connect(write=True) as conn:
            conn.execute(
                "UPDATE order_edit_requests SET consumed_at = CURRENT_TIMESTAMP WHERE id = ?",
                (request_id,),
            )
    def list_orders(
        self,
        keyword: str = "",
        page: int = 1,
        page_size: int = 30,
        salesman: str | None = None,
    ) -> dict[str, Any]:
        keyword = keyword.strip()
        salesman = salesman.strip() if salesman is not None else None
        page = max(page, 1)
        offset = (page - 1) * page_size
        where = "WHERE (? = '' OR order_no LIKE ? OR customer_name LIKE ? OR product_name LIKE ? OR salesman LIKE ? OR bi_no LIKE ? OR production_no LIKE ?)"
        like = f"%{keyword}%"
        args: list[Any] = [keyword, like, like, like, like, like, like]
        order_by = "id DESC"
        if salesman:
            where += " AND salesman = ?"
            args.append(salesman)
            order_by = "shipped_status ASC, CASE WHEN delivery_date IS NULL OR TRIM(delivery_date) = '' THEN 1 ELSE 0 END, delivery_date ASC, id DESC"
        with self.connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM orders {where}", args).fetchone()[0])
            rows = conn.execute(
                f"""SELECT id, order_no, customer_code, customer_name, product_name,
                           order_type, salesman, bi_no, production_no, quantity, spare_quantity, quantity_unit, order_date,
                           delivery_date, unit_price, price_tiers_json, extra_fee, paid_status, shipped_status, image_paths_json
                    FROM orders {where} ORDER BY {order_by} LIMIT ? OFFSET ?""",
                (*args, page_size, offset),
            ).fetchall()
        result_rows = []
        for row in rows:
            item = dict(row)
            item["amount"] = order_receivable_amount(item)
            item["multi_price"] = bool(price_tiers_from_json(item.get("price_tiers_json")))
            try:
                image_names = json.loads(str(item.get("image_paths_json") or "[]"))
            except (TypeError, ValueError, json.JSONDecodeError):
                image_names = []
            item["has_image"] = bool(isinstance(image_names, list) and image_names)
            result_rows.append(item)
        return {"rows": result_rows, "total": total, "page": page,
                "pages": max(1, (total + page_size - 1) // page_size)}

    def get_order(self, order_id: int) -> dict[str, Any] | None:
        return self.legacy.get_order(order_id)

    @staticmethod
    def _is_auto_order_no(order_no: str) -> bool:
        return bool(re.fullmatch(r"TWD\d+-\d{9}", str(order_no or "").strip()))

    @staticmethod
    def _order_no_suffix(order_no: str) -> str:
        clean = str(order_no or "").strip()
        return clean.split("-", 1)[1] if "-" in clean else ""

    @staticmethod
    def _order_no_taken(
        conn: sqlite3.Connection,
        order_no: str,
        *,
        exclude_order_id: int | None = None,
        allowed_order_no: str = "",
        allowed_user_id: int | None = None,
    ) -> bool:
        order_no = str(order_no or "").strip()
        if not order_no:
            return False
        normalized_order_no = normalize_scanned_order_no(order_no)
        order_rows = conn.execute(
            "SELECT id FROM orders WHERE order_no = ? OR REPLACE(order_no, ' ', '') = ?",
            (order_no, normalized_order_no),
        ).fetchall()
        for row in order_rows:
            if exclude_order_id is not None and int(row["id"]) == int(exclude_order_id):
                continue
            return True
        reservation_rows = conn.execute(
            "SELECT order_no, reserved_by, used_at, used_order_id FROM order_no_reservations WHERE order_no = ?",
            (order_no,),
        ).fetchall()
        for row in reservation_rows:
            if exclude_order_id is not None and int(row["used_order_id"] or 0) == int(exclude_order_id):
                continue
            if (
                allowed_order_no
                and str(row["order_no"] or "") == allowed_order_no
                and not row["used_at"]
                and int(row["reserved_by"] or 0) == int(allowed_user_id or 0)
            ):
                continue
            return True
        return False

    @staticmethod
    def _find_order_by_scanned_no(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row | None:
        clean = normalize_scanned_order_no(order_no)
        candidates = [clean]
        base_order_no = scanned_order_no_base_candidate(clean)
        if base_order_no:
            candidates.append(base_order_no)
        for candidate in dict.fromkeys(item for item in candidates if item):
            row = conn.execute(
                """SELECT * FROM orders
                   WHERE order_no = ? OR REPLACE(order_no, ' ', '') = ?
                   ORDER BY id DESC LIMIT 1""",
                (candidate, candidate),
            ).fetchone()
            if row:
                return row
        return None

    @classmethod
    def _next_order_no(cls, conn: sqlite3.Connection, order_date: str, prefix_no: int) -> str:
        month_start = f"{order_date[:7]}-01"
        if order_date[5:7] == "12":
            month_end = f"{int(order_date[:4]) + 1:04d}-01-01"
        else:
            month_end = f"{order_date[:5]}{int(order_date[5:7]) + 1:02d}-01"
        max_sequence = 0
        pattern = f"TWD{prefix_no}-______%"
        for value in conn.execute(
            """SELECT order_no FROM orders
               WHERE order_prefix_no = ? AND order_date >= ? AND order_date < ? AND order_no LIKE ?
               UNION ALL
               SELECT order_no FROM order_no_reservations
               WHERE order_prefix_no = ? AND order_date >= ? AND order_date < ? AND order_no LIKE ?""",
            (prefix_no, month_start, month_end, pattern, prefix_no, month_start, month_end, pattern),
        ).fetchall():
            suffix = cls._order_no_suffix(str(value[0] or ""))
            if len(suffix) == 9 and suffix.isdigit() and suffix[:4] == order_date[2:4] + order_date[5:7]:
                max_sequence = max(max_sequence, int(suffix[-3:]))
        sequence = max_sequence + 1
        date_part = order_date[2:].replace("-", "")
        while True:
            order_no = f"TWD{prefix_no}-{date_part}{sequence:03d}"
            if not cls._order_no_taken(conn, order_no):
                return order_no
            sequence += 1

    def reserve_order_no(
        self,
        order_date: str,
        order_prefix_no: int = 1,
        user_id: int | None = None,
        *,
        force_new: bool = False,
    ) -> str:
        order_date = str(order_date or "").strip()
        prefix_no = int(order_prefix_no or 0)
        normalized_user_id = int(user_id or 0) or None
        with self.connect(write=True) as conn:
            self._customer_for_code(conn, prefix_no)
            if not force_new and normalized_user_id:
                existing = conn.execute(
                    """SELECT order_no FROM order_no_reservations
                       WHERE order_date = ? AND order_prefix_no = ? AND reserved_by = ?
                         AND used_at IS NULL AND used_order_id IS NULL
                       ORDER BY id DESC LIMIT 1""",
                    (order_date, prefix_no, normalized_user_id),
                ).fetchone()
                if existing and not self._order_no_taken(
                    conn,
                    str(existing["order_no"]),
                    allowed_order_no=str(existing["order_no"]),
                    allowed_user_id=normalized_user_id,
                ):
                    return str(existing["order_no"])
            while True:
                order_no = self._next_order_no(conn, order_date, prefix_no)
                try:
                    conn.execute(
                        """INSERT INTO order_no_reservations
                           (order_no, order_date, order_prefix_no, reserved_by)
                           VALUES (?, ?, ?, ?)""",
                        (order_no, order_date, prefix_no, normalized_user_id),
                    )
                    return order_no
                except sqlite3.IntegrityError:
                    continue

    def preview_order_no(self, order_date: str, order_prefix_no: int = 1) -> str:
        order_date = str(order_date or "").strip()
        prefix_no = int(order_prefix_no or 0)
        with self.connect() as conn:
            self._customer_for_code(conn, prefix_no)
            return self._next_order_no(conn, order_date, prefix_no)

    @staticmethod
    def _consume_order_no_reservation(
        conn: sqlite3.Connection,
        order_no: str,
        user_id: int | None,
        order_id: int,
    ) -> None:
        reservation = conn.execute(
            """SELECT id, reserved_by, used_at, used_order_id
               FROM order_no_reservations
               WHERE order_no = ?""",
            (order_no,),
        ).fetchone()
        if not reservation:
            return
        if reservation["used_at"]:
            if int(reservation["used_order_id"] or 0) == int(order_id):
                return
            raise ValueError("订单编号已被占用，请重新生成")
        reserved_by = int(reservation["reserved_by"] or 0)
        current_user = int(user_id or 0)
        if reserved_by and current_user and reserved_by != current_user:
            raise ValueError("订单编号已被其他用户占用，请重新生成")
        conn.execute(
            """UPDATE order_no_reservations
               SET used_order_id = ?, used_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (order_id, int(reservation["id"])),
        )

    def create_order(self, payload: dict[str, Any]) -> tuple[int, str]:
        payload = dict(payload)
        reservation_user_id = payload.pop("_reservation_user_id", None)
        manual_order_no = bool(payload.pop("_manual_order_no", False))
        order_date = str(payload.get("order_date") or "").strip()
        if not order_date:
            raise ValueError("下单日期不能为空")
        prefix_no = int(payload.get("customer_code") or payload.get("order_prefix_no") or 0)
        requested_order_no = normalize_scanned_order_no(payload.get("order_no"))
        if len(requested_order_no) > 100:
            raise ValueError("订单编号不能超过 100 个字符")
        with self.connect(write=True) as conn:
            customer = self._customer_for_code(conn, prefix_no)
            expected_prefix = f"TWD{prefix_no}-"
            if requested_order_no and not manual_order_no and not requested_order_no.startswith(expected_prefix):
                raise ValueError(f"Order number must start with {expected_prefix}")
            order_no = requested_order_no or self._next_order_no(conn, order_date, prefix_no)
            if not manual_order_no and self._order_no_taken(conn, order_no, allowed_order_no=order_no, allowed_user_id=reservation_user_id):
                raise ValueError("订单编号已被占用，请重新生成订单编号或勾选手动填写")
            payload["order_no"] = order_no
            payload["order_prefix_no"] = prefix_no
            payload["customer_code"] = prefix_no
            payload["customer_name"] = str(customer["name"])
            required_defaults = {
                "quantity_unit": "个", "spare_quantity": 0, "paid_status": 0, "shipped_status": 0, "shipped_at": None, "invoice_status": 0, "order_prefix_no": prefix_no,
                "size_as_sample": 0, "materials_json": "[]", "plating_json": "[]",
                "accessories_json": "[]", "polishing_json": "[]", "coloring_json": "[]",
                "resin_json": "[]", "packaging_json": "[]", "price_tiers_json": "[]", "image_paths_json": "[]", "component_parts_json": "[]",
                "material_note_red": 1, "plating_note_red": 1, "accessories_note_red": 1,
                "polishing_note_red": 1, "coloring_note_red": 1, "resin_note_red": 1,
                "packaging_note_red": 1, "back_mode_note_red": 1, "global_note_font_size": 11.5, "global_note_red": 1,
            }
            values = [required_defaults.get(col) if payload.get(col) is None and col in required_defaults else payload.get(col)
                      for col in ORDER_COLUMNS]
            placeholders = ", ".join("?" for _ in ORDER_COLUMNS)
            cursor = conn.execute(
                f"INSERT INTO orders ({', '.join(ORDER_COLUMNS)}) VALUES ({placeholders})",
                values,
            )
            order_id = int(cursor.lastrowid)
            if not manual_order_no:
                self._consume_order_no_reservation(conn, order_no, reservation_user_id, order_id)
            return order_id, order_no

    def update_order(self, order_id: int, payload: dict[str, Any], reservation_user_id: int | None = None) -> bool:
        payload = dict(payload)
        manual_order_no = bool(payload.pop("_manual_order_no", False))
        assignments = ", ".join(f"{column} = ?" for column in ORDER_COLUMNS)
        with self.connect(write=True) as conn:
            existing = conn.execute("SELECT order_no FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not existing:
                return False
            prefix_no = int(payload.get("customer_code") or payload.get("order_prefix_no") or 0)
            customer = self._customer_for_code(conn, prefix_no)
            payload["order_prefix_no"] = prefix_no
            payload["customer_code"] = prefix_no
            payload["customer_name"] = str(customer["name"])
            order_no = normalize_scanned_order_no(payload.get("order_no"))
            payload["order_no"] = order_no
            order_no_changed = normalize_scanned_order_no(existing["order_no"]) != order_no
            if order_no_changed and not manual_order_no and self._order_no_taken(conn, order_no, exclude_order_id=order_id, allowed_order_no=order_no, allowed_user_id=reservation_user_id):
                raise ValueError("订单编号已被占用，请重新生成订单编号或勾选手动填写")
            values = [payload.get(column) for column in ORDER_COLUMNS]
            cursor = conn.execute(
                f"UPDATE orders SET {assignments} WHERE id = ?",
                (*values, order_id),
            )
            if order_no_changed and cursor.rowcount == 1 and not manual_order_no:
                self._consume_order_no_reservation(conn, order_no, reservation_user_id, order_id)
            return cursor.rowcount == 1

    def _update_order_with_payload(self, conn: sqlite3.Connection, order_id: int, payload: dict[str, Any], reservation_user_id: int | None = None) -> bool:
        payload = dict(payload)
        manual_order_no = bool(payload.pop("_manual_order_no", False))
        existing = conn.execute("SELECT order_no FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not existing:
            return False
        prefix_no = int(payload.get("customer_code") or payload.get("order_prefix_no") or 0)
        customer = self._customer_for_code(conn, prefix_no)
        payload["order_prefix_no"] = prefix_no
        payload["customer_code"] = prefix_no
        payload["customer_name"] = str(customer["name"])
        order_no = normalize_scanned_order_no(payload.get("order_no"))
        payload["order_no"] = order_no
        order_no_changed = normalize_scanned_order_no(existing["order_no"]) != order_no
        if order_no_changed and not manual_order_no and self._order_no_taken(conn, order_no, exclude_order_id=order_id, allowed_order_no=order_no, allowed_user_id=reservation_user_id):
            raise ValueError("订单编号已被占用，请重新生成订单编号或勾选手动填写")
        assignments = ", ".join(f"{column} = ?" for column in ORDER_COLUMNS)
        values = [payload.get(column) for column in ORDER_COLUMNS]
        cursor = conn.execute(
            f"UPDATE orders SET {assignments} WHERE id = ?",
            (*values, order_id),
        )
        if order_no_changed and cursor.rowcount == 1 and not manual_order_no:
            self._consume_order_no_reservation(conn, order_no, reservation_user_id, order_id)
        return cursor.rowcount == 1

    def delete_order(self, order_id: int) -> str:
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT order_no FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            if not row:
                raise ValueError("订单不存在")
            linked = int(conn.execute(
                "SELECT COUNT(*) FROM outsource_records WHERE order_id = ?", (order_id,)
            ).fetchone()[0])
            if linked:
                raise ValueError(
                    f"该订单存在 {linked} 条外发记录，请先删除外发记录"
                )
            conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
            return str(row["order_no"])

    def finance_orders(
        self,
        keyword: str = "",
        keyword2: str = "",
        shipped_from: str = "",
        shipped_to: str = "",
        paid_status: str = "",
        shipped_status: str = "",
        page: int = 1,
        page_size: int = 40,
        order_numbers: list[str] | None = None,
    ) -> dict[str, Any]:
        keyword = keyword.strip()
        keyword2 = keyword2.strip()
        shipped_from = shipped_from.strip()
        shipped_to = shipped_to.strip()
        paid_status = paid_status.strip()
        shipped_status = shipped_status.strip()
        page = max(page, 1)
        offset = (page - 1) * page_size
        where = """WHERE (? = '' OR order_no LIKE ? OR customer_name LIKE ? OR bi_no LIKE ? OR production_no LIKE ?)
                   AND (? = '' OR order_no LIKE ? OR customer_name LIKE ? OR bi_no LIKE ? OR production_no LIKE ?)
                   AND (? = '' OR shipped_at >= ?)
                   AND (? = '' OR shipped_at < date(?, '+1 day'))"""
        like = f"%{keyword}%"
        like2 = f"%{keyword2}%"
        args: list[Any] = [keyword, like, like, like, like, keyword2, like2, like2, like2, like2, shipped_from, shipped_from, shipped_to, shipped_to]
        if paid_status in {"paid", "unpaid"}:
            where += " AND paid_status = ?"
            args.append(1 if paid_status == "paid" else 0)
        if shipped_status in {"shipped", "unshipped"}:
            where += " AND shipped_status = ?"
            args.append(1 if shipped_status == "shipped" else 0)
        normalized_order_numbers = list(dict.fromkeys(
            normalize_scanned_order_no(value) for value in (order_numbers or [])
            if normalize_scanned_order_no(value)
        ))
        if normalized_order_numbers:
            placeholders = ", ".join("?" for _ in normalized_order_numbers)
            where += f" AND REPLACE(order_no, ' ', '') IN ({placeholders})"
            args.extend(normalized_order_numbers)
        with self.connect() as conn:
            existing_order_numbers: set[str] = set()
            if normalized_order_numbers:
                placeholders = ", ".join("?" for _ in normalized_order_numbers)
                existing_order_numbers = {
                    normalize_scanned_order_no(row["order_no"])
                    for row in conn.execute(
                        f"SELECT order_no FROM orders WHERE REPLACE(order_no, ' ', '') IN ({placeholders})",
                        normalized_order_numbers,
                    ).fetchall()
                }
            total = int(conn.execute(f"SELECT COUNT(*) FROM orders {where}", args).fetchone()[0])
            all_amount_rows = conn.execute(
                f"""SELECT quantity, unit_price, price_tiers_json, extra_fee, paid_status
                    FROM orders {where}""",
                args,
            ).fetchall()
            unpaid_total = sum(
                order_receivable_amount(dict(row)) for row in all_amount_rows if not int(row["paid_status"] or 0)
            )
            rows = conn.execute(
                f"""SELECT id, order_no, customer_code, customer_name, bi_no,
                           production_no, quantity, quantity_unit,
                           unit_price, price_tiers_json, extra_fee, paid_status,
                           shipped_status, shipped_at, invoice_status, order_date
                    FROM orders {where} ORDER BY COALESCE(shipped_at, '') DESC, order_date DESC, id DESC LIMIT ? OFFSET ?""",
                (*args, page_size, offset),
            ).fetchall()
        result_rows = []
        for row in rows:
            item = dict(row)
            item["amount"] = order_receivable_amount(item)
            item["multi_price"] = bool(price_tiers_from_json(item.get("price_tiers_json")))
            result_rows.append(item)
        return {"rows": result_rows, "total": total, "page": page,
                "pages": max(1, (total + page_size - 1) // page_size),
                "unpaid_total": unpaid_total,
                "unmatched_order_numbers": [
                    order_no for order_no in normalized_order_numbers
                    if order_no not in existing_order_numbers
                ]}

    @staticmethod
    def _normalized_ids(values: list[int]) -> list[int]:
        return sorted({int(value) for value in values if int(value) > 0})

    @staticmethod
    def _id_chunks(ids: list[int], size: int = 800) -> Iterator[list[int]]:
        for index in range(0, len(ids), size):
            yield ids[index:index + size]

    def finance_order_rows(self, order_ids: list[int]) -> list[dict[str, Any]]:
        ids = self._normalized_ids(order_ids)
        if not ids:
            return []
        rows: list[Any] = []
        with self.connect() as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(conn.execute(
                    f"""SELECT id, order_no, customer_code, customer_name, bi_no,
                               production_no, product_name, quantity, quantity_unit,
                               unit_price, price_tiers_json, extra_fee, paid_status, shipped_status, shipped_at, invoice_status, order_date
                        FROM orders WHERE id IN ({placeholders})""",
                    chunk,
                ).fetchall())
        result_rows = []
        for row in rows:
            item = dict(row)
            item["amount"] = order_receivable_amount(item)
            item["multi_price"] = bool(price_tiers_from_json(item.get("price_tiers_json")))
            result_rows.append(item)
        result_rows.sort(key=lambda item: (item.get("order_date") or "", int(item.get("id") or 0)), reverse=True)
        return result_rows

    def order_pdf_rows(self, order_ids: list[int]) -> list[dict[str, Any]]:
        ids = self._normalized_ids(order_ids)
        if not ids:
            return []
        rows: list[Any] = []
        with self.connect() as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(conn.execute(f"SELECT * FROM orders WHERE id IN ({placeholders})", chunk).fetchall())
        result_rows = [dict(row) for row in rows]
        result_rows.sort(key=lambda item: (item.get("order_date") or "", int(item.get("id") or 0)), reverse=True)
        return result_rows
    def set_order_paid_many(self, order_ids: list[int], paid: bool) -> int:
        ids = self._normalized_ids(order_ids)
        if not ids:
            return 0
        changed = 0
        with self.connect(write=True) as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"UPDATE orders SET paid_status = ? WHERE id IN ({placeholders})",
                    (int(paid), *chunk),
                )
                changed += int(cursor.rowcount)
        return changed

    def set_order_paid(self, order_id: int, paid: bool) -> None:
        self.set_order_paid_many([order_id], paid)

    def set_order_invoice_many(self, order_ids: list[int], invoiced: bool) -> int:
        ids = self._normalized_ids(order_ids)
        if not ids:
            return 0
        changed = 0
        with self.connect(write=True) as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"UPDATE orders SET invoice_status = ? WHERE id IN ({placeholders})",
                    (int(invoiced), *chunk),
                )
                changed += int(cursor.rowcount)
        return changed

    def set_order_shipped(self, order_id: int, shipped: bool) -> None:
        with self.connect(write=True) as conn:
            conn.execute(
                "UPDATE orders SET shipped_status = ?, shipped_at = CASE WHEN ? THEN COALESCE(shipped_at, CURRENT_TIMESTAMP) ELSE NULL END WHERE id = ?",
                (int(shipped), int(shipped), order_id),
            )

    def set_orders_shipped_many(self, order_ids: list[int], shipped: bool = True) -> int:
        ids = self._normalized_ids(order_ids)
        if not ids:
            return 0
        changed = 0
        with self.connect(write=True) as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"""UPDATE orders
                        SET shipped_status = ?,
                            shipped_at = CASE WHEN ? THEN COALESCE(shipped_at, CURRENT_TIMESTAMP) ELSE NULL END
                        WHERE id IN ({placeholders})""",
                    (int(shipped), int(shipped), *chunk),
                )
                changed += int(cursor.rowcount)
        return changed

    def ship_orders_with_updates(self, rows: list[dict[str, Any]]) -> int:
        clean_rows: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for row in rows:
            raw_values = (row.get("quantity"), row.get("unit_price"), row.get("extra_fee"))
            if any(value is None or not str(value).strip() for value in raw_values):
                raise ValueError("请填写数量、单价和附加费")
            try:
                order_id = int(row.get("order_id") or 0)
                raw_quantity = float(raw_values[0])
                unit_price = float(raw_values[1])
                extra_fee = float(raw_values[2])
            except (TypeError, ValueError):
                raise ValueError("数量、单价和附加费必须是有效数字")
            if order_id <= 0:
                raise ValueError("订单不存在")
            if order_id in seen_ids:
                raise ValueError("同一订单不能重复加入缓存区")
            if not raw_quantity.is_integer() or raw_quantity <= 0:
                raise ValueError("数量必须是大于 0 的整数")
            if not all(math.isfinite(value) for value in (unit_price, extra_fee)):
                raise ValueError("单价和附加费必须是有限数字")
            if unit_price < 0 or extra_fee < 0:
                raise ValueError("单价和附加费不能为负数")
            seen_ids.add(order_id)
            clean_rows.append({
                "order_id": order_id,
                "quantity": int(raw_quantity),
                "unit_price": unit_price,
                "extra_fee": extra_fee,
            })
        if not clean_rows:
            raise ValueError("请至少扫描或录入一个订单")

        changed = 0
        with self.connect(write=True) as conn:
            for row in clean_rows:
                existing = conn.execute(
                    """SELECT order_no, quantity, unit_price, price_tiers_json, shipped_status
                       FROM orders WHERE id = ?""",
                    (row["order_id"],),
                ).fetchone()
                if not existing:
                    raise ValueError("订单不存在")
                if int(existing["shipped_status"] or 0):
                    raise ValueError(f"订单 {existing['order_no']} 已出货")
                pricing_changed = (
                    int(existing["quantity"] or 0) != row["quantity"]
                    or abs(float(existing["unit_price"] or 0) - row["unit_price"]) > 1e-9
                )
                price_tiers_json = str(existing["price_tiers_json"] or "[]")
                if pricing_changed and price_tiers_from_json(price_tiers_json):
                    price_tiers_json = "[]"
                cursor = conn.execute(
                    """UPDATE orders
                       SET quantity = ?, unit_price = ?, extra_fee = ?, price_tiers_json = ?,
                           shipped_status = 1, shipped_at = COALESCE(shipped_at, CURRENT_TIMESTAMP)
                       WHERE id = ?""",
                    (
                        row["quantity"], row["unit_price"], row["extra_fee"],
                        price_tiers_json, row["order_id"],
                    ),
                )
                changed += int(cursor.rowcount)
        return changed

    def shipping_order(self, order_no: str) -> dict[str, Any] | None:
        order_no = normalize_scanned_order_no(order_no)
        if not order_no:
            return None
        with self.connect() as conn:
            row = self._find_order_by_scanned_no(conn, order_no)
        if not row:
            return None
        item = {
            "id": row["id"],
            "order_no": row["order_no"],
            "customer_name": row["customer_name"],
            "product_name": row["product_name"],
            "quantity": row["quantity"],
            "spare_quantity": row["spare_quantity"],
            "quantity_unit": row["quantity_unit"],
            "unit_price": row["unit_price"],
            "price_tiers_json": row["price_tiers_json"],
            "extra_fee": row["extra_fee"],
            "image_paths_json": row["image_paths_json"],
            "delivery_date": row["delivery_date"],
            "shipped_status": row["shipped_status"],
        }
        item["amount"] = order_receivable_amount(item)
        item["multi_price"] = bool(price_tiers_from_json(item.get("price_tiers_json")))
        return item

    def ship_workshop_orders(self, department_key: str, order_nos: list[str]) -> list[str]:
        department_key = str(department_key or "").strip()
        normalized = []
        for order_no in order_nos:
            value = normalize_scanned_order_no(order_no)
            if value and value not in normalized:
                normalized.append(value)
        if not normalized:
            raise ValueError("请至少扫描一个订单")
        shipped: list[str] = []
        with self.connect(write=True) as conn:
            for order_no in normalized:
                row = conn.execute(
                    """SELECT id, order_no
                       FROM workshop_records
                       WHERE (order_no = ? OR REPLACE(order_no, ' ', '') = ?) AND department_key = ? AND shipped_status = 0
                       ORDER BY reported_at DESC, id DESC
                       LIMIT 1""",
                    (order_no, order_no, department_key),
                ).fetchone()
                if not row:
                    existing = conn.execute(
                        """SELECT id FROM workshop_records
                           WHERE (order_no = ? OR REPLACE(order_no, ' ', '') = ?) AND department_key = ?
                           ORDER BY reported_at DESC, id DESC LIMIT 1""",
                        (order_no, order_no, department_key),
                    ).fetchone()
                    if existing:
                        raise ValueError(f"订单 {order_no} 已出货")
                    raise ValueError(f"订单 {order_no} 尚未在当前车间报到")
                conn.execute("UPDATE workshop_records SET shipped_status = 1 WHERE id = ?", (int(row["id"]),))
                shipped.append(str(row["order_no"]))
        return shipped

    def latest_workshop_record_for_order(self, department_key: str, order_no: str) -> dict[str, Any] | None:
        department_key = str(department_key or "").strip()
        order_no = normalize_scanned_order_no(order_no)
        if not department_key or not order_no:
            return None
        with self.connect() as conn:
            order = self._find_order_by_scanned_no(conn, order_no)
            if not order:
                return None
            order_no = str(order["order_no"])
            order_quantity = float(order["quantity"] or 0) + float(order["spare_quantity"] or 0)
            if department_key == "press":
                latest = conn.execute(
                    """SELECT reported_at
                       FROM workshop_records
                       WHERE department_key = ? AND (order_no = ? OR REPLACE(order_no, ' ', '') = ?)
                       ORDER BY reported_at DESC, id DESC
                       LIMIT 1""",
                    (department_key, order_no, normalize_scanned_order_no(order_no)),
                ).fetchone()
                if latest:
                    row = conn.execute(
                        """SELECT MAX(id) AS id, MAX(order_id) AS order_id, order_no, department_key,
                                  MAX(department_name) AS department_name, SUM(COALESCE(quantity, 1)) AS quantity,
                                  MAX(unit_price) AS unit_price, SUM(COALESCE(mold_fee, 0)) AS mold_fee,
                                  GROUP_CONCAT(DISTINCT operator_name) AS operator_name,
                                  MAX(shipped_status) AS shipped_status, MAX(material) AS material, MAX(size_text) AS size_text, MAX(spec) AS spec,
                                  MAX(note_text) AS note_text,
                                  MAX(record_type) AS record_type, MAX(reported_at) AS reported_at
                           FROM workshop_records
                           WHERE department_key = ? AND (order_no = ? OR REPLACE(order_no, ' ', '') = ?) AND reported_at = ?
                           GROUP BY order_no, department_key""",
                        (department_key, order_no, normalize_scanned_order_no(order_no), str(latest["reported_at"])),
                    ).fetchone()
                else:
                    row = None
            else:
                row = conn.execute(
                    """SELECT id, order_id, order_no, department_key, department_name, quantity, unit_price, mold_fee,
                              operator_name, shipped_status, material, size_text, spec, note_text, record_type, reported_at
                       FROM workshop_records
                       WHERE department_key = ? AND (order_no = ? OR REPLACE(order_no, ' ', '') = ?)
                       ORDER BY reported_at DESC, id DESC
                       LIMIT 1""",
                    (department_key, order_no, normalize_scanned_order_no(order_no)),
                ).fetchone()
        result = dict(row) if row else {
            "id": None,
            "order_id": int(order["id"]),
            "order_no": str(order["order_no"]),
            "department_key": department_key,
            "department_name": "",
            "unit_price": 0,
            "mold_fee": 0,
            "operator_name": "",
            "shipped_status": 0,
            "reported_at": "",
        }
        size_parts: list[str] = []
        for label, key in (("\u9ad8", "height_mm"), ("\u5bbd", "width_mm"), ("\u539a", "thickness_mm"), ("\u76f4\u5f84", "diameter_mm")):
            value = str(order[key] or "").strip()
            if value:
                size_parts.append(f"{label}{value}")
        if size_parts:
            result["size_text"] = "".join(size_parts)
        if department_key in {"mold", "cutter"}:
            result["quantity"] = 1
        else:
            result["quantity"] = order_quantity
        if department_key == "mold" and not str(result.get("material") or "").strip():
            result["material"] = infer_mold_material_from_order(order)
        result["existing_workshop_record"] = bool(row)
        return result

    def plating_order_lookup(self, order_no: str) -> dict[str, Any] | None:
        order_no = normalize_scanned_order_no(order_no)
        if not order_no:
            return None
        with self.connect() as conn:
            order = self._find_order_by_scanned_no(conn, order_no)
        if not order:
            return None
        try:
            raw_processes = json.loads(str(order["plating_json"] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            raw_processes = []
        if not isinstance(raw_processes, list):
            raw_processes = [raw_processes] if raw_processes else []
        processes = [str(item or "").strip() for item in raw_processes if str(item or "").strip()]
        plating_note = str(order["plating_note"] or "").strip()

        def clean_dimension(value: Any) -> str:
            text = str(value or "").strip()
            if not text:
                return ""
            try:
                number = float(text)
                return f"{number:g}" if math.isfinite(number) else text
            except (TypeError, ValueError):
                return text

        diameter = clean_dimension(order["diameter_mm"])
        length = clean_dimension(order["height_mm"])
        width = clean_dimension(order["width_mm"])
        size_text = diameter or (f"{length}*{width}" if length and width else length or width)
        return {
            "order_no": str(order["order_no"]),
            "process_name": "、".join(processes) if processes else plating_note,
            "process_name_2": "",
            "size_text": size_text,
            "remark": "",
            "quantity": float(order["quantity"] or 0) + float(order["spare_quantity"] or 0),
        }

    def create_plating_records(self, rows: list[dict[str, Any]], user: dict[str, Any]) -> list[int]:
        clean_rows: list[dict[str, Any]] = []
        for row in rows:
            order_no = normalize_scanned_order_no(row.get("order_no"))
            if not order_no:
                continue
            process_name = str(row.get("process_name") or "").strip()
            process_name_2 = str(row.get("process_name_2") or "").strip()
            size_text = str(row.get("size_text") or "").strip()
            remark = str(row.get("remark") or "").strip()
            try:
                quantity = float(row.get("quantity") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"订单 {order_no} 的数量无效")
            try:
                unit_price = float(row.get("unit_price") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"订单 {order_no} 的加工单价无效")
            try:
                amount_value = row.get("amount")
                amount = quantity * unit_price if amount_value in (None, "") else float(amount_value)
            except (TypeError, ValueError):
                raise ValueError(f"订单 {order_no} 的金额无效")
            if not process_name:
                raise ValueError(f"订单 {order_no} 请填写电镀工艺")
            if len(process_name) > 200:
                raise ValueError(f"订单 {order_no} 的电镀工艺不能超过 200 个字")
            if process_name_2 and process_name_2 not in PLATING_SECONDARY_PROCESSES:
                raise ValueError(f"订单 {order_no} 的工艺二选项无效")
            if len(size_text) > 80:
                raise ValueError(f"订单 {order_no} 的规格不能超过 80 个字")
            if not math.isfinite(quantity) or quantity <= 0 or not quantity.is_integer():
                raise ValueError(f"订单 {order_no} 的数量必须是大于 0 的整数")
            quantity = int(quantity)
            if not math.isfinite(unit_price):
                raise ValueError(f"订单 {order_no} 的加工单价无效")
            if not math.isfinite(amount):
                raise ValueError(f"订单 {order_no} 的金额无效")
            if unit_price < 0:
                raise ValueError(f"订单 {order_no} 的加工单价不能小于 0")
            if amount < 0:
                raise ValueError(f"订单 {order_no} 的金额不能小于 0")
            if remark and remark not in PLATING_REMARKS:
                raise ValueError(f"订单 {order_no} 的备注选项无效")
            clean_rows.append({
                "order_no": order_no,
                "process_name": process_name,
                "process_name_2": process_name_2,
                "size_text": size_text,
                "quantity": quantity,
                "unit_price": unit_price,
                "amount": amount,
                "remark": remark,
            })
        if not clean_rows:
            raise ValueError("请至少扫描一个订单")

        created_ids: list[int] = []
        with self.connect(write=True) as conn:
            operator_id = int(user.get("id") or 0) or None
            operator_name = str(user.get("display_name") or user.get("username") or "")
            for row in clean_rows:
                order = self._find_order_by_scanned_no(conn, row["order_no"])
                if not order:
                    raise ValueError(f"订单 {row['order_no']} 不存在")
                cursor = conn.execute(
                    """INSERT INTO workshop_records
                       (order_id, order_no, department_key, department_name, material, size_text, spec, note_text,
                        quantity, unit_price, manual_amount, operator_id, operator_name)
                       VALUES (?, ?, 'plating', '电镀', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        int(order["id"]), str(order["order_no"]), row["process_name"], row["size_text"],
                        row["process_name_2"], row["remark"],
                        row["quantity"], row["unit_price"], row["amount"], operator_id, operator_name,
                    ),
                )
                created_ids.append(int(cursor.lastrowid))
        return created_ids

    def delete_workshop_record(self, record_id: int, department_key: str = "") -> str:
        department_key = str(department_key or "").strip()
        with self.connect(write=True) as conn:
            row = conn.execute(
                """SELECT order_no FROM workshop_records
                   WHERE id = ? AND (? = '' OR department_key = ?)""",
                (int(record_id), department_key, department_key),
            ).fetchone()
            if not row:
                raise ValueError("车间报到记录不存在")
            conn.execute("DELETE FROM workshop_records WHERE id = ?", (int(record_id),))
            return str(row["order_no"])

    def plating_record(self, record_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT w.*, o.product_name
                   FROM workshop_records w
                   LEFT JOIN orders o ON o.id = w.order_id
                   WHERE w.id = ? AND w.department_key = 'plating'""",
                (int(record_id),),
            ).fetchone()
        return dict(row) if row else None

    def _clean_plating_record_values(self, values: dict[str, Any]) -> dict[str, Any]:
        process_name = str(values.get("process_name") or "").strip()
        process_name_2 = str(values.get("process_name_2") or "").strip()
        size_text = str(values.get("size_text") or "").strip()
        remark = str(values.get("remark") or "").strip()
        if not process_name:
            raise ValueError("请填写工艺一")
        if len(process_name) > 200:
            raise ValueError("工艺一不能超过 200 个字")
        if process_name_2 and process_name_2 not in PLATING_SECONDARY_PROCESSES:
            raise ValueError("工艺二选项无效")
        if len(size_text) > 80:
            raise ValueError("规格不能超过 80 个字")
        if remark and remark not in PLATING_REMARKS:
            raise ValueError("备注选项无效")
        try:
            quantity = float(values.get("quantity") or 0)
            unit_price = float(values.get("unit_price") or 0)
            amount = float(values.get("amount") or 0)
        except (TypeError, ValueError):
            raise ValueError("数量、加工单价和金额必须是有效数字")
        if not math.isfinite(quantity) or quantity <= 0 or not quantity.is_integer():
            raise ValueError("数量必须是大于 0 的整数")
        if not math.isfinite(unit_price) or unit_price < 0:
            raise ValueError("加工单价必须是大于等于 0 的数字")
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("金额必须是大于等于 0 的数字")
        return {
            "process_name": process_name,
            "process_name_2": process_name_2,
            "size_text": size_text,
            "remark": remark,
            "quantity": int(quantity),
            "unit_price": unit_price,
            "amount": amount,
        }

    def update_plating_record(self, record_id: int, values: dict[str, Any]) -> str:
        clean = self._clean_plating_record_values(values)
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT order_no FROM workshop_records WHERE id = ? AND department_key = 'plating'",
                (int(record_id),),
            ).fetchone()
            if not row:
                raise ValueError("电镀记录不存在")
            conn.execute(
                """UPDATE workshop_records
                   SET material = ?, spec = ?, size_text = ?, note_text = ?,
                       quantity = ?, unit_price = ?, manual_amount = ?
                   WHERE id = ? AND department_key = 'plating'""",
                (
                    clean["process_name"], clean["process_name_2"], clean["size_text"], clean["remark"],
                    clean["quantity"], clean["unit_price"], clean["amount"], int(record_id),
                ),
            )
            return str(row["order_no"])

    def create_plating_record_request(
        self,
        record_id: int,
        user: dict[str, Any],
        action: str,
        reason: str,
        values: dict[str, Any] | None = None,
    ) -> int:
        action = str(action or "").strip()
        reason = str(reason or "").strip()
        if action not in {"update", "delete"}:
            raise ValueError("申请类型无效")
        if not reason:
            raise ValueError("请填写申请原因")
        if len(reason) > 1000:
            raise ValueError("申请原因不能超过 1000 个字")
        clean = self._clean_plating_record_values(values or {}) if action == "update" else {"action": "delete"}
        with self.connect(write=True) as conn:
            record = conn.execute(
                """SELECT id, order_id, order_no, material, spec, size_text, note_text,
                          quantity, unit_price, manual_amount
                   FROM workshop_records
                   WHERE id = ? AND department_key = 'plating'""",
                (int(record_id),),
            ).fetchone()
            if not record:
                raise ValueError("电镀记录不存在")
            existing = conn.execute(
                """SELECT id FROM order_edit_requests
                   WHERE workshop_record_id = ? AND requester_id = ? AND status = 'pending'
                     AND request_type IN ('plating_update', 'plating_delete')
                   LIMIT 1""",
                (int(record_id), int(user.get("id") or 0)),
            ).fetchone()
            if existing:
                raise ValueError("这条电镀记录已有待审批申请")
            if action == "delete":
                request_type = "plating_delete"
                summary = f"申请删除电镀记录；原因：{reason}"
            else:
                request_type = "plating_update"
                changes: list[str] = []
                comparisons = (
                    ("工艺一", str(record["material"] or ""), clean["process_name"]),
                    ("工艺二", str(record["spec"] or ""), clean["process_name_2"]),
                    ("规格", str(record["size_text"] or ""), clean["size_text"]),
                    ("数量", int(record["quantity"] or 0), clean["quantity"]),
                    ("加工单价", float(record["unit_price"] or 0), clean["unit_price"]),
                    ("金额", float(record["manual_amount"] or 0), clean["amount"]),
                    ("备注", str(record["note_text"] or ""), clean["remark"]),
                )
                for label, old_value, new_value in comparisons:
                    if old_value != new_value:
                        old_text = old_value if old_value != "" else "空"
                        new_text = new_value if new_value != "" else "空"
                        changes.append(f"{label}从{old_text}修改为{new_text}")
                if not changes:
                    raise ValueError("没有检测到修改内容")
                summary = "电镀记录修改：" + "；".join(changes) + f"；原因：{reason}"
            cursor = conn.execute(
                """INSERT INTO order_edit_requests
                   (order_id, order_no, requester_id, requester_name, reason, request_type,
                    workshop_record_id, proposed_payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    int(record["order_id"]),
                    str(record["order_no"]),
                    int(user.get("id") or 0),
                    str(user.get("display_name") or user.get("username") or ""),
                    summary[:1000],
                    request_type,
                    int(record_id),
                    json.dumps(clean, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return int(cursor.lastrowid)

    def _clean_workshop_record_request_values(self, values: dict[str, Any]) -> dict[str, Any]:
        try:
            quantity = float(values.get("quantity") or 0)
            unit_price = float(values.get("unit_price") or 0)
            mold_fee = float(values.get("mold_fee") or 0)
        except (TypeError, ValueError):
            raise ValueError("数量、单价和版费必须是有效数字") from None
        if not math.isfinite(quantity) or quantity <= 0 or not quantity.is_integer():
            raise ValueError("数量必须是大于 0 的整数")
        if not math.isfinite(unit_price) or unit_price < 0:
            raise ValueError("单价不能小于 0")
        if not math.isfinite(mold_fee) or mold_fee < 0:
            raise ValueError("版费不能小于 0")
        note_text = str(values.get("note_text") or "").strip()
        if len(note_text) > 80:
            raise ValueError("备注不能超过 80 个字")
        record_type = str(values.get("record_type") or "normal").strip()
        if record_type not in {"normal", "rework"}:
            raise ValueError("订单类型无效")
        return {
            "quantity": int(quantity),
            "unit_price": unit_price,
            "mold_fee": mold_fee,
            "note_text": note_text,
            "record_type": record_type,
        }

    def create_workshop_record_request(
        self,
        record_id: int,
        department_key: str,
        user: dict[str, Any],
        action: str,
        reason: str,
        values: dict[str, Any] | None = None,
    ) -> int:
        department_key = str(department_key or "").strip()
        action = str(action or "").strip()
        reason = str(reason or "").strip()
        if department_key != "uv" or action not in {"update", "delete"}:
            raise ValueError("申请类型无效")
        if not reason:
            raise ValueError("请填写申请原因")
        if len(reason) > 1000:
            raise ValueError("申请原因不能超过 1000 个字")
        clean = self._clean_workshop_record_request_values(values or {}) if action == "update" else {"action": "delete"}
        with self.connect(write=True) as conn:
            record = conn.execute(
                """SELECT id, order_id, order_no, department_name, quantity, unit_price,
                          mold_fee, note_text, record_type
                   FROM workshop_records WHERE id = ? AND department_key = ?""",
                (int(record_id), department_key),
            ).fetchone()
            if not record:
                raise ValueError("UV记录不存在")
            existing = conn.execute(
                """SELECT id FROM order_edit_requests
                   WHERE workshop_record_id = ? AND requester_id = ? AND status = 'pending'
                     AND request_type IN ('workshop_update', 'workshop_delete') LIMIT 1""",
                (int(record_id), int(user.get("id") or 0)),
            ).fetchone()
            if existing:
                raise ValueError("这条UV记录已有待审批申请")
            if action == "delete":
                request_type = "workshop_delete"
                summary = f"申请删除{record['department_name']}记录；原因：{reason}"
            else:
                request_type = "workshop_update"
                changes: list[str] = []
                comparisons = (
                    ("数量", int(record["quantity"] or 0), clean["quantity"]),
                    ("单价", float(record["unit_price"] or 0), clean["unit_price"]),
                    ("版费", float(record["mold_fee"] or 0), clean["mold_fee"]),
                    ("备注", str(record["note_text"] or ""), clean["note_text"]),
                    ("订单类型", str(record["record_type"] or "normal"), clean["record_type"]),
                )
                for label, old_value, new_value in comparisons:
                    if old_value != new_value:
                        old_text = old_value if old_value != "" else "空"
                        new_text = new_value if new_value != "" else "空"
                        changes.append(f"{label}从{old_text}修改为{new_text}")
                if not changes:
                    raise ValueError("没有检测到修改内容")
                summary = f"{record['department_name']}记录修改：" + "；".join(changes) + f"；原因：{reason}"
            cursor = conn.execute(
                """INSERT INTO order_edit_requests
                   (order_id, order_no, requester_id, requester_name, reason, request_type,
                    workshop_record_id, proposed_payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    int(record["order_id"]), str(record["order_no"]), int(user.get("id") or 0),
                    str(user.get("display_name") or user.get("username") or ""), summary[:1000],
                    request_type, int(record_id),
                    json.dumps(clean, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return int(cursor.lastrowid)

    def update_workshop_record_values(
        self,
        record_id: int,
        department_key: str,
        quantity: float,
        unit_price: float,
        mold_fee: float,
        mold_fields: dict[str, str] | None = None,
    ) -> str:
        department_key = str(department_key or "").strip()
        quantity = float(quantity or 0)
        unit_price = float(unit_price or 0)
        mold_fee = float(mold_fee or 0)
        if quantity <= 0:
            raise ValueError("\u6570\u91cf\u5fc5\u987b\u5927\u4e8e 0")
        if unit_price < 0:
            raise ValueError("\u5355\u4ef7\u4e0d\u80fd\u5c0f\u4e8e 0")
        if mold_fee < 0:
            raise ValueError("\u88c5\u6a21/\u6253\u6837\u8d39\u4e0d\u80fd\u5c0f\u4e8e 0")
        with self.connect(write=True) as conn:
            row = conn.execute(
                """SELECT order_no FROM workshop_records
                   WHERE id = ? AND (? = '' OR department_key = ?)""",
                (int(record_id), department_key, department_key),
            ).fetchone()
            if not row:
                raise ValueError("\u8f66\u95f4\u8bb0\u5f55\u4e0d\u5b58\u5728")
            conn.execute(
                """UPDATE workshop_records
                   SET quantity = ?, unit_price = ?, mold_fee = ?,
                       material = COALESCE(?, material), size_text = COALESCE(?, size_text), spec = COALESCE(?, spec)
                   WHERE id = ?""",
                (quantity, unit_price, mold_fee, (mold_fields or {}).get("material"),
                 (mold_fields or {}).get("size_text"), (mold_fields or {}).get("spec"), int(record_id)),
            )
            return str(row["order_no"])
    def create_workshop_records(
        self,
        department_key: str,
        department_name: str,
        rows: list[dict[str, Any]],
        user: dict[str, Any],
    ) -> list[int]:
        department_key = str(department_key or "").strip()
        department_name = str(department_name or "").strip()
        if not department_key or not department_name:
            raise ValueError("\u8f66\u95f4\u90e8\u95e8\u65e0\u6548")
        piecework_employees = {
            "press": {"\u5f90\u5c71\u7acb", "\u5218\u9053\u6797", "\u6881\u8d3b\u6821", "\u79e6\u5e94\u57ce", "\u66fe\u51e4\u5a25", "\u519c\u7231\u67f3"},
            "packaging": {"\u6d82\u5c0f\u82f1", "\u5f90\u5f69\u8fde", "\u5468\u7f8e\u8bc6", "\u9648\u5c0f\u971e", "\u738b\u5bb6\u4e3d", "\u6768\u660e\u4ed9", "\u5f20\u96ea\u6797", "\u738b\u6587\u5bb9", "\u66fe\u51e4\u5a25", "\u66fe\u8fde\u543e", "\u8d56\u706b\u80dc"},
            "polishing": {"\u725f\u6c5f"},
            "painting": {"\u5218\u8fdb", "\u9ec4\u4e09\u679a", "\u5468\u6625\u71d5", "\u519c\u91d1\u7ea2", "\u519c\u8273\u7ea2", "\u9648\u7eaf\u82f1", "\u6881\u5f66", "\u6768\u7ea2\u82f1", "\u5f90\u53cb\u4e3d"},
            "diecast": {"\u519c\u5982\u5e72", "\u674e\u56fd\u5bcc", "\u66fe\u660e", "\u519c\u5929\u4f69", "\u4e341", "\u4e342", "\u4e343", "\u4e344", "\u4e345"},
            "uv": {"UV", "\u5370\u5237", "\u6253\u5370"},
        }
        tooling_departments = {"mold", "cutter"}
        additive_fee_departments = {"press", "polishing", "diecast", "uv"}
        dropdown_fee_departments = {"press", "diecast"}
        multiplier_fee_departments = {"painting"}
        clean_rows: list[dict[str, Any]] = []
        for row in rows:
            order_no = normalize_scanned_order_no(row.get("order_no"))
            if not order_no:
                continue
            try:
                unit_price = float(row.get("unit_price") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u5355\u4ef7\u65e0\u6548")
            try:
                quantity = float(row.get("quantity") or 1)
            except (TypeError, ValueError):
                raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u6570\u91cf\u65e0\u6548")
            try:
                mold_fee = float(row.get("mold_fee") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u88c5\u6a21\u8d39\u65e0\u6548")
            if unit_price < 0:
                raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u5355\u4ef7\u4e0d\u80fd\u5c0f\u4e8e 0")
            if quantity <= 0:
                raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u6570\u91cf\u5fc5\u987b\u5927\u4e8e 0")
            raw_employee = str(row.get("employee_name") or "").strip()
            employee_names = [item.strip() for item in re.split(r"[,\s]+", raw_employee) if item.strip()]
            process_options = {"crystal": {"\u73bb\u7483", "\u78c1\u94c1", "\u914d\u4ef6"}}
            if department_key in process_options:
                employee_names = list(dict.fromkeys(employee_names))
                allowed_options = process_options[department_key]
                if len(employee_names) != 1 or employee_names[0] not in allowed_options:
                    raise ValueError(f"\u8ba2\u5355 {order_no} \u8bf7\u9009\u62e9{department_name}\u5de5\u827a")
            if department_key == "uv":
                if len(employee_names) != 1 or employee_names[0] not in {"\u5370\u5237", "\u6253\u5370"}:
                    raise ValueError("\u8bf7\u9009\u62e9\u4e00\u9879\u5de5\u827a\uff1a\u5370\u5237\u6216\u6253\u5370")
            if department_key in piecework_employees:
                employee_names = list(dict.fromkeys(employee_names))
                allowed_employees = piecework_employees[department_key]
                if not employee_names or any(item not in allowed_employees for item in employee_names):
                    raise ValueError(f"\u8ba2\u5355 {order_no} \u8bf7\u9009\u62e9{department_name}\u5458\u5de5")
                if department_key in dropdown_fee_departments:
                    if mold_fee < 0:
                        raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u88c5\u6a21\u8d39\u4e0d\u80fd\u5c0f\u4e8e 0")
                elif department_key in multiplier_fee_departments:
                    if mold_fee <= 0:
                        raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u989c\u8272\u6570\u91cf\u5fc5\u987b\u5927\u4e8e 0")
                elif department_key not in additive_fee_departments:
                    mold_fee = 0.0
            else:
                mold_fee = 0.0
            material = str(row.get("material") or "").strip()
            size_text = str(row.get("size_text") or "").strip()
            spec = str(row.get("spec") or "").strip()
            note_text = str(row.get("note_text") or "").strip()
            record_type = str(row.get("record_type") or "normal").strip()
            if department_key == "polishing":
                note_text = ""
            if department_key in tooling_departments:
                if len(size_text) > 50:
                    raise ValueError(f"订单 {order_no} 的尺寸不能超过 50 个字")
                if department_key == "mold":
                    if material not in {"\u950c", "\u94c1", "\u94dc"}:
                        raise ValueError(f"订单 {order_no} 请选择材质")
                    if spec not in {"2D", "3D", "2D+2D", "2D+3D", "3D+3D", "2D+\u80cc\u5b57", "3D+\u80cc\u5b57", "\u80cc\u5b57"}:
                        raise ValueError(f"订单 {order_no} 请选择规格")
                    note_text = ""
                elif department_key == "cutter":
                    material = ""
                    spec = ""
                    note_text = note_text or "\u65e0"
                    if len(note_text) > 50:
                        raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u5907\u6ce8\u4e0d\u80fd\u8d85\u8fc7 50 \u4e2a\u5b57")
                record_type = "rework" if record_type == "rework" else "normal"
            else:
                material = ""
                size_text = ""
                spec = ""
                if department_key not in {"polishing", "uv"}:
                    note_text = ""
                record_type = "rework" if department_key == "uv" and record_type == "rework" else "normal"
            clean_rows.append({
                "order_no": order_no,
                "unit_price": unit_price,
                "quantity": quantity,
                "mold_fee": mold_fee,
                "employee_names": employee_names,
                "material": material,
                "size_text": size_text,
                "spec": spec,
                "note_text": note_text,
                "record_type": record_type,
            })
        if not clean_rows:
            raise ValueError("\u8bf7\u81f3\u5c11\u626b\u63cf\u4e00\u4e2a\u8ba2\u5355")
        created_ids: list[int] = []
        with self.connect(write=True) as conn:
            operator_id = int(user.get("id") or 0) or None
            operator_name = str(user.get("display_name") or user.get("username") or "")
            for row in clean_rows:
                order = self._find_order_by_scanned_no(conn, row["order_no"])
                if not order:
                    raise ValueError(f"\u8ba2\u5355 {row['order_no']} \u4e0d\u5b58\u5728")
                if department_key in tooling_departments and row.get("record_type") != "rework":
                    existing = conn.execute(
                        """SELECT id FROM workshop_records
                           WHERE department_key = ? AND order_no = ?
                             AND COALESCE(record_type, 'normal') <> 'rework'
                           LIMIT 1""",
                        (department_key, str(order["order_no"]),),
                    ).fetchone()
                    if existing:
                        raise ValueError(f"订单 {row['order_no']} 已录入{department_name}，普通单不允许重复录入；请使用重做单")
                employee_names = row.get("employee_names") or [operator_name]
                split_count = max(1, len(employee_names))
                split_quantity = row["quantity"] / split_count
                split_mold_fee = row.get("mold_fee", 0.0)
                if department_key in additive_fee_departments:
                    split_mold_fee = split_mold_fee / split_count
                for employee_name in employee_names:
                    cursor = conn.execute(
                        """INSERT INTO workshop_records
                           (order_id, order_no, department_key, department_name, material, size_text, spec, note_text,
                            record_type, quantity, unit_price, mold_fee, operator_id, operator_name)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            int(order["id"]), str(order["order_no"]), department_key, department_name,
                            row.get("material") or "", row.get("size_text") or "", row.get("spec") or "", row.get("note_text") or "",
                            row.get("record_type") or "normal", split_quantity, row["unit_price"], split_mold_fee, operator_id,
                            employee_name or operator_name,
                        ),
                    )
                    created_ids.append(int(cursor.lastrowid))
        return created_ids

    def workshop_records(
        self,
        keyword: str = "",
        department_key: str = "",
        page: int = 1,
        page_size: int = 40,
        reported_from: str = "",
        reported_to: str = "",
        employee_name: str = "",
    ) -> dict[str, Any]:
        keyword = keyword.strip()
        department_key = department_key.strip()
        reported_from = str(reported_from or "").strip()
        reported_to = str(reported_to or "").strip()
        employee_name = str(employee_name or "").strip()
        page = max(page, 1)
        offset = (page - 1) * page_size
        where = (
            "WHERE (? = '' OR w.order_no LIKE ? OR o.product_name LIKE ? OR w.operator_name LIKE ?) "
            "AND (? = '' OR w.department_key = ?) "
            "AND (? = '' OR date(w.reported_at, '+8 hours') >= ?) "
            "AND (? = '' OR date(w.reported_at, '+8 hours') <= ?) "
            "AND (? = '' OR w.operator_name = ?)"
        )
        like = f"%{keyword}%"
        args = (
            keyword, like, like, like,
            department_key, department_key,
            reported_from, reported_from,
            reported_to, reported_to,
            employee_name, employee_name,
        )
        with self.connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM workshop_records w LEFT JOIN orders o ON o.id = w.order_id {where}", args).fetchone()[0])
            amount_total = float(conn.execute(f"SELECT COALESCE(SUM(CASE WHEN w.department_key IN ('mold', 'cutter') THEN COALESCE(w.unit_price, 0) WHEN w.department_key = 'painting' THEN COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) * COALESCE(NULLIF(w.mold_fee, 0), 1) WHEN w.department_key = 'plating' THEN COALESCE(w.manual_amount, COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0)) ELSE COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) + COALESCE(w.mold_fee, 0) END), 0) FROM workshop_records w LEFT JOIN orders o ON o.id = w.order_id {where}", args).fetchone()[0] or 0)
            rows = conn.execute(
                f"""SELECT w.*, o.product_name, o.customer_name, o.order_type, o.width_mm, o.height_mm, o.thickness_mm, o.diameter_mm,
                           CASE WHEN w.department_key IN ('mold', 'cutter') THEN COALESCE(w.unit_price, 0) WHEN w.department_key = 'painting' THEN COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) * COALESCE(NULLIF(w.mold_fee, 0), 1) WHEN w.department_key = 'plating' THEN COALESCE(w.manual_amount, COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0)) ELSE COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) + COALESCE(w.mold_fee, 0) END AS amount
                    FROM workshop_records w
                    LEFT JOIN orders o ON o.id = w.order_id
                    {where}
                    ORDER BY w.reported_at DESC, w.id DESC LIMIT ? OFFSET ?""",
                (*args, page_size, offset),
            ).fetchall()
        result_rows = self._mark_workshop_unit_price_anomalies([dict(row) for row in rows])
        return {"rows": result_rows, "total": total, "amount_total": amount_total, "page": page,
                "pages": max(1, (total + page_size - 1) // page_size)}

    def workshop_record_rows(self, record_ids: list[int], department_key: str = "") -> list[dict[str, Any]]:
        ids = self._normalized_ids(record_ids)
        department_key = str(department_key or "").strip()
        if not ids:
            return []
        rows: list[Any] = []
        with self.connect() as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(conn.execute(
                    f"""SELECT w.*, o.product_name, o.customer_name, o.image_paths_json, o.order_type,
                               o.width_mm, o.height_mm, o.thickness_mm, o.diameter_mm,
                               CASE WHEN w.department_key IN ('mold', 'cutter') THEN COALESCE(w.unit_price, 0) WHEN w.department_key = 'painting' THEN COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) * COALESCE(NULLIF(w.mold_fee, 0), 1) WHEN w.department_key = 'plating' THEN COALESCE(w.manual_amount, COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0)) ELSE COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) + COALESCE(w.mold_fee, 0) END AS amount
                        FROM workshop_records w
                        LEFT JOIN orders o ON o.id = w.order_id
                        WHERE w.id IN ({placeholders}) AND (? = '' OR w.department_key = ?)""",
                    (*chunk, department_key, department_key),
                ).fetchall())
        result_rows = self._mark_workshop_unit_price_anomalies([dict(row) for row in rows])
        reference_quantities: dict[str, float] = {}
        order_nos = sorted({str(row.get("order_no") or "").strip() for row in result_rows if str(row.get("order_no") or "").strip()})
        if order_nos:
            with self.connect() as conn:
                for start in range(0, len(order_nos), 500):
                    chunk = order_nos[start:start + 500]
                    placeholders = ", ".join("?" for _ in chunk)
                    reference_quantities.update({
                        str(row["order_no"]): float(row["reference_quantity"] or 0)
                        for row in conn.execute(
                            f"""SELECT order_no, COALESCE(SUM(COALESCE(quantity, 0) + COALESCE(spare_quantity, 0)), 0) AS reference_quantity
                                FROM orders
                                WHERE order_no IN ({placeholders}) AND date(order_date) >= date('now', 'localtime', '-2 months')
                                GROUP BY order_no""",
                            chunk,
                        ).fetchall()
                    })
        for row in result_rows:
            row["reference_quantity"] = reference_quantities.get(str(row.get("order_no") or "").strip(), 0)
        result_rows.sort(key=lambda item: (
            str(item.get("order_no") or ""),
            item.get("reported_at") or "",
            int(item.get("id") or 0),
        ))
        return result_rows

    def _mark_workshop_unit_price_anomalies(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        excluded_departments = {"mold", "cutter", "polishing"}
        sample_order_type = "样品单"
        names = sorted({
            str(row.get("operator_name") or "").strip()
            for row in rows
            if str(row.get("operator_name") or "").strip()
            and str(row.get("department_key") or "").strip() not in excluded_departments
            and str(row.get("order_type") or "").strip() != sample_order_type
        })
        for row in rows:
            row["unit_price_mode"] = None
            row["unit_price_anomaly"] = 0
        if not names:
            return rows
        modes: dict[str, float] = {}
        with self.connect() as conn:
            for start in range(0, len(names), 500):
                chunk = names[start:start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                mode_rows = conn.execute(
                    f"""SELECT w.operator_name AS operator_name, w.unit_price AS unit_price, COUNT(*) AS price_count
                        FROM workshop_records w
                        LEFT JOIN orders o ON o.id = w.order_id
                        WHERE w.operator_name IN ({placeholders})
                          AND w.operator_name <> ''
                          AND w.department_key NOT IN ('mold', 'cutter', 'polishing')
                          AND w.unit_price IS NOT NULL
                          AND COALESCE(o.order_type, '') <> ?
                        GROUP BY w.operator_name, w.unit_price
                        ORDER BY w.operator_name ASC, price_count DESC, w.unit_price ASC""",
                    (*chunk, sample_order_type),
                ).fetchall()
                for mode_row in mode_rows:
                    operator = str(mode_row["operator_name"])
                    if operator not in modes:
                        modes[operator] = float(mode_row["unit_price"] or 0)
        for row in rows:
            operator_name = str(row.get("operator_name") or "").strip()
            department_key = str(row.get("department_key") or "").strip()
            if department_key in excluded_departments or operator_name not in modes:
                continue
            if str(row.get("order_type") or "").strip() == sample_order_type:
                continue
            mode_price = modes[operator_name]
            unit_price = float(row.get("unit_price") or 0)
            row["unit_price_mode"] = mode_price
            row["unit_price_anomaly"] = 1 if unit_price > mode_price * 3 else 0
        return rows

    def order_workshop_records(self, order_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT w.*, CASE WHEN w.department_key IN ('mold', 'cutter') THEN COALESCE(w.unit_price, 0) WHEN w.department_key = 'painting' THEN COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) * COALESCE(NULLIF(w.mold_fee, 0), 1) WHEN w.department_key = 'plating' THEN COALESCE(w.manual_amount, COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0)) ELSE COALESCE(w.quantity, 1) * COALESCE(w.unit_price, 0) + COALESCE(w.mold_fee, 0) END AS amount
                   FROM workshop_records w
                   WHERE w.order_id = ?
                   ORDER BY w.reported_at ASC, w.id ASC""",
                (order_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def outsource_records(self, keyword: str = "", page: int = 1, page_size: int = 40) -> dict[str, Any]:
        keyword = keyword.strip()
        page = max(page, 1)
        offset = (page - 1) * page_size
        where = "WHERE (? = '' OR r.order_no LIKE ? OR r.factory_name LIKE ? OR r.process_name LIKE ?)"
        like = f"%{keyword}%"
        args = (keyword, like, like, like)
        with self.connect() as conn:
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM outsource_records r {where}", args
            ).fetchone()[0])
            rows = conn.execute(
                f"""SELECT r.*, o.product_name FROM outsource_records r
                    LEFT JOIN orders o ON o.id = r.order_id {where}
                    ORDER BY r.id DESC LIMIT ? OFFSET ?""",
                (*args, page_size, offset),
            ).fetchall()
        return {"rows": [dict(row) for row in rows], "total": total, "page": page,
                "pages": max(1, (total + page_size - 1) // page_size)}

    def order_outsource_records(self, order_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT r.*, o.product_name FROM outsource_records r
                   LEFT JOIN orders o ON o.id = r.order_id
                   WHERE r.order_id = ?
                   ORDER BY r.outsource_date DESC, r.id DESC""",
                (order_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def outsource_receipt(self, record_ids: list[int]) -> dict[str, Any] | None:
        ids = self._normalized_ids(record_ids)
        if not ids:
            return None
        rows: list[Any] = []
        with self.connect() as conn:
            for chunk in self._id_chunks(ids):
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(conn.execute(
                    f"""SELECT id, order_no, process_name, factory_name, quantity, unit_price, amount, outsource_date
                        FROM outsource_records
                        WHERE id IN ({placeholders})""",
                    chunk,
                ).fetchall())
            if not rows:
                return None
            result_rows = [dict(row) for row in rows]
            order_index = {record_id: index for index, record_id in enumerate(ids)}
            result_rows.sort(key=lambda row: order_index.get(int(row.get("id") or 0), len(order_index)))
            first = result_rows[0]
            process_name = str(first.get("process_name") or "")
            factory_name = str(first.get("factory_name") or "")
            outsource_date = str(first.get("outsource_date") or "")
            month_start = f"{outsource_date[:7]}-01" if len(outsource_date) >= 7 else ""
            if month_start:
                year = int(month_start[:4])
                month = int(month_start[5:7])
                if month == 12:
                    month_end = f"{year + 1:04d}-01-01"
                else:
                    month_end = f"{year:04d}-{month + 1:02d}-01"
                month_total = float(conn.execute(
                    """SELECT COALESCE(SUM(COALESCE(amount, 0)), 0)
                       FROM outsource_records
                       WHERE process_name = ? AND factory_name = ?
                         AND outsource_date >= ? AND outsource_date < ?""",
                    (process_name, factory_name, month_start, month_end),
                ).fetchone()[0] or 0)
            else:
                month_total = float(conn.execute(
                    """SELECT COALESCE(SUM(COALESCE(amount, 0)), 0)
                       FROM outsource_records
                       WHERE process_name = ? AND factory_name = ?""",
                    (process_name, factory_name),
                ).fetchone()[0] or 0)
        current_total = sum(float(row.get("amount") or 0) for row in result_rows)
        return {
            "rows": result_rows,
            "process_name": process_name,
            "factory_name": factory_name,
            "outsource_date": outsource_date,
            "current_total": current_total,
            "month_total": month_total,
        }

    def get_outsource_record(self, record_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT r.*, o.product_name FROM outsource_records r
                   LEFT JOIN orders o ON o.id = r.order_id WHERE r.id = ?""",
                (record_id,),
            ).fetchone()
        return dict(row) if row else None

    def latest_outsource_for_order_process(self, order_no: str, process_name: str) -> dict[str, Any] | None:
        order_no = normalize_scanned_order_no(order_no)
        process_name = process_name.strip()
        if not order_no or not process_name:
            return None
        with self.connect() as conn:
            row = conn.execute(
                """SELECT id, order_no, process_name, factory_name, quantity, outsource_date, created_at
                   FROM outsource_records
                   WHERE (order_no = ? OR REPLACE(order_no, ' ', '') = ?) AND process_name = ?
                     AND COALESCE(remake_flag, 0) = 0
                     AND COALESCE(replenishment_flag, 0) = 0
                   ORDER BY outsource_date DESC, created_at DESC, id DESC
                   LIMIT 1""",
                (order_no, order_no, process_name),
            ).fetchone()
        return dict(row) if row else None

    def unreceived_outsource_factories(self, order_no: str) -> list[dict[str, Any]]:
        order_no = normalize_scanned_order_no(order_no)
        if not order_no:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT factory_name, COUNT(*) AS record_count
                   FROM outsource_records
                   WHERE (order_no = ? OR REPLACE(order_no, ' ', '') = ?)
                     AND COALESCE(received_status, 0) = 0
                     AND TRIM(COALESCE(factory_name, '')) <> ''
                   GROUP BY factory_name
                   ORDER BY MAX(outsource_date) DESC, MAX(created_at) DESC, MAX(id) DESC""",
                (order_no, order_no),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_outsource_record(self, record_id: int, payload: dict[str, Any]) -> bool:
        columns = [
            "process_name", "factory_name", "quantity", "product_quantity",
            "spare_quantity", "unit_price", "processing_fee", "length_mm",
            "width_mm", "thickness_mm", "density", "weight",
            "material_unit_price", "color_count", "plate_fee", "mold_fee", "outsource_date",
            "remark", "amount", "remake_flag", "replenishment_flag", "paid_status",
        ]
        assignments = ", ".join(f"{column} = ?" for column in columns)
        with self.connect(write=True) as conn:
            cursor = conn.execute(
                f"UPDATE outsource_records SET {assignments} WHERE id = ?",
                (*[payload.get(column) for column in columns], record_id),
            )
            return cursor.rowcount == 1

    def delete_outsource_record(self, record_id: int) -> str:
        with self.connect(write=True) as conn:
            row = conn.execute(
                "SELECT order_no FROM outsource_records WHERE id = ?", (record_id,)
            ).fetchone()
            if not row:
                raise ValueError("外发记录不存在")
            conn.execute("DELETE FROM outsource_records WHERE id = ?", (record_id,))
            return str(row["order_no"])

    def finance_outsource_records(
        self,
        keyword: str = "",
        factory_name: str = "",
        date_from: str = "",
        date_to: str = "",
        page: int = 1,
        page_size: int = 40,
    ) -> dict[str, Any]:
        keyword = keyword.strip()
        factory_name = factory_name.strip()
        date_from = date_from.strip()
        date_to = date_to.strip()
        page = max(page, 1)
        offset = (page - 1) * page_size
        where = """WHERE (? = '' OR p.order_no LIKE ? OR p.process_name LIKE ? OR p.factory_name LIKE ?)
                   AND (? = '' OR p.factory_name = ?)
                   AND (? = '' OR p.outsource_date >= ?)
                   AND (? = '' OR p.outsource_date <= ?)"""
        like = f"%{keyword}%"
        args = (
            keyword, like, like, like, factory_name, factory_name,
            date_from, date_from, date_to, date_to,
        )
        with self.connect() as conn:
            total = int(conn.execute(
                f"{FINANCE_PAYABLES_CTE} SELECT COUNT(*) FROM finance_payables p {where}", args
            ).fetchone()[0])
            rows = conn.execute(
                f"""{FINANCE_PAYABLES_CTE}
                    SELECT p.* FROM finance_payables p {where}
                    ORDER BY p.outsource_date DESC, p.payment_source ASC, p.source_id DESC LIMIT ? OFFSET ?""",
                (*args, page_size, offset),
            ).fetchall()
        return {"rows": [dict(row) for row in rows], "total": total, "page": page,
                "pages": max(1, (total + page_size - 1) // page_size)}

    def _finance_payable_ids(self, record_ids: list[Any]) -> tuple[list[int], list[int]]:
        outsource_ids: list[int] = []
        plating_ids: list[int] = []
        for raw in record_ids:
            value = str(raw or "").strip()
            source, separator, raw_id = value.partition(":")
            if not separator:
                source, raw_id = "outsource", value
            try:
                record_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            target = plating_ids if source == "plating" else outsource_ids if source == "outsource" else None
            if target is not None and record_id > 0 and record_id not in target:
                target.append(record_id)
        return outsource_ids, plating_ids

    def finance_outsource_rows(self, record_ids: list[Any]) -> list[dict[str, Any]]:
        outsource_ids, plating_ids = self._finance_payable_ids(record_ids)
        if not outsource_ids and not plating_ids:
            return []
        conditions: list[str] = []
        args: list[Any] = []
        if outsource_ids:
            conditions.append(f"(payment_source = 'outsource' AND source_id IN ({', '.join('?' for _ in outsource_ids)}))")
            args.extend(outsource_ids)
        if plating_ids:
            conditions.append(f"(payment_source = 'plating' AND source_id IN ({', '.join('?' for _ in plating_ids)}))")
            args.extend(plating_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"{FINANCE_PAYABLES_CTE} SELECT * FROM finance_payables WHERE {' OR '.join(conditions)}",
                args,
            ).fetchall()
        result_rows = [dict(row) for row in rows]
        result_rows.sort(
            key=lambda item: (item.get("outsource_date") or "", int(item.get("source_id") or 0)),
            reverse=True,
        )
        return result_rows

    def set_outsource_paid_many(self, record_ids: list[Any], paid: bool) -> int:
        outsource_ids, plating_ids = self._finance_payable_ids(record_ids)
        if not outsource_ids and not plating_ids:
            return 0
        changed = 0
        with self.connect(write=True) as conn:
            for chunk in self._id_chunks(outsource_ids):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"UPDATE outsource_records SET paid_status = ? WHERE id IN ({placeholders})",
                    (int(paid), *chunk),
                )
                changed += int(cursor.rowcount)
            for chunk in self._id_chunks(plating_ids):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"UPDATE workshop_records SET paid_status = ? WHERE department_key = 'plating' AND id IN ({placeholders})",
                    (int(paid), *chunk),
                )
                changed += int(cursor.rowcount)
        return changed

    def receive_outsource_orders(self, rows: list[dict[str, Any]], received_date: str) -> list[str]:
        normalized: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            order_no = normalize_scanned_order_no(row.get("order_no"))
            factory_name = str(row.get("factory_name") or "").strip()
            if not order_no and not factory_name:
                continue
            if not order_no:
                raise ValueError("请填写收货订单号")
            if not factory_name:
                raise ValueError(f"订单 {order_no} 请选择加工厂")
            key = (order_no, factory_name)
            if key not in seen:
                seen.add(key)
                normalized.append({"order_no": order_no, "factory_name": factory_name})
        if not normalized:
            raise ValueError("请至少扫描一个订单")
        received_date = str(received_date or "").strip()
        received: list[str] = []
        with self.connect(write=True) as conn:
            for item in normalized:
                order_no = item["order_no"]
                factory_name = item["factory_name"]
                row = conn.execute(
                    """SELECT id, order_no, factory_name FROM outsource_records
                       WHERE (order_no = ? OR REPLACE(order_no, ' ', '') = ?) AND factory_name = ? AND COALESCE(received_status, 0) = 0
                       ORDER BY outsource_date DESC, created_at DESC, id DESC
                       LIMIT 1""",
                    (order_no, order_no, factory_name),
                ).fetchone()
                if not row:
                    existing_factory = conn.execute(
                        """SELECT id FROM outsource_records
                           WHERE (order_no = ? OR REPLACE(order_no, ' ', '') = ?) AND factory_name = ?
                           ORDER BY outsource_date DESC, created_at DESC, id DESC LIMIT 1""",
                        (order_no, order_no, factory_name),
                    ).fetchone()
                    if existing_factory:
                        raise ValueError(f"订单 {order_no} 在 {factory_name} 已收货")
                    existing_order = conn.execute(
                        """SELECT id FROM outsource_records
                           WHERE order_no = ? OR REPLACE(order_no, ' ', '') = ?
                           ORDER BY outsource_date DESC, created_at DESC, id DESC LIMIT 1""",
                        (order_no, order_no),
                    ).fetchone()
                    if existing_order:
                        raise ValueError(f"订单 {order_no} 在 {factory_name} 没有未收货外发记录")
                    raise ValueError(f"订单 {order_no} 尚无外发记录")
                conn.execute(
                    """UPDATE outsource_records
                       SET received_status = 1, received_at = ?
                       WHERE id = ?""",
                    (received_date, int(row["id"])),
                )
                received.append(f"{row['order_no']}:{row['factory_name']}")
        return received

    def finance_factory_names(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT factory_name FROM (
                       SELECT DISTINCT factory_name FROM outsource_records
                       WHERE TRIM(COALESCE(factory_name, '')) <> ''
                       UNION
                       SELECT DISTINCT COALESCE(NULLIF(operator_name, ''), '电镀') AS factory_name
                       FROM workshop_records WHERE department_key = 'plating'
                   ) ORDER BY factory_name"""
            ).fetchall()
        return [str(row[0]) for row in rows]
    def create_outsource(self, payload: dict[str, Any]) -> int:
        columns = [
            "order_id", "order_no", "process_name", "factory_name", "quantity",
            "product_quantity", "spare_quantity", "unit_price", "processing_fee",
            "length_mm", "width_mm", "thickness_mm", "density", "weight",
            "material_unit_price", "color_count", "plate_fee", "mold_fee", "outsource_date",
            "remark", "amount", "remake_flag", "replenishment_flag", "paid_status",
            "received_status", "received_at",
        ]
        with self.connect(write=True) as conn:
            cursor = conn.execute(
                f"INSERT INTO outsource_records ({', '.join(columns)}) VALUES "
                f"({', '.join('?' for _ in columns)})",
                [None if col == "received_at" else payload.get(col, 0) for col in columns],
            )
            return int(cursor.lastrowid)

    def create_outsource_batch(
        self,
        shared: dict[str, Any],
        rows: list[dict[str, Any]],
    ) -> list[int]:
        if not rows:
            raise ValueError("请至少录入一个订单号")
        normalized = [normalize_scanned_order_no(row.get("order_no")) for row in rows]
        if any(not order_no for order_no in normalized):
            raise ValueError("订单号不能为空")
        if len(normalized) != len(set(normalized)):
            raise ValueError("同一批次中存在重复订单号，请检查扫码结果")

        process_name = str(shared.get("process_name") or "").strip()
        columns = [
            "order_id", "order_no", "process_name", "factory_name", "quantity",
            "product_quantity", "spare_quantity", "unit_price", "processing_fee",
            "length_mm", "width_mm", "thickness_mm", "density", "weight",
            "material_unit_price", "color_count", "plate_fee", "mold_fee", "outsource_date",
            "remark", "amount", "remake_flag", "replenishment_flag", "paid_status",
            "received_status", "received_at",
        ]
        placeholders = ", ".join("?" for _ in columns)
        inserted: list[int] = []
        with self.connect(write=True) as conn:
            for row, order_no in zip(rows, normalized):
                order = self._find_order_by_scanned_no(conn, order_no)
                if not order:
                    raise ValueError(f"订单号不存在：{order_no}")

                product_quantity = float(row.get("product_quantity") or 0)
                spare_quantity = float(row.get("spare_quantity") or 0)
                if process_name == "开水口":
                    spare_quantity = 0.0
                unit_price = float(row.get("unit_price") or 0)
                if min(product_quantity, spare_quantity, unit_price) < 0:
                    raise ValueError(f"订单 {order_no} 的数量和加工单价必须为非负数，合计数量须大于 0")
                quantity = product_quantity + spare_quantity
                if quantity <= 0 and process_name != "开水口":
                    product_quantity = float(order["quantity"] or 0) + float(order["spare_quantity"] or 0)
                    spare_quantity = 0.0
                    quantity = product_quantity
                if quantity <= 0:
                    raise ValueError(f"订单 {order_no} 的数量和加工单价必须为非负数，合计数量须大于 0")

                processing_fee = 0.0
                length_mm = width_mm = thickness_mm = 0.0
                density = 0.00785
                weight = 0.0055
                material_unit_price = 0.0
                color_count = None
                plate_fee = 0.0
                mold_fee = 0.0
                amount: float | None

                if process_name == "冲压":
                    processing_fee = float(row.get("processing_fee") or 0)
                    length_mm = float(row.get("length_mm") or 0)
                    width_mm = float(row.get("width_mm") or 0)
                    thickness_mm = float(row.get("thickness_mm") or 0)
                    density = float(row.get("density") or 0.00785)
                    weight = float(row.get("weight") or 0.0055)
                    if min(processing_fee, length_mm, width_mm, thickness_mm, density, weight) < 0:
                        raise ValueError(f"订单 {order_no} 的冲压参数不能为负数")
                    if min(length_mm, width_mm, thickness_mm, density, weight) <= 0:
                        raise ValueError(f"订单 {order_no} 的长、宽、厚、密度和重量必须大于 0")
                    material_unit_price = (
                        (length_mm + 3) * (width_mm + 3) * thickness_mm * density * weight
                    )
                    amount = quantity * (unit_price + material_unit_price) + processing_fee
                elif process_name == "上色":
                    try:
                        color_count = int(row.get("color_count"))
                    except (TypeError, ValueError):
                        raise ValueError(f"订单 {order_no} 必须填写颜色数量") from None
                    if color_count <= 0:
                        raise ValueError(f"订单 {order_no} 的颜色数量必须大于 0")
                    amount = quantity * unit_price * color_count
                elif process_name == "印刷/UV":
                    plate_fee = float(row.get("plate_fee") or 0)
                    if plate_fee < 0:
                        raise ValueError(f"订单 {order_no} 的版费不能为负数")
                    amount = quantity * unit_price + plate_fee
                elif process_name == "\u4f4e\u6e29\u950c\u5408\u91d1":
                    mold_fee = float(row.get("mold_fee") or 0)
                    if mold_fee < 0:
                        raise ValueError(f"\u8ba2\u5355 {order_no} \u7684\u6a21\u5177\u8d39\u4e0d\u80fd\u4e3a\u8d1f\u6570")
                    amount = quantity * unit_price + mold_fee
                elif process_name == "压铸":
                    mold_fee = float(row.get("mold_fee") or 0)
                    if mold_fee < 0:
                        raise ValueError(f"订单 {order_no} 的开水口不能为负数")
                    amount = quantity * unit_price + mold_fee
                else:
                    amount = quantity * unit_price

                manual_amount = row.get("manual_amount")
                if manual_amount is not None:
                    manual_amount = float(manual_amount)
                    if manual_amount < 0:
                        raise ValueError(f"Order {order_no} amount cannot be negative")
                    amount = manual_amount

                payload = {
                    **shared,
                    **row,
                    "order_id": int(order["id"]),
                    "order_no": str(order["order_no"]),
                    "quantity": quantity,
                    "product_quantity": product_quantity,
                    "spare_quantity": spare_quantity,
                    "unit_price": unit_price,
                    "processing_fee": processing_fee,
                    "length_mm": length_mm,
                    "width_mm": width_mm,
                    "thickness_mm": thickness_mm,
                    "density": density,
                    "weight": weight,
                    "material_unit_price": material_unit_price,
                    "color_count": color_count,
                    "plate_fee": plate_fee,
                    "mold_fee": mold_fee,
                    "amount": amount,
                    "received_status": int(shared.get("received_status") or 0),
                    "received_at": shared.get("received_at"),
                }
                cursor = conn.execute(
                    f"INSERT INTO outsource_records ({', '.join(columns)}) VALUES ({placeholders})",
                    [payload.get(col, 0) for col in columns],
                )
                inserted.append(int(cursor.lastrowid))
        return inserted

    def set_outsource_paid(self, record_id: int, paid: bool) -> None:
        with self.connect(write=True) as conn:
            conn.execute(
                "UPDATE outsource_records SET paid_status = ? WHERE id = ?",
                (int(paid), record_id),
            )

    def lookup_orders(self, keyword: str = "") -> list[dict[str, Any]]:
        keyword = keyword.strip()
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id, order_no, product_name, quantity, spare_quantity, quantity_unit,
                          width_mm, diameter_mm, height_mm, thickness_mm
                   FROM orders WHERE (? = '' OR order_no LIKE ?)
                   ORDER BY id DESC LIMIT 50""",
                (keyword, f"%{keyword}%"),
            ).fetchall()
        return [dict(row) for row in rows]

    def lookup_order(self, order_no: str) -> dict[str, Any] | None:
        order_no = normalize_scanned_order_no(order_no)
        if not order_no:
            return None
        with self.connect() as conn:
            row = self._find_order_by_scanned_no(conn, order_no)
        if not row:
            return None
        return {
            "id": row["id"],
            "order_no": row["order_no"],
            "product_name": row["product_name"],
            "quantity": row["quantity"],
            "spare_quantity": row["spare_quantity"],
            "quantity_unit": row["quantity_unit"],
            "width_mm": row["width_mm"],
            "diameter_mm": row["diameter_mm"],
            "height_mm": row["height_mm"],
            "thickness_mm": row["thickness_mm"],
        }

    def processes(self) -> list[dict[str, Any]]:
        return self.legacy.list_outsource_processes()

    def factories(self, process_name: str = "") -> list[dict[str, Any]]:
        return self.legacy.list_outsource_factories(process_name)
