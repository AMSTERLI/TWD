from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
import os
import re
import shutil
import warnings
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any
from uuid import uuid4
from urllib.parse import quote, urlencode
from zipfile import BadZipFile, ZipFile
import zlib

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.datastructures import UploadFile
from PIL import Image, UnidentifiedImageError

from order_system.database import dumps_json, loads_json
from order_system.excel_export import export_rows_to_excel
from order_system.order_import import OrderImportError, analyze_order_document

from .catalogs import import_catalogs
from .image_thumbnails import cached_thumbnail_path, create_image_thumbnail, remove_image_thumbnail
from .pdf import merge_order_pdfs, render_order_pdf
from .repository import ORDER_COLUMNS, Repository, normalize_scanned_order_no, price_tier_label, price_tiers_from_json
from .security import csrf_token, valid_csrf
from .settings import (
    CUSTOMER_ORDER_PENDING_DIR, CUSTOMER_ORDERS_DIR, DB_PATH, IMAGES_DIR, MAX_IMAGE_BYTES, MAX_IMAGE_MB, MAX_IMAGE_PIXELS,
    MAX_UPLOAD_BYTES, SESSION_HTTPS_ONLY,
    STATIC_DIR, TEMPLATES_DIR, TMP_DIR, ensure_directories, session_secret,
    THUMBNAILS_DIR,
)


repo = Repository(DB_PATH)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
BEIJING_TZ = ZoneInfo("Asia/Shanghai")
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def beijing_time(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["beijing_time"] = beijing_time
ai_slots = asyncio.Semaphore(max(1, int(os.environ.get("TWD_AI_CONCURRENCY", "2"))))
WORKSHOP_DEPARTMENTS = {
    "mold": {
        "name": "\u523b\u6a21",
        "password_env": "TWD_WORKSHOP_MOLD_PASSWORD",
        "default_password": "kemu888",
        "tooling": True,
        "mold": True,
        "materials": ["\u950c", "\u94c1", "\u94dc"],
        "specs": ["2D", "3D", "2D+2D", "2D+3D", "3D+3D", "2D+\u80cc\u5b57", "3D+\u80cc\u5b57", "\u80cc\u5b57"],
    },
    "cutter": {
        "name": "\u5207\u5200",
        "password_env": "TWD_WORKSHOP_CUTTER_PASSWORD",
        "default_password": "888888",
        "tooling": True,
        "cutter": True,
        "notes": ["\u65e0", "\u7279\u6b8a", "\u4e0d\u6253\u6298"],
    },
    "press": {
        "name": "\u51b2\u538b",
        "password_env": "TWD_WORKSHOP_PRESS_PASSWORD",
        "default_password": "chongya888",
        "employees": ["\u5f90\u5c71\u7acb", "\u5218\u9053\u6797", "\u6881\u8d3b\u6821", "\u79e6\u5e94\u57ce", "\u66fe\u51e4\u5a25", "\u519c\u7231\u67f3"],
        "piecework": True,
        "mold_fee": True,
        "mold_fee_label": "\u88c5\u6a21\u8d39",
        "mold_fee_options": ["0", "4", "5", "6", "7", "8"],
    },
    "crystal": {
        "name": "\u6676\u9762",
        "password_env": "TWD_WORKSHOP_CRYSTAL_PASSWORD",
        "default_password": "jingmian888",
        "quantity_only": True,
        "process_options": ["\u73bb\u7483", "\u78c1\u94c1", "\u914d\u4ef6"],
    },
    "packaging": {
        "name": "\u5305\u88c5",
        "password_env": "TWD_WORKSHOP_PACKAGING_PASSWORD",
        "default_password": "baozhuang888",
        "employees": ["\u6d82\u5c0f\u82f1", "\u5f90\u5f69\u8fde", "\u5468\u7f8e\u8bc6", "\u9648\u5c0f\u971e", "\u738b\u5bb6\u4e3d", "\u6768\u660e\u4ed9", "\u5f20\u96ea\u6797", "\u738b\u6587\u5bb9", "\u66fe\u51e4\u5a25", "\u66fe\u8fde\u543e", "\u8d56\u706b\u80dc"],
        "piecework": True,
    },
    "polishing": {
        "name": "\u629b\u5149",
        "password_env": "TWD_WORKSHOP_POLISHING_PASSWORD",
        "default_password": "paoguang888",
        "employees": ["\u725f\u6c5f"],
        "piecework": True,
        "mold_fee": True,
        "mold_fee_label": "\u6253\u6837\u8d39",
        "mold_fee_input": True,
        "notes": ["\u65e0", "\u53cc\u9762", "\u5f27\u5ea6", "\u53cc\u9762\u5f27\u5ea6"],
    },
    "painting": {
        "name": "\u4e0a\u8272",
        "password_env": "TWD_WORKSHOP_PAINTING_PASSWORD",
        "default_password": "kaoqi888",
        "employees": ["\u5218\u8fdb", "\u9ec4\u4e09\u679a", "\u5468\u6625\u71d5", "\u519c\u91d1\u7ea2", "\u519c\u8273\u7ea2", "\u9648\u7eaf\u82f1", "\u6881\u5f66", "\u6768\u7ea2\u82f1", "\u5f90\u53cb\u4e3d"],
        "piecework": True,
        "mold_fee": True,
        "unit_price_label": "\u989c\u8272\u5355\u4ef7",
        "mold_fee_label": "\u989c\u8272\u6570\u91cf",
        "mold_fee_input": True,
        "mold_fee_default": "1",
        "mold_fee_mode": "multiplier",
    },
    "diecast": {
        "name": "\u538b\u94f8",
        "password_env": "TWD_WORKSHOP_DIECAST_PASSWORD",
        "default_password": "yazhu888",
        "employees": ["\u519c\u5982\u5e72", "\u674e\u56fd\u5bcc", "\u66fe\u660e", "\u519c\u5929\u4f69", "\u4e341", "\u4e342", "\u4e343", "\u4e344", "\u4e345"],
        "piecework": True,
        "mold_fee": True,
        "mold_fee_label": "\u88c5\u6a21\u8d39",
        "mold_fee_options": ["0", "4", "5", "6", "7", "8"],
    },
    "uv": {
        "name": "UV\uff08\u5434\u53cc\u5a25\uff09",
        "piecework": True,
        "touch_keypad": False,
        "approval_requests": True,
        "employees": ["\u5370\u5237", "\u6253\u5370"],
        "process_options": ["\u5370\u5237", "\u6253\u5370"],
        "mold_fee": True,
        "mold_fee_label": "\u7248\u8d39",
        "mold_fee_input": True,
        "note_text": True,
        "record_type": True,
        "record_type_rework_label": "\u8fd4\u5de5",
    },
}
WORKSHOP_PASSWORD_DEPARTMENTS = {"mold", "cutter"}


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_directories()
    repo.initialize()
    yield


app = FastAPI(title="TWD 订单管理系统", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1200)
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret(),
    session_cookie="twd_session",
    max_age=8 * 60 * 60,
    same_site="lax",
    https_only=SESSION_HTTPS_ONLY,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def current_user(request: Request) -> dict[str, Any] | None:
    user_id = request.session.get("user_id")
    return repo.get_user(int(user_id)) if user_id else None


def page_context(request: Request, **values: Any) -> dict[str, Any]:
    user = current_user(request)
    values.update({
        "request": request,
        "user": user,
        "csrf": csrf_token(request.session),
    })
    if user and user.get("role") == "admin" and "pending_message_count" not in values:
        values["pending_message_count"] = repo.pending_message_count()
    return values


def require_page(request: Request, roles: set[str] | None = None):
    user = current_user(request)
    if not user:
        return None, RedirectResponse("/login", status_code=303)
    if roles and user["role"] not in roles and user["role"] != "admin":
        return user, templates.TemplateResponse(
            request, "error.html", page_context(request, status=403, message="没有此功能的访问权限"),
            status_code=403,
        )
    return user, None




def user_display_name(user: dict[str, Any]) -> str:
    return str(user.get("display_name") or user.get("username") or "")


def sales_order_forbidden(user: dict[str, Any], record: dict[str, Any] | None) -> bool:
    return bool(user and user.get("role") == "sales" and record and str(record.get("salesman") or "") != user_display_name(user))


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",", 1)[0].strip() or (request.client.host if request.client else "")


def valid_form_csrf(request: Request, value: str) -> bool:
    return valid_csrf(request.session, value)


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value or "").replace(",", ""))
    except ValueError:
        return default


def note_font_size(value: Any, default: float = 11.5) -> float:
    try:
        size = float(str(value or default).replace(",", ""))
    except ValueError:
        size = default
    return min(20.0, max(8.0, size))


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value or "").replace(",", "")))
    except ValueError:
        return default



def parse_price_tiers(form: Any) -> list[dict[str, float]]:
    quantities = form.getlist("split_quantity")
    unit_prices = form.getlist("split_unit_price")
    tiers: list[dict[str, float]] = []
    for index, raw_quantity in enumerate(quantities):
        raw_price = unit_prices[index] if index < len(unit_prices) else ""
        if not str(raw_quantity or "").strip() and not str(raw_price or "").strip():
            continue
        quantity = as_float(raw_quantity)
        unit_price = as_float(raw_price)
        if quantity <= 0 or unit_price < 0:
            raise ValueError("拆分数量必须大于 0，单价不能为负数")
        tiers.append({"quantity": quantity, "unit_price": unit_price})
    return tiers[:50]


def format_price_tiers(tiers: list[dict[str, float]]) -> str:
    return "、".join(f"{item['quantity']:g}×{item['unit_price']:g}" for item in tiers) if tiers else "空"


def format_receivable_export_quantity(row: dict[str, Any]) -> str | int | float:
    tiers = price_tiers_from_json(row.get("price_tiers_json"))
    if tiers:
        return "+".join(f"{item['quantity']:g}" for item in tiers)
    return row.get("quantity") or 0


def format_receivable_export_unit_price(row: dict[str, Any]) -> str | int | float:
    tiers = price_tiers_from_json(row.get("price_tiers_json"))
    if tiers:
        return "/".join(f"{item['unit_price']:g}" for item in tiers)
    return row.get("unit_price") or 0

OPTION_ALIASES = {
    "UV\u5370\u5237": "UV",
    "\u5e73\u9762\u5370\u5237": "\u5e73\u5370",
    "\u80f6\u5e3d": "\u9ed1\u80f6\u5e3d",
}


def normalize_option(value: Any) -> str:
    item = str(value or "").strip()
    return OPTION_ALIASES.get(item, item)


def normalized_form_list(form: Any, field: str) -> list[str]:
    values: list[str] = []
    for raw in form.getlist(field):
        item = normalize_option(raw)
        if item and item not in values:
            values.append(item)
    return values


def selected_ids(form: Any, field: str) -> list[int]:
    values: list[int] = []
    for raw in form.getlist(field):
        value = as_int(raw)
        if value > 0:
            values.append(value)
    return values



BULK_MATCHING_LIMIT = 100000
RECEIVABLE_IMPORT_LIMIT = 500
RECEIVABLE_IMPORT_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


def receivable_order_numbers(value: Any) -> list[str]:
    raw_value = str(value or "")
    if raw_value.startswith("z:"):
        try:
            encoded = raw_value[2:]
            compressed = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            decompressor = zlib.decompressobj()
            unpacked = decompressor.decompress(compressed, 50_001)
            if len(unpacked) > 50_000 or decompressor.unconsumed_tail:
                return []
            raw_value = unpacked.decode("utf-8")
        except (ValueError, UnicodeDecodeError, zlib.error):
            return []
    numbers: list[str] = []
    for raw in re.split(r"[\r\n,;]+", raw_value):
        order_no = normalize_scanned_order_no(raw)
        if order_no and order_no not in numbers:
            numbers.append(order_no)
    return numbers[:RECEIVABLE_IMPORT_LIMIT]


def packed_receivable_order_numbers(order_numbers: list[str]) -> str:
    raw = "\n".join(order_numbers).encode("utf-8")
    encoded = base64.urlsafe_b64encode(zlib.compress(raw, level=9)).decode("ascii").rstrip("=")
    return f"z:{encoded}" if encoded else ""


def receivable_order_numbers_from_excel(content: bytes, filename: str) -> list[str]:
    suffix = Path(filename or "").suffix.lower()
    if suffix not in {".xlsx", ".xlsm", ".xls", ".xsl"}:
        raise ValueError("仅支持 XLSX、XLSM 或 XLS 格式的 Excel 文件（兼容 XSL 后缀）")
    if not content:
        raise ValueError("上传的 Excel 文件为空")
    legacy = suffix in {".xls", ".xsl"} and not content.startswith(b"PK")
    if not legacy:
        try:
            with ZipFile(BytesIO(content)) as archive:
                if len(archive.infolist()) > 2000 or sum(item.file_size for item in archive.infolist()) > RECEIVABLE_IMPORT_MAX_UNCOMPRESSED_BYTES:
                    raise ValueError("Excel 文件内容过大")
        except BadZipFile as exc:
            raise ValueError("Excel 文件无法读取，请确认文件没有损坏") from exc

    try:
        if legacy:
            import xlrd

            workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        else:
            from openpyxl import load_workbook

            workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError("Excel 文件无法读取，请确认文件格式正确") from exc

    numbers: list[str] = []
    header_names = {"订单号", "订单编号", "order no", "order number", "orderno"}
    try:
        if legacy:
            sheet = workbook.sheet_by_index(0)
            rows = ((sheet.cell_value(index, 0),) for index in range(sheet.nrows)) if sheet.ncols else ()
        else:
            sheet = workbook.worksheets[0]
            rows = sheet.iter_rows(min_col=1, max_col=1, values_only=True)
        for row_index, row in enumerate(rows, start=1):
            raw = row[0]
            if raw is None:
                continue
            if isinstance(raw, float) and raw.is_integer():
                raw = int(raw)
            order_no = normalize_scanned_order_no(raw)
            if not order_no or (row_index == 1 and order_no.lower() in header_names):
                continue
            if order_no not in numbers:
                numbers.append(order_no)
            if len(numbers) > RECEIVABLE_IMPORT_LIMIT:
                raise ValueError(f"一次最多导入 {RECEIVABLE_IMPORT_LIMIT} 个订单号")
    finally:
        if legacy:
            workbook.release_resources()
        else:
            workbook.close()
    if not numbers:
        raise ValueError("Excel 第一列没有可用的订单号")
    return numbers


def all_matching_selected(form: Any) -> bool:
    return str(form.get("select_scope") or "") == "all_matching"


async def selected_receivable_ids(form: Any) -> list[int]:
    if not all_matching_selected(form):
        return selected_ids(form, "selected_ids")
    result = await run_in_threadpool(
        repo.finance_orders,
        str(form.get("receivable_q") or ""),
        str(form.get("receivable_q2") or ""),
        str(form.get("receivable_date_from") or ""),
        str(form.get("receivable_date_to") or ""),
        str(form.get("receivable_paid_status") or ""),
        str(form.get("receivable_shipped_status") or ""),
        1,
        BULK_MATCHING_LIMIT,
        receivable_order_numbers(form.get("receivable_order_nos")),
    )
    return [int(row["id"]) for row in result["rows"]]


async def selected_payable_ids(form: Any) -> list[str]:
    if not all_matching_selected(form):
        return [
            str(raw or "").strip()
            for raw in form.getlist("selected_ids")
            if re.fullmatch(r"(?:(?:outsource|plating):)?[1-9][0-9]*", str(raw or "").strip())
        ]
    result = await run_in_threadpool(
        repo.finance_outsource_records,
        str(form.get("payable_q") or ""),
        str(form.get("payable_factory") or ""),
        str(form.get("payable_date_from") or ""),
        str(form.get("payable_date_to") or ""),
        1,
        BULK_MATCHING_LIMIT,
    )
    return [str(row["id"]) for row in result["rows"]]


async def selected_workshop_record_ids(form: Any, department_key: str) -> list[int]:
    if not all_matching_selected(form):
        return selected_ids(form, "selected_ids")
    result = await run_in_threadpool(
        repo.workshop_records,
        str(form.get("q") or ""),
        department_key,
        1,
        BULK_MATCHING_LIMIT,
        str(form.get("reported_from") or ""),
        str(form.get("reported_to") or ""),
        str(form.get("employee_name") or ""),
    )
    return [int(row["id"]) for row in result["rows"]]

def compose_materials(form: Any) -> list[str]:
    catalogs = import_catalogs()
    allowed = set(catalogs["materials"])
    bases = normalized_form_list(form, "material_base")
    crafts = normalized_form_list(form, "material_craft")
    values: list[str] = []
    if bases and crafts:
        candidates = [f"{base}  {craft}" for base in bases for craft in crafts]
    elif bases:
        candidates = bases
    else:
        candidates = normalized_form_list(form, "materials")
    for candidate in candidates:
        if candidate in allowed and candidate not in values:
            values.append(candidate)
    return values


def split_materials(values: list[str]) -> tuple[list[str], list[str]]:
    catalogs = import_catalogs()
    base_allowed = set(catalogs["base_materials"])
    craft_allowed = set(catalogs["surface_crafts"])
    bases: list[str] = []
    crafts: list[str] = []
    for value in values:
        item = normalize_option(value)
        if "  " in item:
            base, craft = item.split("  ", 1)
            craft = normalize_option(craft)
        else:
            base, craft = item, ""
        if base in base_allowed and base not in bases:
            bases.append(base)
        if craft in craft_allowed and craft not in crafts:
            crafts.append(craft)
    return bases, crafts


def excel_response(sheet_name: str, headers: list[str], rows: list[list[Any]], prefix: str) -> Response:
    target = TMP_DIR / f"{uuid4().hex}.xlsx"
    try:
        export_rows_to_excel(target, sheet_name, headers, rows)
        content = target.read_bytes()
    finally:
        target.unlink(missing_ok=True)
    filename = f"{prefix}_{date.today().strftime('%Y%m%d')}.xlsx"
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def excel_response_with_thumbnails(
    sheet_name: str,
    headers: list[str],
    rows: list[list[Any]],
    thumbnail_paths: list[Path | None],
    prefix: str,
) -> Response:
    target = TMP_DIR / f"{uuid4().hex}.xlsx"
    try:
        export_rows_to_excel(target, sheet_name, headers, rows)
        from openpyxl import load_workbook
        from openpyxl.drawing.image import Image as ExcelImage

        workbook = load_workbook(target)
        sheet = workbook.active
        image_column = len(headers)
        sheet.column_dimensions[_excel_column_name(image_column)].width = 14
        for row_index, image_path in enumerate(thumbnail_paths, start=2):
            if not image_path or not image_path.is_file():
                continue
            try:
                image = ExcelImage(str(image_path))
            except Exception:
                continue
            max_width = 72
            max_height = 54
            scale = min(max_width / max(image.width, 1), max_height / max(image.height, 1), 1)
            image.width = int(image.width * scale)
            image.height = int(image.height * scale)
            sheet.row_dimensions[row_index].height = 45
            sheet.add_image(image, f"{_excel_column_name(image_column)}{row_index}")
        workbook.save(target)
        content = target.read_bytes()
    finally:
        target.unlink(missing_ok=True)
    filename = f"{prefix}_{date.today().strftime('%Y%m%d')}.xlsx"
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _excel_column_name(index: int) -> str:
    name = ""
    current = index
    while current > 0:
        current, remainder = divmod(current - 1, 26)
        name = chr(65 + remainder) + name
    return name


def first_order_image_path(row: dict[str, Any]) -> Path | None:
    for raw_name in loads_json(row.get("image_paths_json") or "[]"):
        name = safe_image_name(raw_name)
        if not name:
            continue
        image_path = IMAGES_DIR / name
        if image_path.is_file():
            return image_path
    return None


def first_order_thumbnail_path(row: dict[str, Any]) -> Path | None:
    image_path = first_order_image_path(row)
    if not image_path:
        return None
    return cached_thumbnail_path(image_path, THUMBNAILS_DIR)


def order_size_text(row: dict[str, Any]) -> str:
    parts: list[str] = []
    for label, key in (("\u9ad8", "height_mm"), ("\u5bbd", "width_mm"), ("\u539a", "thickness_mm"), ("\u76f4\u5f84", "diameter_mm")):
        value = str(row.get(key) or "").strip()
        if value:
            parts.append(f"{label}{value}")
    return "".join(parts)


def export_with_images(
    sheet_name: str,
    headers: list[str],
    rows: list[list[Any]],
    source_rows: list[dict[str, Any]],
    prefix: str,
) -> Response:
    image_headers = [*headers, "\u4ea7\u54c1\u7f29\u7565\u56fe"]
    image_rows = [[*row, ""] for row in rows]
    thumbnail_paths = [first_order_thumbnail_path(row) for row in source_rows]
    return excel_response_with_thumbnails(sheet_name, image_headers, image_rows, thumbnail_paths, prefix)


WORKSHOP_REPORT_DEFAULT_COLUMNS = ["department", "employee", "order_no", "product", "size", "quantity", "unit_price", "amount", "reported_at"]
WORKSHOP_REPORT_COLUMN_LABELS = {
    "department": "\u90e8\u95e8",
    "employee": "\u5458\u5de5",
    "order_no": "\u8ba2\u5355\u53f7",
    "product": "\u4ea7\u54c1",
    "material": "\u6750\u8d28",
    "size": "\u5c3a\u5bf8",
    "spec": "\u89c4\u683c",
    "quantity": "\u6570\u91cf",
    "reference_quantity": "\u53c2\u8003\u6570\u91cf",
    "unit_price": "\u5355\u4ef7",
    "unit_price_anomaly": "\u5355\u4ef7\u5f02\u5e38",
    "mold_fee": "\u88c5\u6a21/\u6253\u6837\u8d39",
    "calculated_unit_price": "\u5355\u4ef7",
    "amount": "\u91d1\u989d",
    "order_type": "\u8ba2\u5355\u7c7b\u522b",
    "note": "\u5907\u6ce8",
    "reported_at": "\u5f55\u5165\u65f6\u95f4",
    "product_image": "\u4ea7\u54c1\u7f29\u7565\u56fe",
}


def workshop_report_column_labels(department_key: str = "") -> dict[str, str]:
    labels = dict(WORKSHOP_REPORT_COLUMN_LABELS)
    if not department_key:
        labels["calculated_unit_price"] = "\u4e0a\u8272\u5355\u4ef7"
        return labels
    department = WORKSHOP_DEPARTMENTS.get(department_key, {})
    allowed = {
        "department", "order_no", "product", "quantity", "amount", "reported_at", "product_image",
    }
    if department.get("employees") or department.get("fixed_operator"):
        allowed.add("employee")
    if department_key in {"mold", "cutter", "press", "polishing", "painting", "diecast", "uv"}:
        allowed.add("size")
    if department.get("mold"):
        allowed.update({"material", "spec"})
    if department.get("piecework"):
        allowed.update({"reference_quantity", "unit_price", "unit_price_anomaly"})
    if department.get("mold_fee"):
        allowed.add("mold_fee")
    if department_key == "painting":
        allowed.add("calculated_unit_price")
        labels["unit_price"] = "\u989c\u8272\u5355\u4ef7"
        labels["mold_fee"] = "\u989c\u8272\u6570\u91cf"
    elif department_key == "uv":
        labels["mold_fee"] = "\u7248\u8d39"
    elif department_key in {"press", "diecast"}:
        labels["mold_fee"] = "\u88c5\u6a21\u8d39"
    elif department_key == "polishing":
        labels["mold_fee"] = "\u6253\u6837\u8d39"
    if department.get("tooling") or department.get("record_type"):
        allowed.add("order_type")
    if department.get("notes") or department.get("note_text"):
        allowed.add("note")
    return {key: label for key, label in labels.items() if key in allowed}


def workshop_report_default_columns(department_key: str = "") -> list[str]:
    labels = workshop_report_column_labels(department_key)
    columns = [column for column in WORKSHOP_REPORT_DEFAULT_COLUMNS if column in labels]
    extras = {
        "mold": ["material", "spec", "order_type"],
        "cutter": ["note", "order_type"],
        "press": ["mold_fee"],
        "polishing": ["mold_fee", "note"],
        "painting": ["mold_fee", "calculated_unit_price"],
        "diecast": ["mold_fee"],
        "uv": ["mold_fee", "note", "order_type"],
    }.get(department_key, [])
    return list(dict.fromkeys([*columns, *(column for column in extras if column in labels)]))


def workshop_report_departments() -> list[dict[str, Any]]:
    return [
        {"key": key, "name": str(department.get("name") or key), "employees": list(department.get("employees") or [])}
        for key, department in WORKSHOP_DEPARTMENTS.items()
        if department.get("piecework") or department.get("tooling")
    ]


def workshop_report_employee_options(department_key: str = "") -> list[str]:
    departments = workshop_report_departments()
    if department_key:
        for department in departments:
            if department["key"] == department_key:
                return list(department["employees"])
        return []
    names: list[str] = []
    for department in departments:
        for employee in department["employees"]:
            if employee not in names:
                names.append(employee)
    return names


def workshop_report_department_name(department_key: str = "") -> str:
    for department in workshop_report_departments():
        if department["key"] == department_key:
            return str(department["name"])
    return "\u5168\u90e8\u90e8\u95e8"


def selected_workshop_report_columns(form: Any, department_key: str = "") -> list[str]:
    allowed = set(workshop_report_column_labels(department_key))
    columns = [str(item or "").strip() for item in form.getlist("export_columns")]
    columns = [item for item in columns if item in allowed]
    if not columns:
        columns = workshop_report_default_columns(department_key)
    return list(dict.fromkeys(columns))


def workshop_report_cell(row: dict[str, Any], column: str) -> Any:
    if column == "department":
        return row.get("department_name") or ""
    if column == "employee":
        return row.get("operator_name") or ""
    if column == "order_no":
        return row.get("order_no") or ""
    if column == "product":
        return row.get("product_name") or ""
    if column == "material":
        return row.get("material") or ""
    if column == "size":
        return row.get("size_text") or order_size_text(row)
    if column == "spec":
        return row.get("spec") or ""
    if column == "quantity":
        return row.get("quantity") or 0
    if column == "reference_quantity":
        return row.get("reference_quantity") or 0
    if column == "unit_price":
        return row.get("unit_price") or 0
    if column == "unit_price_anomaly":
        return "\u662f" if row.get("unit_price_anomaly") else ""
    if column == "mold_fee":
        return row.get("mold_fee") or 0
    if column == "calculated_unit_price":
        if row.get("department_key") != "painting":
            return ""
        return float(row.get("unit_price") or 0) * float(row.get("mold_fee") or 0)
    if column == "amount":
        return row.get("amount") or 0
    if column == "order_type":
        return "\u91cd\u505a" if row.get("record_type") == "rework" else "\u6b63\u5e38"
    if column == "note":
        return row.get("note_text") or ""
    if column == "reported_at":
        return beijing_time(row.get("reported_at") or "")
    return ""


def workshop_report_export_payload(
    rows: list[dict[str, Any]],
    columns: list[str],
    column_labels: dict[str, str] | None = None,
) -> tuple[list[str], list[list[Any]], bool]:
    include_image = "product_image" in columns
    data_columns = [column for column in columns if column != "product_image"]
    labels = column_labels or WORKSHOP_REPORT_COLUMN_LABELS
    headers = [labels[column] for column in data_columns]
    data = [[workshop_report_cell(row, column) for column in data_columns] for row in rows]
    return headers, data, include_image


def safe_download_filename(value: str) -> str:
    cleaned = "".join(ch for ch in str(value or "") if ch not in '\\/?:*"<>|').strip().replace(" ", "")
    return cleaned or "workshop_report"


def excel_response_with_filename(
    sheet_name: str,
    headers: list[str],
    rows: list[list[Any]],
    source_rows: list[dict[str, Any]],
    filename_base: str,
    include_image: bool = False,
) -> Response:
    target = TMP_DIR / f"{uuid4().hex}.xlsx"
    final_headers = [*headers, WORKSHOP_REPORT_COLUMN_LABELS["product_image"]] if include_image else headers
    final_rows = [[*row, ""] for row in rows] if include_image else rows
    try:
        export_rows_to_excel(target, sheet_name, final_headers, final_rows)
        if include_image:
            from openpyxl import load_workbook
            from openpyxl.drawing.image import Image as ExcelImage

            workbook = load_workbook(target)
            sheet = workbook.active
            image_column = len(final_headers)
            sheet.column_dimensions[_excel_column_name(image_column)].width = 14
            for row_index, image_path in enumerate([first_order_thumbnail_path(row) for row in source_rows], start=2):
                if not image_path or not image_path.is_file():
                    continue
                try:
                    image = ExcelImage(str(image_path))
                except Exception:
                    continue
                max_width = 72
                max_height = 54
                scale = min(max_width / max(image.width, 1), max_height / max(image.height, 1), 1)
                image.width = int(image.width * scale)
                image.height = int(image.height * scale)
                sheet.row_dimensions[row_index].height = 45
                sheet.add_image(image, f"{_excel_column_name(image_column)}{row_index}")
            workbook.save(target)
        content = target.read_bytes()
    finally:
        target.unlink(missing_ok=True)
    filename = f"{safe_download_filename(filename_base)}_{date.today().strftime('%Y%m%d')}.xlsx"
    fallback = "workshop_report_" + date.today().strftime("%Y%m%d") + ".xlsx"
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"},
    )


def png_header_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(33)
    except OSError:
        return None
    if len(header) < 33 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        return None
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


def ensure_image_pixel_limit(width: int, height: int, target: Path) -> None:
    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
        target.unlink(missing_ok=True)
        raise ValueError(f"\u5355\u5f20\u56fe\u7247\u50cf\u7d20\u4e0d\u80fd\u8d85\u8fc7 {MAX_IMAGE_PIXELS:,}")


async def save_image_upload(upload: UploadFile, *, preview: bool = False) -> str:
    if not upload.filename:
        return ""
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise ValueError("\u4ea7\u54c1\u56fe\u7247\u4ec5\u652f\u6301 JPG\u3001PNG \u6216 WEBP")
    prefix = "preview-" if preview else ""
    target = IMAGES_DIR / f"{prefix}{uuid4().hex}{suffix}"
    size = 0
    with target.open("wb") as output:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                output.close()
                target.unlink(missing_ok=True)
                raise ValueError(f"\u5355\u5f20\u56fe\u7247\u4e0d\u80fd\u8d85\u8fc7 {MAX_IMAGE_MB} MB")
            output.write(chunk)
    header_dimensions = png_header_dimensions(target)
    if header_dimensions:
        ensure_image_pixel_limit(*header_dimensions, target)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(target) as image:
                width, height = image.size
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        target.unlink(missing_ok=True)
        raise ValueError(f"\u4ea7\u54c1\u56fe\u7247\u50cf\u7d20\u4e0d\u80fd\u8d85\u8fc7 {MAX_IMAGE_PIXELS:,}") from exc
    except (OSError, UnidentifiedImageError) as exc:
        target.unlink(missing_ok=True)
        raise ValueError("\u4ea7\u54c1\u56fe\u7247\u6587\u4ef6\u65e0\u6cd5\u8bc6\u522b\uff0c\u8bf7\u91cd\u65b0\u4e0a\u4f20") from exc
    ensure_image_pixel_limit(width, height, target)
    if not preview:
        await run_in_threadpool(create_image_thumbnail, target, THUMBNAILS_DIR)
    return target.name


async def save_images(files: list[UploadFile]) -> list[str]:
    paths: list[str] = []
    for upload in files[:6]:
        name = await save_image_upload(upload, preview=False)
        if name:
            paths.append(name)
    return paths

async def save_preview_images(files: list[UploadFile]) -> list[str]:
    paths: list[str] = []
    for upload in files[:6]:
        name = await save_image_upload(upload, preview=True)
        if name:
            paths.append(name)
    return paths


def safe_image_name(value: Any) -> str:
    name = Path(str(value or "")).name
    if not name or name != str(value or "") or Path(name).suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
        return ""
    return name


def image_is_visible_to_user(image_name: str, user: dict[str, Any]) -> bool:
    if not safe_image_name(image_name):
        return False
    with repo.connect() as conn:
        rows = conn.execute(
            """SELECT salesman, image_paths_json, component_parts_json
               FROM orders
               WHERE image_paths_json LIKE ? OR component_parts_json LIKE ?""",
            (f"%{image_name}%", f"%{image_name}%"),
        ).fetchall()
    for row in rows:
        image_names = loads_json(row["image_paths_json"] or "[]")
        component_images = [str(item.get("image") or "") for item in loads_json(row["component_parts_json"] or "[]") if isinstance(item, dict)]
        if image_name not in image_names and image_name not in component_images:
            continue
        if user.get("role") == "admin" or str(row["salesman"] or "") == user_display_name(user):
            return True
    return False


def merge_edit_images(form: Any, existing: dict[str, Any], uploaded_images: list[str]) -> tuple[list[str], list[str]]:
    existing_images = [name for name in loads_json(existing.get("image_paths_json") or "[]") if safe_image_name(name)]
    allowed_existing = set(existing_images)
    kept: list[str] = []
    for raw in form.getlist("existing_images"):
        name = safe_image_name(raw)
        if name in allowed_existing and name not in kept:
            kept.append(name)
    merged = kept + [name for name in uploaded_images if safe_image_name(name)]
    if len(merged) > 6:
        raise ValueError("产品图片最多 6 张")
    removed = [name for name in existing_images if name not in kept]
    return merged, removed


def copy_image_file(image_name: Any) -> str:
    source_name = safe_image_name(image_name)
    if not source_name:
        return ""
    source = IMAGES_DIR / source_name
    if not source.is_file():
        return ""
    target = IMAGES_DIR / f"{uuid4().hex}{source.suffix.lower()}"
    shutil.copy2(source, target)
    create_image_thumbnail(target, THUMBNAILS_DIR)
    return target.name


def copy_order_existing_images(
    form: Any,
    source_order: dict[str, Any],
    uploaded_images: list[str],
    component_parts_json: str,
) -> tuple[list[str], str]:
    source_images = [name for name in loads_json(source_order.get("image_paths_json") or "[]") if safe_image_name(name)]
    allowed_images = set(source_images)
    copied_images: list[str] = []
    for raw in form.getlist("existing_images"):
        name = safe_image_name(raw)
        if name in allowed_images:
            copied = copy_image_file(name)
            if copied:
                copied_images.append(copied)

    source_component_images = {
        str(item.get("image") or "")
        for item in loads_json(source_order.get("component_parts_json") or "[]")
        if isinstance(item, dict) and safe_image_name(item.get("image"))
    }
    component_parts = loads_json(component_parts_json or "[]")
    for part in component_parts:
        if not isinstance(part, dict):
            continue
        image_name = safe_image_name(part.get("image"))
        if image_name in source_component_images:
            part["image"] = copy_image_file(image_name)

    return copied_images + uploaded_images, dumps_json(component_parts)



async def parse_component_parts(form: Any, *, save_uploaded_images: bool = True) -> list[dict[str, str]]:
    texts = [str(item or "").strip() for item in form.getlist("component_text")]
    existing_images = [safe_image_name(item) for item in form.getlist("component_existing_image")]
    uploads = [item for item in form.getlist("component_image") if isinstance(item, UploadFile)]
    row_count = max(len(texts), len(existing_images), len(uploads))
    parts: list[dict[str, str]] = []
    for index in range(row_count):
        text_value = texts[index] if index < len(texts) else ""
        existing_image = existing_images[index] if index < len(existing_images) else ""
        upload = uploads[index] if index < len(uploads) else None
        image_name = existing_image
        if upload and upload.filename:
            image_name = await save_image_upload(upload, preview=not save_uploaded_images)
        if text_value or image_name:
            parts.append({"text": text_value, "image": image_name})
    return parts

async def order_payload(form: Any, *, save_uploaded_images: bool = True) -> dict[str, Any]:
    images = [item for item in form.getlist("product_images") if isinstance(item, UploadFile)]
    image_paths = await save_images(images) if save_uploaded_images else await save_preview_images(images)
    component_parts = await parse_component_parts(form, save_uploaded_images=save_uploaded_images)
    customer_code = as_int(form.get("order_prefix_no"))
    return {
        "order_type": str(form.get("order_type") or "新订单"),
        "salesman": str(form.get("salesman") or "").strip(),
        "order_no": normalize_scanned_order_no(form.get("order_no")),
        "_manual_order_no": form.get("manual_order_no") == "1",
        "product_name": str(form.get("product_name") or "").strip(),
        "order_date": str(form.get("order_date") or "").strip(),
        "delivery_date": str(form.get("delivery_date") or "").strip(),
        "quantity": as_int(form.get("quantity")),
        "spare_quantity": as_int(form.get("spare_quantity")),
        "quantity_unit": str(form.get("quantity_unit") or "个"),
        "unit_price": as_float(form.get("unit_price")),
        "price_tiers_json": dumps_json(parse_price_tiers(form)),
        "extra_fee": as_float(form.get("extra_fee")),
        "paid_status": 0,
        "shipped_status": 0,
        "invoice_status": int(form.get("invoice_status") == "1"),
        "order_prefix_no": customer_code,
        "customer_code": customer_code,
        "customer_name": "",
        "production_no": str(form.get("production_no") or "").strip(),
        "bi_no": str(form.get("bi_no") or "").strip(),
        "width_mm": str(form.get("width_mm") or "").strip(),
        "diameter_mm": str(form.get("diameter_mm") or "").strip(),
        "height_mm": str(form.get("height_mm") or "").strip(),
        "thickness_mm": str(form.get("thickness_mm") or "").strip(),
        "size_as_sample": int(form.get("size_as_sample") == "1"),
        "materials_json": dumps_json(compose_materials(form)),
        "material_note": str(form.get("material_note") or "").strip(),
        "material_note_red": 1,
        "plating_json": dumps_json(form.getlist("plating")),
        "plating_note": str(form.get("plating_note") or "").strip(),
        "plating_note_red": 1,
        "accessories_json": dumps_json(normalized_form_list(form, "accessories")),
        "accessories_note": str(form.get("accessories_note") or "").strip(),
        "accessories_note_red": 1,
        "polishing_json": dumps_json(form.getlist("polishing")),
        "polishing_note": str(form.get("polishing_note") or "").strip(),
        "polishing_note_red": 1,
        "coloring_json": dumps_json(form.getlist("coloring")),
        "coloring_text": "",
        "coloring_note": str(form.get("coloring_note") or "").strip(),
        "coloring_note_red": 1,
        "resin_json": dumps_json(form.getlist("resin")),
        "resin_note": str(form.get("resin_note") or "").strip(),
        "resin_note_red": 1,
        "packaging_json": dumps_json(normalized_form_list(form, "packaging")),
        "packaging_rule": "",
        "packaging_note": str(form.get("packaging_note") or "").strip(),
        "packaging_note_red": 1,
        "back_mode": str(form.get("back_mode") or ""),
        "back_mode_note": str(form.get("back_mode_note") or "").strip(),
        "back_mode_note_red": 1,
        "global_note": str(form.get("global_note") or "").strip(),
        "global_note_font_size": note_font_size(form.get("global_note_font_size")),
        "global_note_red": 1,
        "image_paths_json": dumps_json(image_paths),
        "component_parts_json": dumps_json(component_parts),
    }


JSON_CHANGE_FIELDS = {
    "materials_json", "plating_json", "accessories_json", "polishing_json",
    "coloring_json", "resin_json", "packaging_json", "image_paths_json", "component_parts_json", "price_tiers_json",
}
ORDER_CHANGE_LABELS = {
    "order_type": "订单类型",
    "salesman": "业务员",
    "order_no": "订单编号",
    "product_name": "品名",
    "order_date": "下单日期",
    "delivery_date": "交货日期",
    "quantity": "数量",
    "spare_quantity": "备品数量",
    "quantity_unit": "单位",
    "unit_price": "单价",
    "price_tiers_json": "拆分单价",
    "extra_fee": "附加费",
    "invoice_status": "开票状态",
    "order_prefix_no": "客户编码",
    "customer_code": "客户编码",
    "production_no": "生产制号",
    "bi_no": "PO号",
    "width_mm": "宽",
    "diameter_mm": "直径",
    "height_mm": "高",
    "thickness_mm": "厚",
    "size_as_sample": "尺寸如样",
    "materials_json": "制作工艺",
    "material_note": "制作工艺备注",
    "plating_json": "电镀工艺",
    "plating_note": "电镀备注",
    "accessories_json": "配件",
    "accessories_note": "配件备注",
    "polishing_json": "抛光",
    "polishing_note": "抛光备注",
    "coloring_json": "上色",
    "coloring_note": "上色备注",
    "resin_json": "树脂",
    "resin_note": "树脂备注",
    "packaging_json": "包装",
    "packaging_note": "包装备注",
    "back_mode": "背面方式",
    "back_mode_note": "背面备注",
    "global_note": "订单总备注",
    "image_paths_json": "产品图片",
}
SUMMARY_SKIP_FIELDS = {
    "paid_status", "shipped_status", "customer_name", "coloring_text", "packaging_rule",
    "material_note_red", "plating_note_red", "accessories_note_red", "polishing_note_red",
    "coloring_note_red", "resin_note_red", "packaging_note_red", "back_mode_note_red", "global_note_font_size", "global_note_red",
}


def _summary_json_value(value: Any) -> str:
    if isinstance(value, list):
        items = [str(item) for item in value if str(item).strip()]
    else:
        try:
            loaded = loads_json(str(value or "[]"))
            items = [str(item) for item in loaded if str(item).strip()]
        except Exception:
            items = []
    return "、".join(items) if items else "空"


def _summary_scalar_value(key: str, value: Any) -> str:
    if key == "price_tiers_json":
        return price_tier_label(value) or "空"
    if key in JSON_CHANGE_FIELDS:
        return _summary_json_value(value)
    if key in {"size_as_sample", "invoice_status"}:
        return "是" if int(value or 0) else "否"
    if value is None or value == "":
        return "空"
    return str(value)


def summarize_order_changes(existing: dict[str, Any], proposed: dict[str, Any]) -> str:
    changes: list[str] = []
    for key in ORDER_COLUMNS:
        if key in SUMMARY_SKIP_FIELDS:
            continue
        old_value = _summary_scalar_value(key, existing.get(key))
        new_value = _summary_scalar_value(key, proposed.get(key))
        if old_value == new_value:
            continue
        label = ORDER_CHANGE_LABELS.get(key, key)
        changes.append(f"{label}从{old_value}修改为{new_value}")
    return "，".join(changes)


def outsource_edit_payload(form: Any) -> dict[str, Any]:
    process_name = str(form.get("process_name") or "").strip()
    factory_name = str(form.get("factory_name") or "").strip()
    product_quantity = as_float(form.get("product_quantity"))
    spare_quantity = as_float(form.get("spare_quantity"))
    if process_name == "开水口":
        spare_quantity = 0.0
    unit_price = as_float(form.get("unit_price"))
    quantity = product_quantity + spare_quantity
    if not process_name or not factory_name:
        raise ValueError("工序和加工厂不能为空")
    if min(product_quantity, spare_quantity, unit_price) < 0 or quantity <= 0:
        raise ValueError("数量和加工单价必须为非负数，合计数量须大于 0")

    processing_fee = length_mm = width_mm = thickness_mm = 0.0
    density, weight = 0.00785, 0.0055
    material_unit_price = 0.0
    color_count = None
    plate_fee = 0.0
    mold_fee = 0.0
    amount: float | None
    if process_name == "冲压":
        processing_fee = as_float(form.get("processing_fee"))
        length_mm = as_float(form.get("length_mm"))
        width_mm = as_float(form.get("width_mm"))
        thickness_mm = as_float(form.get("thickness_mm"))
        density = as_float(form.get("density"), 0.00785)
        weight = as_float(form.get("weight"), 0.0055)
        if min(length_mm, width_mm, thickness_mm, density, weight) <= 0:
            raise ValueError("冲压的长、宽、厚、密度和重量必须大于 0")
        material_unit_price = (length_mm + 3) * (width_mm + 3) * thickness_mm * density * weight
        amount = quantity * (unit_price + material_unit_price) + processing_fee
    elif process_name == "上色":
        color_count = as_int(form.get("color_count"))
        if color_count <= 0:
            raise ValueError("上色记录必须填写大于 0 的颜色数量")
        amount = quantity * unit_price * color_count
    elif process_name == "印刷/UV":
        plate_fee = as_float(form.get("plate_fee"))
        if plate_fee < 0:
            raise ValueError("版费不能为负数")
        amount = quantity * unit_price + plate_fee
    elif process_name == "\u4f4e\u6e29\u950c\u5408\u91d1":
        mold_fee = as_float(form.get("mold_fee"))
        if mold_fee < 0:
            raise ValueError("\u6a21\u5177\u8d39\u4e0d\u80fd\u4e3a\u8d1f\u6570")
        amount = quantity * unit_price + mold_fee
    elif process_name == "压铸":
        mold_fee = as_float(form.get("mold_fee"))
        if mold_fee < 0:
            raise ValueError("开水口不能为负数")
        amount = quantity * unit_price + mold_fee
    else:
        amount = quantity * unit_price

    flag_type = str(form.get("flag_type") or "")
    return {
        "process_name": process_name,
        "factory_name": factory_name,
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
        "outsource_date": str(form.get("outsource_date") or date.today().isoformat()).strip(),
        "remark": str(form.get("remark") or "").strip(),
        "amount": amount,
        "remake_flag": int(flag_type == "remake"),
        "replenishment_flag": int(flag_type == "replenishment"),
        "paid_status": int(form.get("paid_status") == "1"),
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", page_context(request, error=""))


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request):
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return templates.TemplateResponse(
            request, "login.html", page_context(request, error="页面已过期，请重试"), status_code=400
        )
    user = await run_in_threadpool(repo.authenticate, str(form.get("username") or ""), str(form.get("password") or ""))
    if not user:
        return templates.TemplateResponse(
            request, "login.html", page_context(request, error="用户名或密码错误"), status_code=401
        )
    request.session.clear()
    request.session["user_id"] = user["id"]
    csrf_token(request.session)
    await run_in_threadpool(repo.audit, user, "login", "", client_ip(request))
    if user.get("role") == "workshop":
        return RedirectResponse("/workshop", status_code=303)
    if user.get("role") == "plating":
        return RedirectResponse("/plating", status_code=303)
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
async def logout(request: Request):
    form = await request.form()
    if valid_form_csrf(request, str(form.get("csrf") or "")):
        request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    user, denied = require_page(request)
    if denied:
        return denied
    if user["role"] == "workshop":
        return RedirectResponse("/workshop", status_code=303)
    if user["role"] == "plating":
        return RedirectResponse("/plating", status_code=303)
    return templates.TemplateResponse(request, "dashboard.html", page_context(request, stats=repo.dashboard()))


@app.get("/plating", response_class=HTMLResponse)
def plating_page(
    request: Request,
    q: str = "",
    page: int = 1,
    created: int = 0,
    reported_from: str = "",
    reported_to: str = "",
):
    _, denied = require_page(request, {"plating"})
    if denied:
        return denied
    return templates.TemplateResponse(
        request,
        "plating.html",
        page_context(
            request,
            created=max(0, created),
            error="",
            result=repo.workshop_records(
                q, "plating", page, reported_from=reported_from, reported_to=reported_to,
            ),
            q=q,
            reported_from=reported_from,
            reported_to=reported_to,
        ),
    )


@app.get("/plating/order-lookup")
def plating_order_lookup(request: Request, order_no: str = ""):
    _, denied = require_page(request, {"plating"})
    if denied:
        return JSONResponse({"error": "未登录或无权限"}, status_code=401)
    order = repo.plating_order_lookup(order_no)
    if not order:
        return JSONResponse({"error": "订单不存在"}, status_code=404)
    return {"order": order}


@app.post("/plating", response_class=HTMLResponse)
async def plating_submit(request: Request):
    user, denied = require_page(request, {"plating"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    processes = form.getlist("process_name")
    secondary_processes = form.getlist("process_name_2")
    sizes = form.getlist("size_text")
    quantities = form.getlist("quantity")
    unit_prices = form.getlist("unit_price")
    amounts = form.getlist("amount")
    remarks = form.getlist("remark")
    rows = []
    for index, order_no in enumerate(form.getlist("order_no")):
        rows.append({
            "order_no": order_no,
            "process_name": processes[index] if index < len(processes) else "",
            "process_name_2": secondary_processes[index] if index < len(secondary_processes) else "",
            "size_text": sizes[index] if index < len(sizes) else "",
            "quantity": quantities[index] if index < len(quantities) else "",
            "unit_price": unit_prices[index] if index < len(unit_prices) else "0",
            "amount": amounts[index] if index < len(amounts) else "",
            "remark": remarks[index] if index < len(remarks) else "",
        })
    try:
        created_ids = await run_in_threadpool(repo.create_plating_records, rows, user)
        await run_in_threadpool(repo.audit, user, "plating.report", str(len(created_ids)), client_ip(request))
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "plating.html",
            page_context(
                request,
                created=0,
                error=str(exc),
                result=repo.workshop_records("", "plating", 1),
                q="",
                reported_from="",
                reported_to="",
            ),
            status_code=422,
        )
    return RedirectResponse(f"/plating?created={len(created_ids)}", status_code=303)


@app.get("/plating/records/{record_id}/edit", response_class=HTMLResponse)
def plating_record_edit_page(request: Request, record_id: int):
    _, denied = require_page(request, {"plating"})
    if denied:
        return denied
    record = repo.plating_record(record_id)
    if not record:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=404, message="电镀记录不存在"),
            status_code=404,
        )
    return templates.TemplateResponse(
        request,
        "plating_edit.html",
        page_context(request, record=record, error=""),
    )


@app.post("/plating/records/{record_id}/edit", response_class=HTMLResponse)
async def plating_record_edit(request: Request, record_id: int):
    user, denied = require_page(request, {"plating"})
    if denied:
        return denied
    record = repo.plating_record(record_id)
    if not record:
        return Response("电镀记录不存在", status_code=404)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    values = {
        "process_name": form.get("process_name"),
        "process_name_2": form.get("process_name_2"),
        "size_text": form.get("size_text"),
        "quantity": form.get("quantity"),
        "unit_price": form.get("unit_price"),
        "amount": form.get("amount"),
        "remark": form.get("remark"),
    }
    try:
        if user.get("role") == "admin":
            order_no = await run_in_threadpool(repo.update_plating_record, record_id, values)
            await run_in_threadpool(repo.audit, user, "plating.update", f"{record_id}:{order_no}", client_ip(request))
            redirect_url = "/plating"
        else:
            request_id = await run_in_threadpool(
                repo.create_plating_record_request,
                record_id,
                user,
                "update",
                str(form.get("reason") or "").strip(),
                values,
            )
            await run_in_threadpool(repo.audit, user, "plating.update_request", str(request_id), client_ip(request))
            redirect_url = "/messages"
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "plating_edit.html",
            page_context(
                request,
                record={**record, **values, "reason": str(form.get("reason") or "").strip()},
                error=str(exc),
            ),
            status_code=422,
        )
    return RedirectResponse(redirect_url, status_code=303)


@app.post("/plating/records/{record_id}/delete")
async def plating_record_delete(request: Request, record_id: int):
    user, denied = require_page(request, {"admin"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        order_no = await run_in_threadpool(repo.delete_workshop_record, record_id, "plating")
    except ValueError as exc:
        return Response(str(exc), status_code=404)
    await run_in_threadpool(repo.audit, user, "plating.delete", f"{record_id}:{order_no}", client_ip(request))
    return RedirectResponse("/plating", status_code=303)


@app.post("/plating/records/{record_id}/delete-request")
async def plating_record_delete_request(request: Request, record_id: int):
    user, denied = require_page(request, {"plating"})
    if denied:
        return denied
    if user.get("role") == "admin":
        return Response("管理员请直接删除记录", status_code=400)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        request_id = await run_in_threadpool(
            repo.create_plating_record_request,
            record_id,
            user,
            "delete",
            str(form.get("reason") or "").strip(),
            None,
        )
        await run_in_threadpool(repo.audit, user, "plating.delete_request", str(request_id), client_ip(request))
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=400, message=str(exc)),
            status_code=400,
        )
    return RedirectResponse("/messages", status_code=303)


@app.post("/plating/export")
async def plating_export(request: Request):
    user, denied = require_page(request, {"plating"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    record_ids = await selected_workshop_record_ids(form, "plating")
    rows = await run_in_threadpool(repo.workshop_record_rows, record_ids, "plating")
    if not rows:
        return Response("请至少选择一条电镀记录", status_code=400)
    data = [[
        row.get("order_no") or "",
        row.get("product_name") or "",
        row.get("material") or "",
        row.get("spec") or "",
        row.get("size_text") or "",
        row.get("quantity") or 1,
        row.get("unit_price") or 0,
        row.get("amount") or 0,
        row.get("note_text") or "",
        beijing_time(row.get("reported_at") or ""),
    ] for row in rows]
    headers = ["订单号", "产品", "工艺一", "工艺二", "规格", "数量", "加工单价", "金额", "备注", "录入时间"]
    await run_in_threadpool(repo.audit, user, "plating.export", str(len(rows)), client_ip(request))
    return await run_in_threadpool(
        export_with_images,
        "电镀",
        headers,
        data,
        rows,
        "plating_records",
    )


@app.get("/orders", response_class=HTMLResponse)
def orders(request: Request, q: str = "", page: int = 1):
    user, denied = require_page(request, {"admin", "sales", "finance", "production"})
    if denied:
        return denied
    salesman = user_display_name(user) if user["role"] == "sales" else None
    result = repo.list_orders(q, page, salesman=salesman)
    return templates.TemplateResponse(request, "orders.html", page_context(request, result=result, q=q, list_mode="orders"))


@app.get("/orders/shipping", response_class=HTMLResponse)
def order_shipping(request: Request):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    return templates.TemplateResponse(request, "order_shipping.html", page_context(request, shipped=0, error=""))


@app.get("/api/orders/shipping-lookup")
def shipping_lookup(request: Request, order_no: str = ""):
    user, denied = require_page(request, {"sales"})
    if denied:
        return JSONResponse({"error": "未登录或无权限"}, status_code=401)
    record = repo.shipping_order(order_no)
    if not record:
        return JSONResponse({"error": "订单不存在"}, status_code=404)
    record["image_url"] = f"/api/orders/shipping-image/{record['id']}" if first_order_image_path(record) else ""
    record.pop("image_paths_json", None)
    return {"order": record}


@app.get("/api/orders/shipping-image/{order_id}")
def shipping_order_image(request: Request, order_id: int):
    _, denied = require_page(request, {"sales"})
    if denied:
        return denied
    record = repo.get_order(order_id)
    image_path = first_order_image_path(record or {})
    if not image_path:
        return Response(status_code=404)
    return FileResponse(image_path)


@app.get("/api/orders/{order_id}/preview-image")
def order_list_preview_image(request: Request, order_id: int):
    user, denied = require_page(request, {"admin", "sales", "finance", "production"})
    if denied:
        return denied
    record = repo.get_order(order_id)
    if not record or sales_order_forbidden(user, record):
        return Response(status_code=404)
    image_path = first_order_image_path(record)
    if not image_path:
        return Response(status_code=404)
    return FileResponse(image_path)


@app.post("/orders/ship-batch", response_class=HTMLResponse)
async def ship_orders_batch(request: Request):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    raw_order_ids = form.getlist("order_ids")
    order_ids = [as_int(value) for value in raw_order_ids]
    if not any(order_ids):
        return templates.TemplateResponse(
            request,
            "order_shipping.html",
            page_context(request, shipped=0, error="请至少勾选或扫描一个订单"),
            status_code=400,
        )
    quantities = form.getlist("shipping_quantity")
    unit_prices = form.getlist("shipping_unit_price")
    extra_fees = form.getlist("shipping_extra_fee")
    has_shipping_updates = bool(quantities or unit_prices or extra_fees)
    try:
        if has_shipping_updates:
            rows = [
                {
                    "order_id": raw_order_id,
                    "quantity": quantities[index] if index < len(quantities) else "",
                    "unit_price": unit_prices[index] if index < len(unit_prices) else "",
                    "extra_fee": extra_fees[index] if index < len(extra_fees) else "",
                }
                for index, raw_order_id in enumerate(raw_order_ids)
            ]
            changed = await run_in_threadpool(repo.ship_orders_with_updates, rows)
        else:
            changed = await run_in_threadpool(repo.set_orders_shipped_many, order_ids, True)
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "order_shipping.html",
            page_context(request, shipped=0, error=str(exc)),
            status_code=422,
        )
    await run_in_threadpool(repo.audit, user, "order.ship_batch", f"{changed}:{','.join(str(item) for item in order_ids if item)}", client_ip(request))
    referer = str(request.headers.get("referer") or "")
    if "/orders/shipping" in referer:
        return templates.TemplateResponse(request, "order_shipping.html", page_context(request, shipped=changed, error=""))
    return RedirectResponse("/orders", status_code=303)


@app.get("/production", response_class=HTMLResponse)
def production_orders(request: Request, q: str = "", page: int = 1):
    _, denied = require_page(request, {"production"})
    if denied:
        return denied
    result = repo.list_orders(q, page)
    return templates.TemplateResponse(request, "orders.html", page_context(request, result=result, q=q, list_mode="production"))


@app.get("/replenishments", response_class=HTMLResponse)
def replenishment_orders(
    request: Request,
    reported_from: str = "",
    reported_to: str = "",
    page: int = 1,
):
    user, denied = require_page(request, {"admin", "production", "sales"})
    if denied:
        return denied
    salesman = user_display_name(user) if user.get("role") == "sales" else None
    result = repo.replenishment_records(reported_from, reported_to, salesman, page)
    return templates.TemplateResponse(
        request,
        "replenishments.html",
        page_context(
            request,
            result=result,
            q="",
            reported_from=reported_from,
            reported_to=reported_to,
        ),
    )


@app.post("/replenishments/export")
async def replenishment_orders_export(request: Request):
    user, denied = require_page(request, {"admin", "production", "sales"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    reported_from = str(form.get("reported_from") or "").strip()
    reported_to = str(form.get("reported_to") or "").strip()
    salesman = user_display_name(user) if user.get("role") == "sales" else None
    result = await run_in_threadpool(
        repo.replenishment_records,
        reported_from,
        reported_to,
        salesman,
        1,
        100000,
    )
    rows = [[
        row.get("serial_no") or "",
        int(row.get("quantity") or 0),
        row.get("requester_name") or "",
        row.get("reason") or "",
        beijing_time(row.get("occurred_at") or ""),
    ] for row in result["rows"]]
    await run_in_threadpool(
        repo.audit,
        user,
        "replenishment.export",
        f"{reported_from or 'all'}:{reported_to or 'all'}:{len(rows)}",
        client_ip(request),
    )
    return await run_in_threadpool(
        excel_response,
        "补数单",
        ["流水号", "数量", "补数人", "原因", "时间"],
        rows,
        "replenishment_orders",
    )


@app.get("/messages", response_class=HTMLResponse)
def messages(request: Request, status: str = ""):
    user, denied = require_page(request, {"admin", "sales", "finance", "production", "workshop", "plating"})
    if denied:
        return denied
    default_status = "pending" if user["role"] == "admin" and status == "" else status
    normalized_status = default_status if default_status in {"", "pending", "approved", "rejected"} else "pending"
    requester_id = None if user["role"] == "admin" else int(user["id"])
    return templates.TemplateResponse(
        request,
        "messages.html",
        page_context(
            request,
            requests=repo.list_edit_requests(normalized_status, requester_id),
            status=normalized_status,
        ),
    )

@app.post("/messages/{request_id}/review")
async def review_message(request: Request, request_id: int):
    user, denied = require_page(request, {"admin"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    approved = str(form.get("decision") or "") == "approve"
    note = str(form.get("review_note") or "").strip()
    try:
        order_no = await run_in_threadpool(repo.review_edit_request, request_id, user, approved, note)
        await run_in_threadpool(
            repo.audit,
            user,
            "order.edit_request.review",
            f"{request_id}:{order_no}:{'approved' if approved else 'rejected'}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=400, message=str(exc)),
            status_code=400,
        )
    return RedirectResponse("/messages", status_code=303)

@app.get("/orders/new", response_class=HTMLResponse)
def new_order(request: Request):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    today = date.today().isoformat()
    return templates.TemplateResponse(
        request, "order_form.html",
        page_context(
            request,
            catalogs=import_catalogs(),
            customers=repo.list_customers(),
            today=today,
            order_no="",
            customer_selection="",
            default_salesman=user_display_name(user),
            error="",
        ),
    )


@app.get("/orders/{order_id}/copy", response_class=HTMLResponse)
def copy_order_page(request: Request, order_id: int):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    record = _editable_order(order_id)
    if not record:
        return Response(status_code=404)
    if sales_order_forbidden(user, record):
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=403, message="forbidden"), status_code=403
        )
    record["order_date"] = datetime.now(BEIJING_TZ).date().isoformat()
    return templates.TemplateResponse(
        request,
        "order_edit.html",
        page_context(request, order=record, catalogs=import_catalogs(), error="", edit_request=None, copy_mode=True),
    )


@app.get("/api/next-order-no")
def next_order_no(request: Request, order_date: str = "", order_prefix_no: int = 1, force: int = 0):
    user, denied = require_page(request, {"sales"})
    if denied:
        return JSONResponse({"error": "未登录或无权限"}, status_code=401)
    normalized_date = order_date.strip() or date.today().isoformat()
    try:
        date.fromisoformat(normalized_date)
    except ValueError:
        return JSONResponse({"error": "下单日期格式无效"}, status_code=400)
    try:
        return {"order_no": repo.reserve_order_no(
            normalized_date,
            order_prefix_no,
            int(user.get("id") or 0),
            force_new=bool(force),
        )}
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/orders/preview")
async def preview_order(request: Request):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    preview_images: list[str] = []
    try:
        payload = await order_payload(form, save_uploaded_images=False)
        if user["role"] != "admin":
            payload["salesman"] = user_display_name(user)
        preview_images = loads_json(payload.get("image_paths_json") or "[]")
        preview_images.extend([item.get("image") for item in loads_json(payload.get("component_parts_json") or "[]") if isinstance(item, dict)])
        if not payload["product_name"] or payload["quantity"] <= 0 or payload["spare_quantity"] < 0 or not str(form.get("spare_quantity") or "").strip():
            raise ValueError("产品名称、有效数量和备品数量为必填项")
        content = await run_in_threadpool(render_order_pdf, payload)
    except ValueError as exc:
        return Response(str(exc), status_code=422)
    finally:
        for image_name in preview_images:
            if str(image_name).startswith("preview-"):
                (IMAGES_DIR / Path(image_name).name).unlink(missing_ok=True)
    safe_name = str(form.get("order_no") or "preview").replace("/", "-")
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{safe_name}_preview.pdf"'},
    )

@app.post("/orders/new", response_class=HTMLResponse)
async def create_order(request: Request):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=400, message="页面已过期，请重新提交"), status_code=400
        )
    copy_source_order: dict[str, Any] | None = None
    try:
        copy_source_order_id = as_int(form.get("copy_source_order_id"))
        if copy_source_order_id:
            copy_source_order = repo.get_order(copy_source_order_id)
            if not copy_source_order:
                raise ValueError("原订单不存在，无法开新单")
            if sales_order_forbidden(user, copy_source_order):
                raise ValueError("没有权限基于该订单开新单")
        payload = await order_payload(form)
        if user["role"] != "admin":
            payload["salesman"] = user_display_name(user)
        payload["_reservation_user_id"] = int(user.get("id") or 0)
        if not payload["product_name"] or payload["quantity"] <= 0 or payload["spare_quantity"] < 0 or not str(form.get("spare_quantity") or "").strip():
            raise ValueError("产品名称、有效数量和备品数量为必填项")
        if copy_source_order:
            uploaded_images = loads_json(payload.get("image_paths_json") or "[]")
            image_paths, component_parts_json = copy_order_existing_images(
                form,
                copy_source_order,
                uploaded_images,
                str(payload.get("component_parts_json") or "[]"),
            )
            if len(image_paths) > 6:
                raise ValueError("产品图片最多 6 张")
            payload["image_paths_json"] = dumps_json(image_paths)
            payload["component_parts_json"] = component_parts_json
        order_id, order_no = await run_in_threadpool(repo.create_order, payload)
        await run_in_threadpool(repo.audit, user, "order.create", order_no, client_ip(request))
        if copy_source_order:
            await run_in_threadpool(repo.audit, user, "order.copy", f"{copy_source_order['id']}:{order_id}", client_ip(request))
        stored_customer_file = await run_in_threadpool(
            finalize_customer_order_file,
            str(form.get("customer_file_token") or ""),
            user,
            order_no,
        )
        if stored_customer_file:
            await run_in_threadpool(repo.audit, user, "order.customer_file.store", stored_customer_file, client_ip(request))
    except ValueError as exc:
        if copy_source_order:
            record = _editable_order(int(copy_source_order["id"]))
            record["order_date"] = str(form.get("order_date") or "").strip() or datetime.now(BEIJING_TZ).date().isoformat()
            return templates.TemplateResponse(
                request,
                "order_edit.html",
                page_context(
                    request,
                    order=record,
                    catalogs=import_catalogs(),
                    error=str(exc),
                    edit_request=None,
                    copy_mode=True,
                ),
                status_code=422,
            )
        return templates.TemplateResponse(
            request, "order_form.html",
            page_context(
                request,
                catalogs=import_catalogs(),
                customers=repo.list_customers(),
                today=date.today().isoformat(),
                order_no=str(form.get("order_no") or "").strip(),
                customer_selection=str(form.get("customer_selection") or "").strip(),
                customer_file_token=str(form.get("customer_file_token") or "").strip(),
                default_salesman=user_display_name(user),
                error=str(exc),
            ),
            status_code=422,
        )
    return RedirectResponse(f"/orders/{order_id}?created=1", status_code=303)


def _editable_order(order_id: int) -> dict[str, Any] | None:
    record = repo.get_order(order_id)
    if not record:
        return None
    for key in ("materials_json", "plating_json", "accessories_json", "polishing_json",
                "coloring_json", "resin_json", "packaging_json", "image_paths_json", "component_parts_json"):
        record[key] = loads_json(record.get(key) or "[]")
    record["price_tiers"] = price_tiers_from_json(record.get("price_tiers_json"))
    material_bases, material_crafts = split_materials(record["materials_json"])
    record["material_base_json"] = material_bases
    record["material_craft_json"] = material_crafts
    return record


@app.get("/orders/{order_id}/edit", response_class=HTMLResponse)
def edit_order_page(request: Request, order_id: int, request_id: int = 0):
    user, denied = require_page(request)
    if denied:
        return denied
    if user["role"] != "admin" and user["role"] not in {"sales", "finance"}:
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=403, message="没有此功能的访问权限"), status_code=403
        )
    record = _editable_order(order_id)
    if not record:
        return Response(status_code=404)
    if sales_order_forbidden(user, record):
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=403, message="forbidden"), status_code=403
        )
    return templates.TemplateResponse(
        request, "order_edit.html",
        page_context(request, order=record, catalogs=import_catalogs(), error="", edit_request=None),
    )


@app.post("/orders/{order_id}/edit", response_class=HTMLResponse)
async def edit_order(request: Request, order_id: int):
    user, denied = require_page(request)
    if denied:
        return denied
    form = await request.form()
    if user["role"] != "admin" and user["role"] not in {"sales", "finance"}:
        return Response(status_code=403)
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    existing = repo.get_order(order_id)
    if not existing:
        return Response(status_code=404)
    if sales_order_forbidden(user, existing):
        return Response(status_code=403)
    try:
        payload = await order_payload(form)
        tiers = price_tiers_from_json(payload.get("price_tiers_json"))
        if tiers and abs(sum(item["quantity"] for item in tiers) - float(payload["quantity"] or 0)) > 1e-6:
            raise ValueError("拆分数量合计必须等于订单数量")
        if user["role"] == "sales":
            payload["salesman"] = user_display_name(user)
        if not payload["product_name"] or payload["quantity"] <= 0 or payload["spare_quantity"] < 0 or not str(form.get("spare_quantity") or "").strip():
            raise ValueError("产品名称、有效数量和备品数量为必填项")
        payload["paid_status"] = int(existing.get("paid_status") or 0)
        payload["shipped_status"] = int(existing.get("shipped_status") or 0)
        payload["shipped_at"] = existing.get("shipped_at")
        if user["role"] == "sales":
            payload["invoice_status"] = int(existing.get("invoice_status") or 0)
        uploaded_images = loads_json(payload.get("image_paths_json") or "[]")
        merged_images, removed_images = merge_edit_images(form, existing, uploaded_images)
        payload["image_paths_json"] = dumps_json(merged_images)
        existing_component_images = {str(item.get("image") or "") for item in loads_json(existing.get("component_parts_json") or "[]") if isinstance(item, dict)}
        proposed_component_images = {str(item.get("image") or "") for item in loads_json(payload.get("component_parts_json") or "[]") if isinstance(item, dict)}
        removed_component_images = [name for name in existing_component_images - proposed_component_images if safe_image_name(name)]
        if user["role"] == "admin":
            if not await run_in_threadpool(repo.update_order, order_id, payload, int(user.get("id") or 0) or None):
                return Response(status_code=404)
            for image_name in removed_images + removed_component_images:
                image_path = IMAGES_DIR / image_name
                image_path.unlink(missing_ok=True)
                remove_image_thumbnail(image_path, THUMBNAILS_DIR)
            await run_in_threadpool(repo.audit, user, "order.update", str(order_id), client_ip(request))
            return RedirectResponse(f"/orders/{order_id}", status_code=303)
        change_summary = summarize_order_changes(existing, payload)
        request_id = await run_in_threadpool(repo.create_proposed_edit_request, order_id, user, payload, change_summary)
        await run_in_threadpool(
            repo.audit,
            user,
            "order.edit_request.propose",
            f"{request_id}:{order_id}",
            client_ip(request),
        )
    except ValueError as exc:
        record = _editable_order(order_id)
        return templates.TemplateResponse(
            request, "order_edit.html",
            page_context(request, order=record, catalogs=import_catalogs(), error=str(exc), edit_request=None),
            status_code=422,
        )
    return RedirectResponse("/messages", status_code=303)

@app.post("/orders/{order_id}/edit-request")
async def request_order_edit(request: Request, order_id: int):
    user, denied = require_page(request, {"sales", "finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    reason = str(form.get("reason") or "").strip()
    try:
        request_id = await run_in_threadpool(repo.create_edit_request, order_id, user, reason)
        await run_in_threadpool(
            repo.audit,
            user,
            "order.edit_request.create",
            f"{request_id}:{order_id}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=400, message=str(exc)),
            status_code=400,
        )
    return RedirectResponse("/finance/receivables" if user["role"] == "finance" else "/orders", status_code=303)


@app.post("/orders/{order_id}/replenishment-request")
async def request_order_replenishment(request: Request, order_id: int):
    user, denied = require_page(request, {"production"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        request_id = await run_in_threadpool(
            repo.create_replenishment_request,
            order_id,
            user,
            as_int(form.get("quantity")),
            str(form.get("reason") or "").strip(),
        )
        await run_in_threadpool(
            repo.audit,
            user,
            "order.replenishment_request.create",
            f"{request_id}:{order_id}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=400, message=str(exc)),
            status_code=400,
        )
    return RedirectResponse("/production", status_code=303)

@app.post("/orders/{order_id}/ship")
async def ship_order(request: Request, order_id: int):
    user, denied = require_page(request, {"sales"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    record = await run_in_threadpool(repo.get_order, order_id)
    if not record:
        return Response(status_code=404)
    shipped = str(form.get("shipped") or "") == "1"
    await run_in_threadpool(repo.set_order_shipped, order_id, shipped)
    await run_in_threadpool(repo.audit, user, "order.ship", f"{order_id}:{int(shipped)}", client_ip(request))
    return RedirectResponse("/orders", status_code=303)

@app.post("/orders/{order_id}/delete")
async def delete_order(request: Request, order_id: int):
    user, denied = require_page(request, {"admin"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        order_no = await run_in_threadpool(repo.delete_order, order_id)
    except ValueError as exc:
        return templates.TemplateResponse(
            request, "error.html",
            page_context(request, status=409, message=str(exc)),
            status_code=409,
        )
    await run_in_threadpool(repo.audit, user, "order.delete", order_no, client_ip(request))
    return RedirectResponse("/orders", status_code=303)


@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(request: Request, order_id: int, created: int = 0):
    user, denied = require_page(request)
    if denied:
        return denied
    record = repo.get_order(order_id)
    if not record:
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=404, message="订单不存在"), status_code=404
        )
    if sales_order_forbidden(user, record):
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=403, message="forbidden"), status_code=403
        )
    for key in ("materials_json", "plating_json", "accessories_json", "polishing_json",
                "coloring_json", "resin_json", "packaging_json", "image_paths_json", "component_parts_json"):
        record[key] = loads_json(record.get(key) or "[]")
    outsource_records = repo.order_outsource_records(order_id)
    workshop_records = repo.order_workshop_records(order_id)
    workflow_steps = build_order_workflow(workshop_records, outsource_records, record)
    return templates.TemplateResponse(
        request,
        "order_detail.html",
        page_context(
            request,
            order=record,
            created=bool(created),
            outsource_records=outsource_records,
            workshop_records=workshop_records,
            workflow_steps=workflow_steps,
        ),
    )


@app.get("/images/{image_name}")
def product_image(request: Request, image_name: str):
    user, denied = require_page(request)
    if denied:
        return denied
    safe_name = safe_image_name(image_name)
    if not safe_name or not image_is_visible_to_user(safe_name, user):
        return Response(status_code=404)
    target = IMAGES_DIR / safe_name
    if not target.is_file():
        return Response(status_code=404)
    return FileResponse(target)


@app.get("/orders/{order_id}/pdf")
async def order_pdf(request: Request, order_id: int):
    user, denied = require_page(request)
    if denied:
        return denied
    record = await run_in_threadpool(repo.get_order, order_id)
    if not record:
        return Response(status_code=404)
    if sales_order_forbidden(user, record):
        return Response(status_code=403)
    content = await run_in_threadpool(render_order_pdf, record)
    safe_name = str(record.get("order_no") or order_id).replace("/", "-")
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{safe_name}.pdf"'},
    )


def pending_customer_order_file(token: str, user: dict[str, Any]) -> Path | None:
    name = Path(str(token or "")).name
    prefix = f"user-{int(user.get('id') or 0)}-"
    if not name or name != str(token or "") or not name.startswith(prefix):
        return None
    path = CUSTOMER_ORDER_PENDING_DIR / name
    return path if path.suffix.lower() in {".doc", ".docx", ".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".html", ".htm", ".pdf", ".png", ".jpg", ".jpeg", ".webp"} else None


def finalize_customer_order_file(token: str, user: dict[str, Any], order_no: str) -> str:
    source = pending_customer_order_file(token, user)
    if not source or not source.is_file():
        return ""
    target_dir = CUSTOMER_ORDERS_DIR / datetime.now(BEIJING_TZ).strftime("%Y/%m/%d") / f"user-{int(user.get('id') or 0)}"
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_order_no = safe_download_filename(order_no)[:80]
    target = target_dir / f"{safe_order_no}-{source.name}"
    os.replace(source, target)
    return target.relative_to(CUSTOMER_ORDERS_DIR).as_posix()


def cleanup_stale_customer_order_files() -> None:
    cutoff = datetime.now().timestamp() - 24 * 60 * 60
    for path in CUSTOMER_ORDER_PENDING_DIR.glob("*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


@app.post("/api/import-order")
async def import_order(request: Request):
    user, denied = require_page(request, {"sales"})
    if denied:
        return JSONResponse({"error": "未登录或无权限"}, status_code=401)
    if not valid_csrf(request.session, request.headers.get("x-csrf-token", "")):
        return JSONResponse({"error": "页面已过期，请刷新后重试"}, status_code=400)
    form = await request.form()
    upload = form.get("file")
    supplemental_prompt = str(form.get("supplemental_prompt", "")).strip()
    previous_token = str(form.get("previous_customer_file_token") or "").strip()
    if not isinstance(upload, UploadFile) or not upload.filename:
        return JSONResponse({"error": "请选择客单文件"}, status_code=400)
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in {".docx", ".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".html", ".htm", ".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
        return JSONResponse({"error": "仅支持 DOCX、Excel、CSV、TSV、HTML、PDF、PNG、JPG 或 WEBP"}, status_code=415)
    original_name = Path(str(upload.filename).replace("\\", "/")).name
    cleaned_stem = "".join(character if character.isalnum() or character in "-_." else "_" for character in Path(original_name).stem)
    cleaned_stem = cleaned_stem.strip("-_.")[:80] or "customer-order"
    await run_in_threadpool(cleanup_stale_customer_order_files)
    target = CUSTOMER_ORDER_PENDING_DIR / f"user-{int(user.get('id') or 0)}-{uuid4().hex}-{cleaned_stem}{suffix}"
    size = 0
    recognition_complete = False
    try:
        with target.open("wb") as output:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise OrderImportError("客单文件过大")
                output.write(chunk)
        api_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY", "")
        async with ai_slots:
            data = await run_in_threadpool(
                analyze_order_document,
                target,
                api_key,
                import_catalogs(),
                supplemental_prompt,
            )
        recognition_complete = True
        previous_path = pending_customer_order_file(previous_token, user)
        if previous_path and previous_path != target:
            previous_path.unlink(missing_ok=True)
        await run_in_threadpool(repo.audit, user, "order.ai_import", upload.filename, client_ip(request))
        return {"data": data, "customer_file_token": target.name}
    except OrderImportError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    finally:
        if not recognition_complete:
            target.unlink(missing_ok=True)




def workshop_department(name: str) -> dict[str, Any] | None:
    department = WORKSHOP_DEPARTMENTS.get(str(name or "").strip())
    if not department:
        return None
    return {
        "key": name,
        "name": department["name"],
        "employees": list(department.get("employees") or []),
        "piecework": bool(department.get("piecework")),
        "touch_keypad": bool(department.get("touch_keypad", department.get("piecework"))),
        "approval_requests": bool(department.get("approval_requests")),
        "quantity_only": bool(department.get("quantity_only")),
        "mold_fee": bool(department.get("mold_fee")),
        "unit_price_label": str(department.get("unit_price_label") or "\u52a0\u5de5\u5355\u4ef7"),
        "mold_fee_label": str(department.get("mold_fee_label") or "\u88c5\u6a21\u8d39"),
        "mold_fee_options": list(department.get("mold_fee_options") or []),
        "mold_fee_input": bool(department.get("mold_fee_input")),
        "mold_fee_default": str(department.get("mold_fee_default") or "0"),
        "mold_fee_mode": str(department.get("mold_fee_mode") or "add"),
        "tooling": bool(department.get("tooling")),
        "cutter": bool(department.get("cutter")),
        "notes": list(department.get("notes") or []),
        "note_text": bool(department.get("note_text")),
        "record_type": bool(department.get("record_type")),
        "record_type_rework_label": str(department.get("record_type_rework_label") or "\u91cd\u505a"),
        "fixed_operator": str(department.get("fixed_operator") or ""),
        "special_employee": str(department.get("special_employee") or ""),
        "mold": bool(department.get("mold")),
        "materials": list(department.get("materials") or []),
        "specs": list(department.get("specs") or []),
        "process_options": list(department.get("process_options") or []),
        "requires_password": str(name or "").strip() in WORKSHOP_PASSWORD_DEPARTMENTS,
    }


def workshop_department_password(name: str) -> str:
    department = WORKSHOP_DEPARTMENTS.get(str(name or "").strip()) or {}
    env_name = str(department.get("password_env") or "")
    return os.environ.get(env_name) or str(department.get("default_password") or "")


def workshop_unlocked(request: Request, department_key: str) -> bool:
    user = current_user(request)
    if user and user.get("role") == "admin":
        return True
    if str(department_key or "").strip() not in WORKSHOP_PASSWORD_DEPARTMENTS:
        return True
    return request.session.get(f"workshop:{department_key}:unlocked") is True


def build_order_workflow(
    workshop_records: list[dict[str, Any]],
    outsource_records: list[dict[str, Any]],
    order: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for index, record in enumerate(workshop_records):
        name = str(record.get("department_name") or "").strip()
        if name:
            events.append({"name": name, "at": record.get("reported_at") or "", "source": "workshop", "sequence": index})
    for index, record in enumerate(outsource_records):
        name = str(record.get("process_name") or "").strip()
        if name:
            events.append({"name": name, "at": record.get("outsource_date") or record.get("created_at") or "", "source": "outsource", "sequence": index})

    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in sorted(events, key=lambda item: (str(item.get("at") or ""), int(item.get("sequence") or 0))):
        if event["name"] in seen:
            continue
        seen.add(event["name"])
        steps.append({"name": event["name"], "done": True, "at": event["at"], "source": event["source"]})
    if order and int(order.get("shipped_status") or 0):
        steps.append({"name": "\u51fa\u8d27", "done": True, "at": order.get("shipped_at") or "", "source": "shipping"})
    if steps:
        steps[-1]["current"] = True
    return steps


@app.get("/workshop", response_class=HTMLResponse)
def workshop_home(request: Request):
    _, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    departments = [workshop_department(key) for key in WORKSHOP_DEPARTMENTS]
    return templates.TemplateResponse(
        request,
        "workshop.html",
        page_context(request, departments=[item for item in departments if item], error=""),
    )


@app.post("/workshop/{department_key}/unlock", response_class=HTMLResponse)
async def workshop_unlock(request: Request, department_key: str):
    _, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not department.get("requires_password"):
        return RedirectResponse(f"/workshop/{department_key}", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    if str(form.get("password") or "") != workshop_department_password(department_key):
        departments = [workshop_department(key) for key in WORKSHOP_DEPARTMENTS]
        return templates.TemplateResponse(
            request,
            "workshop.html",
            page_context(request, departments=[item for item in departments if item], error="\u90e8\u95e8\u5bc6\u7801\u9519\u8bef"),
            status_code=403,
        )
    request.session[f"workshop:{department_key}:unlocked"] = True
    return RedirectResponse(f"/workshop/{department_key}", status_code=303)


@app.get("/workshop/{department_key}", response_class=HTMLResponse)
def workshop_department_page(
    request: Request,
    department_key: str,
    q: str = "",
    page: int = 1,
    created: int = 0,
    shipped: int = 0,
    requested: int = 0,
    reported_from: str = "",
    reported_to: str = "",
    employee_name: str = "",
    date_range: str = "",
):
    _, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    date_range = str(date_range or "").strip()
    if department.get("piecework") and date_range in {"month", "week", "day"}:
        today = date.today()
        if date_range == "month":
            reported_from = today.replace(day=1).isoformat()
            reported_to = today.isoformat()
        elif date_range == "week":
            reported_from = (today - timedelta(days=today.weekday())).isoformat()
            reported_to = today.isoformat()
        else:
            reported_from = today.isoformat()
            reported_to = today.isoformat()
    return templates.TemplateResponse(
        request,
        "workshop_department.html",
        page_context(
            request,
            department=department,
            result=repo.workshop_records(q, department_key, page, reported_from=reported_from, reported_to=reported_to, employee_name=employee_name),
            q=q,
            reported_from=reported_from,
            reported_to=reported_to,
            employee_name=employee_name,
            date_range=date_range,
            created=max(0, created),
            shipped=max(0, shipped),
            requested=max(0, requested),
            error="",
        ),
    )


@app.get("/workshop/{department_key}/history")
def workshop_department_history(request: Request, department_key: str, order_no: str = ""):
    _, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return JSONResponse({"record": None}, status_code=403)
    record = repo.latest_workshop_record_for_order(department_key, order_no)
    return JSONResponse({"record": record})


@app.post("/workshop/{department_key}/records/{record_id}/delete")
async def workshop_record_delete(request: Request, department_key: str, record_id: int):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        if (department.get("tooling") or department.get("approval_requests")) and user.get("role") != "admin":
            return Response("\u8be5\u8bb0\u5f55\u53ea\u80fd\u63d0\u4ea4\u4fee\u6539\u6216\u5220\u9664\u7533\u8bf7", status_code=403)
        order_no = await run_in_threadpool(repo.delete_workshop_record, record_id, department_key)
    except ValueError as exc:
        return Response(str(exc), status_code=404)
    await run_in_threadpool(repo.audit, user, "workshop.delete", f"{department_key}:{order_no}", client_ip(request))
    return RedirectResponse(f"/workshop/{department_key}", status_code=303)


@app.api_route("/workshop/mold/records/{record_id}/edit", methods=["GET", "POST"], response_class=HTMLResponse)
async def mold_record_edit(request: Request, record_id: int):
    user, denied = require_page(request, {"workshop", "admin"})
    if denied:
        return denied
    if not workshop_unlocked(request, "mold"):
        return RedirectResponse("/workshop", status_code=303)
    rows = await run_in_threadpool(repo.workshop_record_rows, [record_id], "mold")
    if not rows:
        return Response("刻模记录不存在", status_code=404)
    record = rows[0]
    department = workshop_department("mold")
    error = ""
    if request.method == "POST":
        form = await request.form()
        if not valid_form_csrf(request, str(form.get("csrf") or "")):
            return Response(status_code=400)
        fields = {key: str(form.get(key) or "").strip() for key in ("material", "size_text", "spec")}
        record.update(fields)
        for key in ("quantity", "unit_price", "reason"):
            record[key] = str(form.get(key) or "").strip()
        try:
            if fields["material"] not in department["materials"] or fields["spec"] not in department["specs"]:
                raise ValueError("请选择有效的材质和规格")
            if len(fields["size_text"]) > 50:
                raise ValueError("尺寸不能超过 50 个字")
            if not re.fullmatch(r"[0-9]{1,18}", record["quantity"]) or int(record["quantity"]) <= 0:
                raise ValueError("数量必须为正整数")
            quantity = int(record["quantity"])
            if not re.fullmatch(r"[0-9]{1,15}(?:[.][0-9]+)?", record["unit_price"]):
                raise ValueError("请填写非负金额")
            amount = float(record["unit_price"])
            if user["role"] == "admin":
                await run_in_threadpool(repo.update_workshop_record_values, record_id, "mold", quantity,
                                        amount, record["mold_fee"], fields)
                await run_in_threadpool(repo.audit, user, "workshop.update", f"mold:{record_id}", client_ip(request))
                return RedirectResponse("/workshop/mold", status_code=303)
            request_id = await run_in_threadpool(repo.create_workshop_quantity_request, record_id, "mold",
                                                 user, quantity, amount, record["reason"], fields)
            await run_in_threadpool(repo.audit, user, "workshop.quantity_request", f"mold:{record_id}:{request_id}", client_ip(request))
            return RedirectResponse("/messages", status_code=303)
        except ValueError as exc:
            error = str(exc)
    return templates.TemplateResponse(request, "mold_record_edit.html",
        page_context(request, department=department, record=record, error=error), status_code=422 if error else 200)


@app.get("/workshop/{department_key}/records/{record_id}/edit-request", response_class=HTMLResponse)
def workshop_record_edit_request_page(request: Request, department_key: str, record_id: int):
    _, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department or not department.get("approval_requests"):
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    rows = repo.workshop_record_rows([record_id], department_key)
    if not rows:
        return Response("车间记录不存在", status_code=404)
    return templates.TemplateResponse(
        request,
        "workshop_record_edit.html",
        page_context(request, department=department, record=rows[0], error=""),
    )


@app.post("/workshop/{department_key}/records/{record_id}/edit-request", response_class=HTMLResponse)
async def workshop_record_edit_request(request: Request, department_key: str, record_id: int):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department or not department.get("approval_requests"):
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    values = {
        "quantity": form.get("quantity"),
        "unit_price": form.get("unit_price"),
        "mold_fee": form.get("mold_fee"),
        "note_text": form.get("note_text"),
        "record_type": form.get("record_type"),
    }
    try:
        request_id = await run_in_threadpool(
            repo.create_workshop_record_request,
            record_id,
            department_key,
            user,
            "update",
            str(form.get("reason") or "").strip(),
            values,
        )
        await run_in_threadpool(repo.audit, user, "workshop.update_request", f"{department_key}:{record_id}:{request_id}", client_ip(request))
    except ValueError as exc:
        rows = await run_in_threadpool(repo.workshop_record_rows, [record_id], department_key)
        record = {**(rows[0] if rows else {}), **values, "reason": str(form.get("reason") or "").strip()}
        return templates.TemplateResponse(
            request,
            "workshop_record_edit.html",
            page_context(request, department=department, record=record, error=str(exc)),
            status_code=422,
        )
    return RedirectResponse("/messages", status_code=303)


@app.post("/workshop/{department_key}/records/{record_id}/delete-request")
async def workshop_record_delete_request(request: Request, department_key: str, record_id: int):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department or not department.get("approval_requests"):
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        request_id = await run_in_threadpool(
            repo.create_workshop_record_request,
            record_id,
            department_key,
            user,
            "delete",
            str(form.get("reason") or "").strip(),
            None,
        )
        await run_in_threadpool(repo.audit, user, "workshop.delete_request", f"{department_key}:{record_id}:{request_id}", client_ip(request))
    except ValueError as exc:
        return templates.TemplateResponse(
            request, "error.html", page_context(request, status=400, message=str(exc)), status_code=400
        )
    return RedirectResponse("/messages", status_code=303)


@app.post("/workshop/{department_key}/records/{record_id}/update")
async def workshop_record_update(request: Request, department_key: str, record_id: int):
    user, denied = require_page(request, {"admin"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        order_no = await run_in_threadpool(
            repo.update_workshop_record_values,
            record_id,
            department_key,
            as_float(form.get("quantity"), 1.0),
            as_float(form.get("unit_price")),
            as_float(form.get("mold_fee")),
        )
        await run_in_threadpool(
            repo.audit,
            user,
            "workshop.update",
            f"{department_key}:{record_id}:{order_no}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=400, message=str(exc)),
            status_code=400,
        )
    return RedirectResponse(f"/workshop/{department_key}", status_code=303)

@app.post("/workshop/{department_key}/records/{record_id}/quantity-request")
@app.post("/workshop/{department_key}/records/{record_id}/quantity/request")
async def workshop_record_quantity_request(request: Request, department_key: str, record_id: int):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        request_id = await run_in_threadpool(
            repo.create_workshop_quantity_request,
            record_id,
            department_key,
            user,
            as_int(form.get("quantity"), 1),
            as_float(form.get("unit_price")),
            str(form.get("reason") or "").strip(),
        )
        await run_in_threadpool(
            repo.audit,
            user,
            "workshop.quantity_request",
            f"{department_key}:{record_id}:{request_id}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "error.html",
            page_context(request, status=400, message=str(exc)),
            status_code=400,
        )
    return RedirectResponse("/messages", status_code=303)


@app.post("/workshop/{department_key}/export")
async def workshop_department_export(request: Request, department_key: str):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    rows = await run_in_threadpool(repo.workshop_record_rows, await selected_workshop_record_ids(form, department_key), department_key)
    if not rows:
        return Response("请至少选择一条车间记录", status_code=400)
    if department.get("mold"):
        data = [[
            row.get("order_no") or "",
            row.get("material") or "",
            row.get("size_text") or "",
            row.get("spec") or "",
            row.get("quantity") or 1,
            row.get("unit_price") or 0,
            "重刻" if row.get("record_type") == "rework" else "正常",
            beijing_time(row.get("reported_at") or ""),
        ] for row in rows]
        headers = ["订单号", "材质", "尺寸", "规格", "数量", "金额", "订单类别", "录入时间"]
    elif department.get("cutter"):
        data = [[
            row.get("order_no") or "",
            row.get("size_text") or "",
            row.get("note_text") or "",
            row.get("quantity") or 1,
            row.get("unit_price") or 0,
            "\u91cd\u505a" if row.get("record_type") == "rework" else "\u6b63\u5e38",
            beijing_time(row.get("reported_at") or ""),
        ] for row in rows]
        headers = ["\u8ba2\u5355\u53f7", "\u5c3a\u5bf8", "\u5907\u6ce8", "\u6570\u91cf", "\u91d1\u989d", "\u8ba2\u5355\u7c7b\u522b", "\u5f55\u5165\u65f6\u95f4"]
    elif department.get("piecework"):
        if department_key == "painting":
            data = [[
                row.get("order_no") or "",
                row.get("product_name") or "",
                order_size_text(row),
                row.get("department_name") or "",
                row.get("operator_name") or "",
                row.get("quantity") or 1,
                row.get("reference_quantity") or 0,
                row.get("unit_price") or 0,
                row.get("mold_fee") or 0,
                float(row.get("unit_price") or 0) * float(row.get("mold_fee") or 0),
                row.get("amount") or 0,
                beijing_time(row.get("reported_at") or ""),
            ] for row in rows]
            headers = ["\u8ba2\u5355\u53f7", "\u4ea7\u54c1", "\u5c3a\u5bf8", "\u90e8\u95e8", "\u5458\u5de5", "\u6570\u91cf", "\u53c2\u8003\u6570\u91cf", "\u989c\u8272\u5355\u4ef7", "\u989c\u8272\u6570\u91cf", "\u5355\u4ef7", "\u91d1\u989d", "\u62a5\u5230\u65f6\u95f4"]
        elif department_key == "uv":
            data = [[
                row.get("order_no") or "",
                row.get("product_name") or "",
                row.get("department_name") or "",
                row.get("note_text") or "",
                row.get("quantity") or 1,
                row.get("reference_quantity") or 0,
                row.get("unit_price") or 0,
                row.get("mold_fee") or 0,
                row.get("amount") or 0,
                "\u8fd4\u5de5" if row.get("record_type") == "rework" else "\u6b63\u5e38",
                beijing_time(row.get("reported_at") or ""),
            ] for row in rows]
            headers = ["\u8ba2\u5355\u53f7", "\u4ea7\u54c1", "\u90e8\u95e8", "\u5907\u6ce8", "\u6570\u91cf", "\u53c2\u8003\u6570\u91cf", "\u5355\u4ef7", "\u7248\u8d39", "\u91d1\u989d", "\u8ba2\u5355\u7c7b\u522b", "\u62a5\u5230\u65f6\u95f4"]
            headers.append("\u5458\u5de5")
            for values, row in zip(data, rows):
                values.append(row.get("operator_name") or "")
        elif department.get("mold_fee"):
            data = [[
                row.get("order_no") or "",
                row.get("product_name") or "",
                *([order_size_text(row)] if department_key in {"press", "diecast", "painting", "polishing"} else []),
                row.get("department_name") or "",
                row.get("operator_name") or "",
                *([row.get("note_text") or ""] if department_key == "polishing" else []),
                row.get("quantity") or 1,
                row.get("reference_quantity") or 0,
                row.get("unit_price") or 0,
                row.get("mold_fee") or 0,
                row.get("amount") or 0,
                beijing_time(row.get("reported_at") or ""),
            ] for row in rows]
            headers = ["\u8ba2\u5355\u53f7", "\u4ea7\u54c1", *(["\u5c3a\u5bf8"] if department_key in {"press", "diecast", "painting", "polishing"} else []), "\u90e8\u95e8", "\u5458\u5de5", *(["\u5907\u6ce8"] if department_key == "polishing" else []), "\u6570\u91cf", "\u53c2\u8003\u6570\u91cf", "\u5355\u4ef7", department.get("mold_fee_label") or "\u88c5\u6a21\u8d39", "\u91d1\u989d", "\u62a5\u5230\u65f6\u95f4"]
        else:
            data = [[
                row.get("order_no") or "",
                row.get("product_name") or "",
                *([order_size_text(row)] if department_key in {"press", "diecast", "painting", "polishing"} else []),
                row.get("department_name") or "",
                row.get("operator_name") or "",
                *([row.get("note_text") or ""] if department_key == "polishing" else []),
                row.get("quantity") or 1,
                row.get("reference_quantity") or 0,
                row.get("unit_price") or 0,
                row.get("amount") or 0,
                beijing_time(row.get("reported_at") or ""),
            ] for row in rows]
            headers = ["\u8ba2\u5355\u53f7", "\u4ea7\u54c1", *(["\u5c3a\u5bf8"] if department_key in {"press", "diecast", "painting", "polishing"} else []), "\u90e8\u95e8", "\u5458\u5de5", *(["\u5907\u6ce8"] if department_key == "polishing" else []), "\u6570\u91cf", "\u53c2\u8003\u6570\u91cf", "\u5355\u4ef7", "\u91d1\u989d", "\u62a5\u5230\u65f6\u95f4"]
    elif department.get("quantity_only"):
        data = [[
            row.get("order_no") or "",
            row.get("product_name") or "",
            row.get("department_name") or "",
            row.get("quantity") or 1,
            beijing_time(row.get("reported_at") or ""),
        ] for row in rows]
        headers = ["\u8ba2\u5355\u53f7", "\u4ea7\u54c1", "\u90e8\u95e8", "\u6570\u91cf", "\u62a5\u5230\u65f6\u95f4"]
    else:
        data = [[
            row.get("order_no") or "",
            row.get("product_name") or "",
            row.get("department_name") or "",
            row.get("quantity") or 1,
            row.get("unit_price") or 0,
            beijing_time(row.get("reported_at") or ""),
        ] for row in rows]
        headers = ["\u8ba2\u5355\u53f7", "\u4ea7\u54c1", "\u90e8\u95e8", "\u6570\u91cf", "\u5355\u4ef7", "\u62a5\u5230\u65f6\u95f4"]
    if department.get("process_options"):
        headers = ["\u5de5\u827a" if header == "\u5458\u5de5" else header for header in headers]
    await run_in_threadpool(
        repo.audit, user, "workshop.export", f"{department_key}:{len(rows)}", client_ip(request)
    )
    return await run_in_threadpool(
        export_with_images,
        department["name"],
        headers,
        data,
        rows,
        f"workshop_{department_key}",
    )


@app.post("/workshop/{department_key}/ship", response_class=HTMLResponse)
async def workshop_department_ship(request: Request, department_key: str):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    order_nos = [str(item or "").strip() for item in form.getlist("order_no")]
    try:
        shipped_nos = await run_in_threadpool(repo.ship_workshop_orders, department_key, order_nos)
        await run_in_threadpool(repo.audit, user, "workshop.ship", f"{department_key}:{len(shipped_nos)}", client_ip(request))
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "workshop_department.html",
            page_context(
                request,
                department=department,
                result=repo.workshop_records("", department_key, 1),
                q="",
                created=0,
                shipped=0,
                error=str(exc),
            ),
            status_code=422,
        )
    return RedirectResponse(f"/workshop/{department_key}?shipped={len(shipped_nos)}", status_code=303)


@app.post("/workshop/{department_key}", response_class=HTMLResponse)
async def workshop_department_submit(request: Request, department_key: str):
    user, denied = require_page(request, {"workshop"})
    if denied:
        return denied
    department = workshop_department(department_key)
    if not department:
        return Response(status_code=404)
    if not workshop_unlocked(request, department_key):
        return RedirectResponse("/workshop", status_code=303)
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    employee_names = form.getlist("employee_name")
    if not employee_names and form.get("employee_name") is not None:
        employee_names = [str(form.get("employee_name") or "")]
    materials = form.getlist("material")
    size_texts = form.getlist("size_text")
    specs = form.getlist("spec")
    note_texts = form.getlist("note_text")
    record_types = form.getlist("record_type")
    mold_fees = form.getlist("mold_fee")
    unit_prices = form.getlist("unit_price")
    quantities = form.getlist("quantity")
    rows = []
    for index, order_no in enumerate(form.getlist("order_no")):
        rows.append({
            "order_no": order_no,
            "unit_price": unit_prices[index] if index < len(unit_prices) else "0",
            "quantity": quantities[index] if index < len(quantities) else "1",
            "mold_fee": mold_fees[index] if index < len(mold_fees) else "0",
            "employee_name": employee_names[index] if index < len(employee_names) else "",
            "material": materials[index] if index < len(materials) else "",
            "size_text": size_texts[index] if index < len(size_texts) else "",
            "spec": specs[index] if index < len(specs) else "",
            "note_text": note_texts[index] if index < len(note_texts) else "",
            "record_type": record_types[index] if index < len(record_types) else "normal",
        })
    try:
        created_ids = await run_in_threadpool(
            repo.create_workshop_records,
            department_key,
            department["name"],
            rows,
            user,
        )
        await run_in_threadpool(repo.audit, user, "workshop.report", f"{department_key}:{len(created_ids)}", client_ip(request))
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "workshop_department.html",
            page_context(
                request,
                department=department,
                result=repo.workshop_records("", department_key, 1),
                q="",
                created=0,
                shipped=0,
                error=str(exc),
            ),
            status_code=422,
        )
    return RedirectResponse(f"/workshop/{department_key}?created={len(created_ids)}", status_code=303)


@app.get("/finance", response_class=HTMLResponse)
def finance(request: Request):
    _, denied = require_page(request, {"finance"})
    if denied:
        return denied
    return RedirectResponse("/finance/receivables", status_code=303)


@app.get("/finance/receivables", response_class=HTMLResponse)
def finance_receivables(
    request: Request,
    receivable_q: str = "",
    receivable_q2: str = "",
    receivable_date_from: str = "",
    receivable_date_to: str = "",
    receivable_paid_status: str = "",
    receivable_shipped_status: str = "",
    receivable_order_nos: str = "",
    imported_count: int = 0,
    import_error: str = "",
    receivable_page: int = 1,
):
    _, denied = require_page(request, {"finance"})
    if denied:
        return denied
    imported_order_nos = receivable_order_numbers(receivable_order_nos)
    receivables = repo.finance_orders(
        receivable_q, receivable_q2, receivable_date_from, receivable_date_to,
        receivable_paid_status, receivable_shipped_status, receivable_page, 40,
        imported_order_nos,
    )
    return templates.TemplateResponse(
        request,
        "finance.html",
        page_context(
            request,
            active_finance_page="receivables",
            receivables=receivables,
            payables=None,
            factories=[],
            receivable_q=receivable_q,
            receivable_q2=receivable_q2,
            receivable_date_from=receivable_date_from,
            receivable_date_to=receivable_date_to,
            receivable_paid_status=receivable_paid_status,
            receivable_shipped_status=receivable_shipped_status,
            receivable_order_nos=packed_receivable_order_numbers(imported_order_nos),
            imported_count=max(imported_count, len(imported_order_nos)),
            import_error=import_error,
            payable_q="",
            payable_factory="",
            payable_date_from="",
            payable_date_to="",
        ),
    )


@app.post("/finance/receivables/import")
async def finance_receivables_import(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    upload = form.get("file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        params = urlencode({"import_error": "请选择 Excel 文件"})
        return RedirectResponse(f"/finance/receivables?{params}", status_code=303)

    content = bytearray()
    try:
        while chunk := await upload.read(1024 * 1024):
            content.extend(chunk)
            if len(content) > MAX_UPLOAD_BYTES:
                raise ValueError("Excel 文件过大")
        order_nos = await run_in_threadpool(
            receivable_order_numbers_from_excel,
            bytes(content),
            upload.filename,
        )
    except ValueError as exc:
        params = urlencode({"import_error": str(exc)})
        return RedirectResponse(f"/finance/receivables?{params}", status_code=303)
    finally:
        await upload.close()

    await run_in_threadpool(
        repo.audit,
        user,
        "finance.receivables.import",
        f"{upload.filename}:{len(order_nos)}",
        client_ip(request),
    )
    params = urlencode({
        "receivable_order_nos": packed_receivable_order_numbers(order_nos),
        "imported_count": len(order_nos),
    })
    return RedirectResponse(f"/finance/receivables?{params}", status_code=303)


@app.get("/finance/payables", response_class=HTMLResponse)
def finance_payables(
    request: Request,
    payable_q: str = "",
    payable_factory: str = "",
    payable_date_from: str = "",
    payable_date_to: str = "",
    payable_page: int = 1,
):
    user, denied = require_page(request, {"finance", "outsource"})
    if denied:
        return denied
    payables = repo.finance_outsource_records(
        payable_q, payable_factory, payable_date_from, payable_date_to, payable_page
    )
    return templates.TemplateResponse(
        request,
        "finance.html",
        page_context(
            request,
            active_finance_page="payables",
            receivables=None,
            payables=payables,
            factories=repo.finance_factory_names(),
            receivable_q="",
            receivable_q2="",
            receivable_date_from="",
            receivable_date_to="",
            receivable_paid_status="",
            receivable_shipped_status="",
            payable_q=payable_q,
            payable_factory=payable_factory,
            payable_date_from=payable_date_from,
            payable_date_to=payable_date_to,
            can_update_payables=user["role"] in {"admin", "finance"},
        ),
    )


@app.get("/finance/workshop-reports", response_class=HTMLResponse)
def finance_workshop_reports(
    request: Request,
    department_key: str = "",
    employee_name: str = "",
    reported_from: str = "",
    reported_to: str = "",
    report_page: int = 1,
):
    _, denied = require_page(request, {"finance"})
    if denied:
        return denied
    department_key = str(department_key or "").strip()
    valid_departments = {item["key"] for item in workshop_report_departments()}
    if department_key not in valid_departments:
        department_key = ""
    employee_options = workshop_report_employee_options(department_key)
    if employee_name not in employee_options:
        employee_name = ""
    if not reported_from and not reported_to:
        reported_from = date.today().isoformat()
        reported_to = date.today().isoformat()
    result = repo.workshop_records(
        "", department_key, report_page, reported_from=reported_from, reported_to=reported_to, employee_name=employee_name
    )
    return templates.TemplateResponse(
        request,
        "finance.html",
        page_context(
            request,
            active_finance_page="workshop_reports",
            receivables=None,
            payables=None,
            factories=[],
            report=result,
            report_departments=workshop_report_departments(),
            report_employee_options=employee_options,
            report_column_labels=workshop_report_column_labels(department_key),
            report_default_columns=workshop_report_default_columns(department_key),
            department_key=department_key,
            employee_name=employee_name,
            reported_from=reported_from,
            reported_to=reported_to,
            receivable_q="",
            receivable_q2="",
            receivable_date_from="",
            receivable_date_to="",
            receivable_paid_status="",
            receivable_shipped_status="",
            payable_q="",
            payable_factory="",
            payable_date_from="",
            payable_date_to="",
        ),
    )


@app.post("/finance/workshop-reports/export")
async def finance_workshop_reports_export(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    department_key = str(form.get("department_key") or "").strip()
    valid_departments = {item["key"] for item in workshop_report_departments()}
    if department_key not in valid_departments:
        department_key = ""
    reported_from = str(form.get("reported_from") or "").strip()
    reported_to = str(form.get("reported_to") or "").strip()
    if not reported_from and not reported_to:
        today = date.today().isoformat()
        reported_from = today
        reported_to = today
    employee_name = str(form.get("employee_name") or "").strip()
    if employee_name not in workshop_report_employee_options(department_key):
        employee_name = ""
    matched = await run_in_threadpool(
        repo.workshop_records,
        "",
        department_key,
        1,
        BULK_MATCHING_LIMIT,
        reported_from,
        reported_to,
        employee_name,
    )
    ids = [int(row["id"]) for row in matched["rows"]]
    rows = await run_in_threadpool(repo.workshop_record_rows, ids, department_key)
    if employee_name:
        rows = [row for row in rows if str(row.get("operator_name") or "") == employee_name]
    if not rows:
        return Response("\u8bf7\u5148\u67e5\u8be2\u5230\u9700\u8981\u5bfc\u51fa\u7684\u8f66\u95f4\u8bb0\u5f55", status_code=400)
    column_labels = workshop_report_column_labels(department_key)
    columns = selected_workshop_report_columns(form, department_key)
    headers, data, include_image = workshop_report_export_payload(rows, columns, column_labels)
    department_name = workshop_report_department_name(department_key)
    employee_label = employee_name or "\\u5168\\u90e8\\u5458\\u5de5"
    filename_base = f"{department_name}{employee_label}"
    await run_in_threadpool(
        repo.audit, user, "finance.workshop_reports.export", f"{department_key or 'all'}:{employee_name or 'all'}:{len(rows)}", client_ip(request)
    )
    return await run_in_threadpool(
        excel_response_with_filename,
        "\u8f66\u95f4\u62a5\u8868",
        headers,
        data,
        rows,
        filename_base,
        include_image,
    )

@app.post("/finance/receivables/status")
async def finance_receivables_status(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    ids = await selected_receivable_ids(form)
    paid = form.get("paid") == "1"
    changed = await run_in_threadpool(repo.set_order_paid_many, ids, paid)
    await run_in_threadpool(
        repo.audit, user, "finance.receivables.status",
        f"{changed}:{int(paid)}", client_ip(request),
    )
    return RedirectResponse("/finance/receivables", status_code=303)


@app.post("/finance/receivables/invoice")
async def finance_receivables_invoice(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    ids = await selected_receivable_ids(form)
    invoiced = form.get("invoiced") == "1"
    changed = await run_in_threadpool(repo.set_order_invoice_many, ids, invoiced)
    await run_in_threadpool(
        repo.audit, user, "finance.receivables.invoice",
        f"{changed}:{int(invoiced)}", client_ip(request),
    )
    return RedirectResponse("/finance/receivables", status_code=303)


@app.post("/finance/payables/status")
async def finance_payables_status(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    ids = await selected_payable_ids(form)
    paid = form.get("paid") == "1"
    changed = await run_in_threadpool(repo.set_outsource_paid_many, ids, paid)
    await run_in_threadpool(
        repo.audit, user, "finance.payables.status",
        f"{changed}:{int(paid)}", client_ip(request),
    )
    return RedirectResponse("/finance/payables", status_code=303)


@app.post("/finance/receivables/export")
async def finance_receivables_export(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    rows = await run_in_threadpool(repo.finance_order_rows, await selected_receivable_ids(form))
    if not rows:
        return Response("请至少选择一条收款记录", status_code=400)
    data = [[
        row["order_no"], row.get("customer_name") or "", row.get("bi_no") or "",
        row.get("production_no") or "", row.get("product_name") or "",
        format_receivable_export_quantity(row),
        row.get("quantity_unit") or "", format_receivable_export_unit_price(row),
        row.get("extra_fee") or 0, row.get("amount") or 0,
        row.get("shipped_at") or "", "\u5df2\u51fa\u8d27" if row.get("shipped_status") else "\u5f85\u51fa\u8d27", "\u5df2\u6536\u6b3e" if row.get("paid_status") else "\u672a\u6536\u6b3e",
    ] for row in rows]
    await run_in_threadpool(
        repo.audit, user, "finance.receivables.export", str(len(rows)), client_ip(request)
    )
    return await run_in_threadpool(
        excel_response,
        "客户收款",
        ["订单号", "客户名称", "PO号", "生产制号", "产品", "数量", "单位", "单价", "附加费", "应收金额", "订单日期", "收款状态"],
        data,
        "receivables",
    )


@app.post("/finance/receivables/pdf")
async def finance_receivables_pdf(request: Request):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    ids = await selected_receivable_ids(form)
    rows = await run_in_threadpool(repo.order_pdf_rows, ids)
    if not rows:
        return Response("Please select at least one order", status_code=400)
    content = await run_in_threadpool(merge_order_pdfs, rows)
    await run_in_threadpool(
        repo.audit, user, "finance.receivables.pdf", str(len(rows)), client_ip(request)
    )
    filename = f"orders_{date.today().strftime('%Y%m%d')}.pdf"
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/finance/payables/export")
async def finance_payables_export(request: Request):
    user, denied = require_page(request, {"finance", "outsource"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    rows = await run_in_threadpool(repo.finance_outsource_rows, await selected_payable_ids(form))
    if not rows:
        return Response("请至少选择一条付款记录", status_code=400)
    data = [[
        row["order_no"], row.get("product_name") or "", row.get("process_name") or "",
        row.get("factory_name") or "", row.get("product_quantity") or 0,
        row.get("spare_quantity") or 0, row.get("quantity") or 0,
        row.get("unit_price") or 0, row.get("processing_fee") or 0,
        row.get("length_mm") or 0, row.get("width_mm") or 0, row.get("thickness_mm") or 0,
        row.get("density") or 0, row.get("weight") or 0,
        row.get("material_unit_price") or 0, row.get("color_count"),
        row.get("plate_fee") or 0, row.get("mold_fee") or 0, row.get("amount"),
        row.get("outsource_date") or "", "已付款" if row.get("paid_status") else "未付款",
        row.get("remark") or "",
    ] for row in rows]
    await run_in_threadpool(
        repo.audit, user, "finance.payables.export", str(len(rows)), client_ip(request)
    )
    return await run_in_threadpool(
        excel_response,
        "加工厂付款",
        ["订单号", "产品", "工艺", "加工厂", "产品数量", "备品数量", "合计数量", "加工单价",
         "加工费", "长mm", "宽mm", "厚mm", "密度", "重量", "材料单价", "颜色数量",
         "版费", "模具费/开水口", "金额", "外发日期", "付款状态", "备注"],
        data,
        "payables",
    )


@app.post("/finance/{order_id}/paid")
async def finance_paid(request: Request, order_id: int):
    user, denied = require_page(request, {"finance"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    paid = form.get("paid") == "1"
    await run_in_threadpool(repo.set_order_paid, order_id, paid)
    await run_in_threadpool(repo.audit, user, "finance.paid", f"{order_id}:{int(paid)}", client_ip(request))
    return RedirectResponse("/finance/receivables", status_code=303)

@app.get("/outsource", response_class=HTMLResponse)
def outsource(request: Request, q: str = "", page: int = 1, created: int = 0, received: int = 0):
    _, denied = require_page(request, {"outsource"})
    if denied:
        return denied
    return templates.TemplateResponse(
        request, "outsource.html",
        page_context(
            request,
            result=repo.outsource_records(q, page),
            q=q,
            orders=repo.lookup_orders(),
            processes=repo.processes(),
            factories=repo.factories(),
            today=date.today().isoformat(),
            error="",
            created=max(0, created),
            received=max(0, received),
        ),
    )


@app.get("/outsource/history")
def outsource_history(request: Request, order_no: str = "", process_name: str = ""):
    _, denied = require_page(request, {"outsource"})
    if denied:
        return denied
    record = repo.latest_outsource_for_order_process(order_no, process_name)
    return JSONResponse({"record": record})


@app.get("/outsource/order-lookup")
async def outsource_order_lookup(request: Request, order_no: str = ""):
    _, denied = require_page(request, {"outsource"})
    if denied:
        return JSONResponse({"error": "\u672a\u767b\u5f55\u6216\u65e0\u6743\u9650"}, status_code=401)
    order = await run_in_threadpool(repo.lookup_order, order_no)
    return JSONResponse({"order": order})


@app.get("/outsource/unreceived-factories")
async def outsource_unreceived_factories(request: Request, order_no: str = ""):
    _, denied = require_page(request, {"outsource"})
    if denied:
        return JSONResponse({"error": "\u672a\u767b\u5f55\u6216\u65e0\u6743\u9650"}, status_code=401)
    factories = await run_in_threadpool(repo.unreceived_outsource_factories, order_no)
    return JSONResponse({"factories": factories})


@app.get("/outsource/receipt", response_class=HTMLResponse)
def outsource_receipt(request: Request, ids: str = ""):
    _, denied = require_page(request, {"outsource"})
    if denied:
        return denied
    record_ids = [as_int(item) for item in str(ids or "").split(",") if item.strip()]
    receipt = repo.outsource_receipt(record_ids)
    if not receipt:
        return Response("receipt not found", status_code=404)
    return templates.TemplateResponse(
        request,
        "outsource_receipt.html",
        page_context(request, receipt=receipt),
    )


@app.get("/outsource/{record_id}/edit", response_class=HTMLResponse)
def edit_outsource_page(request: Request, record_id: int):
    _, denied = require_page(request, {"admin", "outsource"})
    if denied:
        return denied
    record = repo.get_outsource_record(record_id)
    if not record:
        return Response(status_code=404)
    return templates.TemplateResponse(
        request, "outsource_edit.html",
        page_context(
            request, record=record, processes=repo.processes(), factories=repo.factories(), error=""
        ),
    )


@app.post("/outsource/{record_id}/edit", response_class=HTMLResponse)
async def edit_outsource(request: Request, record_id: int):
    user, denied = require_page(request, {"admin", "outsource"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    record = repo.get_outsource_record(record_id)
    if not record:
        return Response(status_code=404)
    try:
        payload = outsource_edit_payload(form)
        valid_factories = {
            str(row.get("factory_name") or "").strip()
            for row in repo.factories(payload["process_name"])
        }
        if payload["factory_name"] not in valid_factories:
            raise ValueError("所选加工厂不属于当前工序")
        if not await run_in_threadpool(repo.update_outsource_record, record_id, payload):
            return Response(status_code=404)
        await run_in_threadpool(repo.audit, user, "outsource.update", str(record_id), client_ip(request))
    except ValueError as exc:
        return templates.TemplateResponse(
            request, "outsource_edit.html",
            page_context(
                request, record=record, processes=repo.processes(), factories=repo.factories(), error=str(exc)
            ),
            status_code=422,
        )
    return RedirectResponse("/outsource", status_code=303)


@app.post("/outsource/{record_id}/delete")
async def delete_outsource(request: Request, record_id: int):
    user, denied = require_page(request, {"admin", "outsource"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    try:
        order_no = await run_in_threadpool(repo.delete_outsource_record, record_id)
    except ValueError as exc:
        return Response(str(exc), status_code=404)
    await run_in_threadpool(repo.audit, user, "outsource.delete", order_no, client_ip(request))
    return RedirectResponse("/outsource", status_code=303)


@app.post("/outsource/receive", response_class=HTMLResponse)
async def receive_outsource(request: Request):
    user, denied = require_page(request, {"outsource"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)
    order_nos = form.getlist("receive_order_no")
    factory_names = form.getlist("receive_factory_name")
    receive_rows = [
        {
            "order_no": order_no,
            "factory_name": factory_names[index] if index < len(factory_names) else "",
        }
        for index, order_no in enumerate(order_nos)
    ]
    received_date = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        received_nos = await run_in_threadpool(repo.receive_outsource_orders, receive_rows, received_date)
        await run_in_threadpool(
            repo.audit,
            user,
            "outsource.receive",
            f"{received_date}:{len(received_nos)}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "outsource.html",
            page_context(
                request,
                result=repo.outsource_records(),
                q="",
                orders=repo.lookup_orders(),
                processes=repo.processes(),
                factories=repo.factories(),
                today=received_date,
                error=str(exc),
                created=0,
                received=0,
            ),
            status_code=422,
        )
    return RedirectResponse(f"/outsource?received={len(received_nos)}", status_code=303)


@app.post("/outsource")
async def create_outsource(request: Request):
    user, denied = require_page(request, {"outsource"})
    if denied:
        return denied
    form = await request.form()
    if not valid_form_csrf(request, str(form.get("csrf") or "")):
        return Response(status_code=400)

    process_name = str(form.get("process_name") or "").strip()
    factory_name = str(form.get("factory_name") or "").strip()
    outsource_date = str(form.get("outsource_date") or date.today().isoformat()).strip()
    order_nos = form.getlist("order_no")
    product_quantities = form.getlist("product_quantity")
    spare_quantities = form.getlist("spare_quantity")
    unit_prices = form.getlist("unit_price")
    processing_fees = form.getlist("processing_fee")
    lengths = form.getlist("length_mm")
    widths = form.getlist("width_mm")
    thicknesses = form.getlist("thickness_mm")
    densities = form.getlist("density")
    weights = form.getlist("weight")
    color_counts = form.getlist("color_count")
    plate_fees = form.getlist("plate_fee")
    mold_fees = form.getlist("mold_fee")
    manual_amounts = form.getlist("manual_amount")
    flag_types = form.getlist("flag_type")
    remarks = form.getlist("remark")

    def item(values: list[Any], index: int, default: Any = "") -> Any:
        return values[index] if index < len(values) else default

    rows: list[dict[str, Any]] = []
    for index, raw_order_no in enumerate(order_nos):
        order_no = str(raw_order_no or "").strip()
        if not order_no:
            continue
        flag_type = str(item(flag_types, index))
        manual_amount = str(item(manual_amounts, index)).strip()
        rows.append({
            "order_no": order_no,
            "product_quantity": as_float(item(product_quantities, index)),
            "spare_quantity": as_float(item(spare_quantities, index)),
            "unit_price": as_float(item(unit_prices, index)),
            "processing_fee": as_float(item(processing_fees, index)),
            "length_mm": as_float(item(lengths, index)),
            "width_mm": as_float(item(widths, index)),
            "thickness_mm": as_float(item(thicknesses, index)),
            "density": as_float(item(densities, index), 0.00785),
            "weight": as_float(item(weights, index), 0.0055),
            "color_count": str(item(color_counts, index)).strip(),
            "plate_fee": as_float(item(plate_fees, index)),
            "mold_fee": as_float(item(mold_fees, index)),
            "manual_amount": as_float(manual_amount) if manual_amount else None,
            "remark": str(item(remarks, index)).strip(),
            "remake_flag": int(flag_type == "remake"),
            "replenishment_flag": int(flag_type == "replenishment"),
        })

    shared = {
        "process_name": process_name,
        "factory_name": factory_name,
        "outsource_date": outsource_date,
        "length_mm": 0,
        "width_mm": 0,
        "thickness_mm": 0,
        "density": 0.00785,
        "weight": 0.0055,
        "material_unit_price": 0,
        "color_count": None,
        "plate_fee": 0,
        "mold_fee": 0,
        "paid_status": 0,
    }
    try:
        if not process_name or not factory_name:
            raise ValueError("工序和加工厂不能为空")
        factory_rows = await run_in_threadpool(repo.factories, process_name)
        valid_factories = {str(row.get("factory_name") or "").strip() for row in factory_rows}
        if factory_name not in valid_factories:
            raise ValueError("所选加工厂不属于当前工序，请重新选择")
        record_ids = await run_in_threadpool(repo.create_outsource_batch, shared, rows)
        await run_in_threadpool(
            repo.audit,
            user,
            "outsource.batch_create",
            f"{factory_name}:{len(record_ids)}",
            client_ip(request),
        )
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "outsource.html",
            page_context(
                request,
                result=repo.outsource_records(),
                q="",
                orders=repo.lookup_orders(),
                processes=repo.processes(),
                factories=repo.factories(),
                today=outsource_date or date.today().isoformat(),
                error=str(exc),
                created=0,
            ),
            status_code=422,
        )
    return RedirectResponse(f"/outsource/receipt?ids={','.join(str(record_id) for record_id in record_ids)}", status_code=303)



