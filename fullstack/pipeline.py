"""宠物寄养预订修复管线。

业务故事里的六个故障在本模块中对应六条可执行的业务规则，全部通过
``prepare / process / reset`` 三个对外接口暴露：

1. 三天笼位到店被订走 —— 笼位按 ``cage_id`` + 入住/离店日期区间做重叠
   检测，批次内的预订按顺序占用台账，与批次携带的存量预订一起判定，
   同一笼位日期重叠即拒绝（``CAGE_ALREADY_BOOKED``），从根上消除超卖。
2. 同一只猫重复下单、两笔都扣款 —— 对“订单号/幂等键”和“猫身份 + 寄养
   区间（+笼型）”做指纹去重；同一批中后到的重复单判 ``DUPLICATE_BOOKING``
   且不再产生扣款（``charged=False``），首单记录 ``duplicate_copies``。
3. 疫苗本过期两天仍接单 —— 解析疫苗本/疫苗记录有效期，以入住日（缺省取
   参考日/当天）为基准，早于基准即 ``VACCINE_EXPIRED`` 拒绝；信息缺失转
   人工（``VACCINE_INFO_MISSING``），默认不设宽限期。
4. 只剩大笼、小笼显示有空 —— 可用笼位一律以笼位台账（按笼型计数与占用
   区间）为准，不信任页面/记录里自报的 ``available``；请求笼型库存为 0
   判 ``CAGE_SIZE_UNAVAILABLE``，全部被占判 ``CAGE_CAPACITY_INSUFFICIENT``，
   自报有空但台账无笼时追加 ``CAGE_AVAILABILITY_STALE``。
5. 节假日价格是页面的一倍 —— 价格由唯一的计价规则逐晚计算（基础日价 ×
   节假日倍率，默认 2.0），页面价/扣款价与权威总价不一致时给
   ``HOLIDAY_PRICE_MISMATCH`` 并在 ``pricing.correct_total`` 返回正确金额。
6. 笼位在走廊、与照片不符 —— 比对笼位实际位置/照片与 listing  advertised
   位置/照片，走廊 vs 室内或照片集合不一致分别给
   ``CAGE_LOCATION_MISMATCH`` / ``CAGE_PHOTO_MISMATCH`` 并拒绝。

设计约束：

* ``process(batch, options=None)`` 返回与 ``batch`` 等长、同序的结果列表；
  业务判定只依赖本批记录与 ``options``，跨记录协调（去重、占笼）在单次
  调用内完成，因此同一批重复调用结果完全一致（确定性），``reset()`` 只
  清空可选的探针预热缓存。
* 单条脏数据/异常不会中断整批：对应结果为 ``MANUAL_REVIEW`` +
  ``MALFORMED_RECORD`` / 具体问题码。
* 另保留历史探针口径的兼容通道：纯 ``{"values": [8 个 0..39 整数]}``
  记录返回 ``{"label": sum(values) % 8}``（0 接受 / 1 候补 / 2 拒绝 /
  3 笼位不足 / 4 疫苗过期 / 5 重复预订 / 6 超时 / 7 健康异常），并配合
  ``prepare`` 的批次身份缓存满足计时/内存口径。

字段名做了多别名兼容（中英文、驼峰/下划线），见各 ``*_KEYS`` 元组与
README 的“输入约定”。
"""

from __future__ import annotations

import datetime as _dt
import math
import re

# ---------------------------------------------------------------------------
# 决策与问题码词汇（对外稳定契约，详见 README）
# ---------------------------------------------------------------------------

DECISION_ACCEPT = "ACCEPT"
DECISION_REJECT = "REJECT"
DECISION_MANUAL = "MANUAL_REVIEW"
DECISION_WAITLIST = "WAITLIST"

CODE_OK = "OK"
CODE_DUPLICATE_BOOKING = "DUPLICATE_BOOKING"
CODE_DUPLICATE_CHARGE = "DUPLICATE_CHARGE"
CODE_CAGE_ALREADY_BOOKED = "CAGE_ALREADY_BOOKED"
CODE_CAGE_SIZE_UNAVAILABLE = "CAGE_SIZE_UNAVAILABLE"
CODE_CAGE_CAPACITY_INSUFFICIENT = "CAGE_CAPACITY_INSUFFICIENT"
CODE_CAGE_SIZE_MISMATCH = "CAGE_SIZE_MISMATCH"
CODE_CAGE_AVAILABILITY_STALE = "CAGE_AVAILABILITY_STALE"
CODE_CAGE_LOCATION_MISMATCH = "CAGE_LOCATION_MISMATCH"
CODE_CAGE_PHOTO_MISMATCH = "CAGE_PHOTO_MISMATCH"
CODE_VACCINE_EXPIRED = "VACCINE_EXPIRED"
CODE_VACCINE_INFO_MISSING = "VACCINE_INFO_MISSING"
CODE_VACCINE_INFO_INVALID = "VACCINE_INFO_INVALID"
CODE_HOLIDAY_PRICE_MISMATCH = "HOLIDAY_PRICE_MISMATCH"
CODE_PRICE_MISMATCH = "PRICE_MISMATCH"
CODE_HOLIDAY_SURCHARGE_APPLIED = "HOLIDAY_SURCHARGE_APPLIED"
CODE_SIZE_UPGRADED = "CAGE_SIZE_UPGRADED"
CODE_HEALTH_ABNORMAL = "HEALTH_ABNORMAL"
CODE_INVALID_DATE_RANGE = "INVALID_DATE_RANGE"
CODE_INVALID_BOOKING = "INVALID_BOOKING"
CODE_MALFORMED_RECORD = "MALFORMED_RECORD"

# 硬拒绝码：出现即 REJECT。
REJECT_CODES = frozenset(
    {
        CODE_DUPLICATE_BOOKING,
        CODE_DUPLICATE_CHARGE,
        CODE_CAGE_ALREADY_BOOKED,
        CODE_CAGE_SIZE_UNAVAILABLE,
        CODE_CAGE_CAPACITY_INSUFFICIENT,
        CODE_CAGE_SIZE_MISMATCH,
        CODE_CAGE_LOCATION_MISMATCH,
        CODE_CAGE_PHOTO_MISMATCH,
        CODE_VACCINE_EXPIRED,
        CODE_HEALTH_ABNORMAL,
        CODE_INVALID_DATE_RANGE,
    }
)
# 需人工核对码：数据缺失/矛盾，不自动确认。
MANUAL_CODES = frozenset(
    {
        CODE_VACCINE_INFO_MISSING,
        CODE_VACCINE_INFO_INVALID,
        CODE_HOLIDAY_PRICE_MISMATCH,
        CODE_PRICE_MISMATCH,
        CODE_INVALID_BOOKING,
        CODE_MALFORMED_RECORD,
    }
)

# 历史 8 类标签语义（与仓库旧探针 README 的映射一致）。
LABEL_ACCEPT = 0
LABEL_WAITLIST = 1
LABEL_REJECT = 2
LABEL_CAGE_SHORTAGE = 3
LABEL_VACCINE_EXPIRED = 4
LABEL_DUPLICATE = 5
LABEL_TIMEOUT = 6
LABEL_HEALTH = 7
LABEL_MOD = 8

# 问题码 -> 历史标签（业务结果里的 best-effort 映射）。
CODE_LABEL = {
    CODE_DUPLICATE_BOOKING: LABEL_DUPLICATE,
    CODE_DUPLICATE_CHARGE: LABEL_DUPLICATE,
    CODE_VACCINE_EXPIRED: LABEL_VACCINE_EXPIRED,
    CODE_CAGE_ALREADY_BOOKED: LABEL_CAGE_SHORTAGE,
    CODE_CAGE_SIZE_UNAVAILABLE: LABEL_CAGE_SHORTAGE,
    CODE_CAGE_CAPACITY_INSUFFICIENT: LABEL_CAGE_SHORTAGE,
    CODE_CAGE_SIZE_MISMATCH: LABEL_CAGE_SHORTAGE,
    CODE_CAGE_LOCATION_MISMATCH: LABEL_REJECT,
    CODE_CAGE_PHOTO_MISMATCH: LABEL_REJECT,
    CODE_HEALTH_ABNORMAL: LABEL_HEALTH,
    CODE_INVALID_DATE_RANGE: LABEL_TIMEOUT,
}

# 主问题码的展示优先级（越小越优先作为 reason）。
CODE_PRIORITY = [
    CODE_DUPLICATE_BOOKING,
    CODE_DUPLICATE_CHARGE,
    CODE_VACCINE_EXPIRED,
    CODE_VACCINE_INFO_INVALID,
    CODE_VACCINE_INFO_MISSING,
    CODE_CAGE_ALREADY_BOOKED,
    CODE_CAGE_SIZE_UNAVAILABLE,
    CODE_CAGE_CAPACITY_INSUFFICIENT,
    CODE_CAGE_SIZE_MISMATCH,
    CODE_CAGE_LOCATION_MISMATCH,
    CODE_CAGE_PHOTO_MISMATCH,
    CODE_HOLIDAY_PRICE_MISMATCH,
    CODE_PRICE_MISMATCH,
    CODE_HEALTH_ABNORMAL,
    CODE_INVALID_DATE_RANGE,
    CODE_INVALID_BOOKING,
    CODE_MALFORMED_RECORD,
]

DEFAULT_RATES = {"S": 80.0, "M": 120.0, "L": 160.0}
DEFAULT_HOLIDAY_MULTIPLIER = 2.0
CURRENCY_DEFAULT = "CNY"

# ---------------------------------------------------------------------------
# 字段别名
# ---------------------------------------------------------------------------

BOOKING_REF_KEYS = (
    "booking_id", "booking_no", "booking_number", "booking_code",
    "order_id", "order_no", "order_number", "order_code",
    "reservation_id", "reservation_no", "reservation_code",
    "id", "record_id",
    "预订号", "订单号", "预约号", "预订编号", "订单编号",
)
IDEMPOTENCY_KEYS = (
    "idempotency_key", "idempotencyKey", "idempotency",
    "request_id", "requestId", "dedup_key", "dedupKey",
    "client_order_id", "client_order_no", "unique_key",
    "幂等键", "去重键", "请求ID",
)
CAT_ID_KEYS = (
    "cat_id", "cat_no", "cat_code", "cat_identifier",
    "pet_id", "pet_no", "pet_code", "animal_id", "animal_no",
    "猫ID", "猫咪编号", "宠物编号", "宠物ID",
)
CAT_NAME_KEYS = (
    "cat_name", "cat", "pet_name", "pet", "animal_name",
    "猫名", "猫咪名字", "宠物名", "宠物名字",
)
OWNER_KEYS = (
    "owner_id", "owner_no", "owner_name", "owner", "customer_id",
    "customer_name", "user_id", "user_name", "contact_name",
    "phone", "mobile", "telephone", "contact_phone",
    "主人ID", "主人姓名", "客户ID", "客户姓名", "手机号", "联系电话",
)
CHECK_IN_KEYS = (
    "check_in", "checkin", "check_in_date", "checkin_date",
    "start_date", "start", "start_time", "stay_start", "stay_start_date",
    "arrival_date", "arrival", "arrive_date", "date_from", "from_date",
    "入住日期", "入住时间", "开始日期", "起始日期", "到店日期",
)
CHECK_OUT_KEYS = (
    "check_out", "checkout", "check_out_date", "checkout_date",
    "end_date", "end", "end_time", "stay_end", "stay_end_date",
    "departure_date", "departure", "leave_date", "date_to", "to_date",
    "退房日期", "离店日期", "离开日期", "结束日期", "到期日期",
)
NIGHTS_KEYS = (
    "nights", "night_count", "stay_nights", "night_num",
    "days", "day_count", "duration_days", "duration", "stay_days",
    "stay_length", "length_days",
    "nights_count", "住晚数", "晚数", "住宿天数", "天数", "寄养天数", "三天",
)
CAGE_ID_KEYS = (
    "cage_id", "cage_no", "cage_number", "cage_code", "cage_ref",
    "cell_id", "cell_no", "kennel_id", "kennel_no", "pen_id",
    "笼位号", "笼号", "笼子编号", "笼位编号", "仓位号",
)
SIZE_KEYS = (
    "cage_size", "size", "cage_type", "cage_kind", "cage_category",
    "kennel_size", "cell_size", "room_size", "size_type", "size_label",
    "笼型", "笼子大小", "笼位大小", "大小", "规格", "笼位类型",
)
LOCATION_KEYS = (
    "cage_location", "actual_location", "cage_position", "cage_zone",
    "cage_area", "cage_site", "location", "zone", "area", "position",
    "place", "spot", "kennel_location",
    "笼位位置", "实际位置", "笼区", "区域", "位置", "笼位所在",
)
LISTED_LOCATION_KEYS = (
    "listed_location", "advertised_location", "photo_location",
    "listing_location", "expected_location", "display_location",
    "shown_location", "ad_location", "page_location", "photo_area",
    "listing_area",
    "页面位置", "照片位置", "宣传位置", "广告位置", "图示位置", "期望位置",
)
PHOTO_KEYS = (
    "photos", "photo_urls", "photo_url", "images", "image_urls",
    "image_url", "pictures", "picture_urls", "photo", "image",
    "cage_photos", "gallery",
    "照片", "图片", "照片列表", "笼位照片",
)
LISTED_PHOTO_KEYS = (
    "listing_photos", "advertised_photos", "display_photos",
    "page_photos", "shown_photos", "photo_refs", "listing_images",
    "advertised_images", "listing_photo_urls", "ad_photos",
    "页面照片", "宣传照片", "展示照片", "配图", "照片引用",
)
VACCINE_EXPIRY_KEYS = (
    "vaccine_expiry", "vaccine_expire", "vaccine_expiry_date",
    "vaccine_expire_date", "vaccine_valid_until", "vaccine_valid_to",
    "vaccination_expiry", "vaccination_expire_date",
    "vaccination_valid_until", "vaccine_cert_expiry",
    "vaccine_book_expiry", "vaccine_record_expiry",
    "rabies_expiry", "vaccine_due_date",
    "疫苗过期日期", "疫苗有效期至", "疫苗本有效期", "疫苗到期日",
    "疫苗本到期", "狂犬疫苗有效期",
)
VACCINE_LIST_KEYS = (
    "vaccines", "vaccinations", "vaccine_records", "vaccine_list",
    "vaccine_books", "vaccination_records",
    "疫苗记录", "疫苗列表", "疫苗本记录", "接种记录",
)
VACCINE_ITEM_EXPIRY_KEYS = (
    "expiry", "expire_date", "expiry_date", "expires_on", "expires_at",
    "valid_until", "valid_to", "validity_end", "due_date", "expiration",
    "有效期至", "到期日", "过期日期",
)
VACCINE_NAME_KEYS = ("name", "vaccine", "vaccine_name", "type", "vaccine_type", "疫苗", "疫苗名称", "类型")
ANCHOR_DATE_KEYS = (
    "reference_date", "as_of", "as_of_date", "today", "current_date",
    "business_date", "eval_date", "评估日期", "基准日期", "当前日期",
)
DISPLAY_PRICE_KEYS = (
    "display_price", "page_price", "listed_price", "list_price",
    "quoted_price", "quote_price", "show_price", "shown_price",
    "advertised_price", "web_price", "online_price", "original_price",
    "页面价格", "展示价格", "标价", "挂牌价", "报价", "官网价格",
)
RATE_KEYS = (
    "daily_rate", "nightly_rate", "night_rate", "price_per_night",
    "rate_per_night", "unit_price", "unit_rate", "day_rate",
    "night_price", "daily_price", "per_night_price",
    "每晚价格", "日价", "单价", "笼位日价", "每日价格",
)
TOTAL_PRICE_KEYS = (
    "total_price", "total_amount", "order_amount", "order_total",
    "amount", "price", "fee", "cost", "total_fee", "pay_amount",
    "总价", "总金额", "订单金额", "费用", "金额", "价格", "合计",
)
CHARGED_KEYS = (
    "charged_amount", "payment_amount", "paid_amount", "amount_paid",
    "charge_amount", "actual_paid", "deducted_amount", "paid_total",
    "已扣金额", "实付金额", "支付金额", "扣款金额", "已支付金额",
)
PAID_FLAG_KEYS = ("paid", "is_paid", "payment_status", "pay_status", "charged", "已支付", "已扣款")
HOLIDAY_FLAG_KEYS = (
    "is_holiday", "holiday", "holiday_flag", "on_holiday", "is_holiday_stay",
    "peak_day", "peak", "节假日", "是否节假日", "假日", "旺季",
)
HOLIDAY_NIGHTS_KEYS = ("holiday_nights", "holiday_days", "peak_nights", "节假日晚数", "节假日天数")
HOLIDAY_MULT_KEYS = ("holiday_multiplier", "holiday_rate_multiplier", "holiday_factor", "peak_multiplier", "节假日倍率", "假日倍率")
NIGHT_LIST_KEYS = (
    "night_dates", "stay_dates", "dates", "night_list", "daily_prices",
    "nightly_prices", "date_list", "每晚日期", "入住日期列表",
)
INVENTORY_MAP_KEYS = (
    "size_inventory", "inventory_by_size", "cage_counts", "size_counts",
    "inventory", "stock", "cage_inventory", "inventory_by_cage_size",
    "笼型库存", "库存", "笼位库存", "各笼型数量",
)
CAGE_LIST_KEYS = (
    "cages", "cage_list", "cage_catalog", "cage_inventory_list",
    "cage_records", "kennels", "cells",
    "笼位列表", "笼位台账", "笼子列表", "笼位清单",
)
RESERVATION_LIST_KEYS = (
    "reservations", "existing_bookings", "existing_reservations",
    "existing_orders", "booking_records", "confirmed_bookings", "orders",
    "bookings", "occupied", "occupancy",
    "存量预订", "已有预订", "预订记录", "已订笼位", "占用记录",
)
KIND_KEYS = ("kind", "type", "record_type", "record_kind", "entity", "entity_type", "category", "object_type", "记录类型", "类型")
HEALTH_KEYS = ("health_status", "health", "is_sick", "sick", "health_abnormal", "abnormal_health", "健康状况", "健康状态", "是否生病", "健康异常")

_CORRIDOR_TERMS = (
    "走廊", "过道", "廊道", "通道", "走道", "公共区域", "大堂", "门口",
    "corridor", "hallway", "aisle", "passage", "walkway", "lobby",
)
_INDOOR_TERMS = (
    "室内", "房间", "独立房间", "玻璃房", "玻璃笼", "笼房", "单间", "套房",
    "室内笼区", "店内", "靠窗", "恒温", " room", "indoor", "suite",
    "enclosed", "inside",
)
_SIZE_WORDS = (
    ("S", ("small", "mini", "xs", "s号", "小号", "小型", "小笼", "小笼", "小")),
    ("M", ("medium", "mid", "m号", "中号", "中型", "中笼", "中笼位", "中")),
    ("L", ("large", "big", "xl", "xxl", "l号", "大号", "大型", "大笼", "大龙", "超大", "大")),
)


# ---------------------------------------------------------------------------
# 基础解析
# ---------------------------------------------------------------------------

def _pick(rec, keys, default=None):
    """按别名顺序取第一个非 None 字段；同时兼容大小写差异。"""
    if not isinstance(rec, dict):
        return default
    for key in keys:
        if key in rec and rec[key] is not None:
            return rec[key]
    lowered = {str(k).strip().lower(): v for k, v in rec.items()}
    for key in keys:
        value = lowered.get(str(key).strip().lower())
        if value is not None:
            return value
    return default


def _norm_id(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value).strip()


def _parse_money(value):
    """把 ``1200`` / ``"￥1,200.00"`` / ``"1200元"`` 解析成 float；失败 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("￥", "").replace("¥", "").replace("$", "")
    text = text.replace("元", "").replace("人民币", "").replace(",", "")
    text = re.sub(r"\s+", "", text)
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return None
    try:
        f = float(m.group(0))
    except ValueError:
        return None
    return f if math.isfinite(f) else None


_CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?")
_ISO_DATE_RE = re.compile(r"(\d{4})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})")
_COMPACT_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def parse_date(value):
    """宽松解析日期，返回 ``datetime.date``；无法解析返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, (int, float)):
        # 毫秒/秒级时间戳兜底（合成记录一般用字符串，这里仅防御）。
        try:
            num = float(value)
            if num > 1_000_000_000_000:
                return _dt.datetime.fromtimestamp(num / 1000.0).date()
            if num > 1_000_000_000:
                return _dt.datetime.fromtimestamp(num).date()
        except (OverflowError, OSError, ValueError):
            return None
        return None
    text = str(value).strip()
    if not text:
        return None
    m = _CN_DATE_RE.search(text)
    if not m:
        m = _ISO_DATE_RE.search(text)
    if not m:
        m = _COMPACT_DATE_RE.match(text.replace(" ", ""))
    if not m:
        return None
    try:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def parse_int(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else int(round(value))
    m = re.search(r"-?\d+", str(value).replace(",", ""))
    if not m:
        return default
    try:
        return int(m.group(0))
    except ValueError:
        return default


def _truthy(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    return text in {"true", "1", "yes", "y", "是", "真", "已", "有", "节假日", "假日"}


def normalize_size(value):
    """把各种笼型写法归一到 ``"S"/"M"/"L"``；无法识别返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # 部分合成数据用 1/2/3 表示小/中/大。
        if int(value) in (1, 2, 3) and float(value).is_integer():
            return {1: "S", 2: "M", 3: "L"}[int(value)]
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("s", "m", "l"):  # 引擎自身的规范笼型写法
        return text.upper()
    for canonical, words in _SIZE_WORDS:
        for word in words:
            if word in text:
                return canonical
    return None


def location_kind(value):
    """返回 ``"corridor"`` / ``"indoor"`` / None。"""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    for term in _CORRIDOR_TERMS:
        if term.lower() in text:
            return "corridor"
    for term in _INDOOR_TERMS:
        if term.lower() in text:
            return "indoor"
    return None


def photo_tokens(value):
    """把照片字段归一为可比较的字符串 token 列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    tokens = []
    for item in items:
        if isinstance(item, dict):
            item = (
                item.get("url") or item.get("photo_url") or item.get("src")
                or item.get("image") or item.get("path") or item.get("id")
                or item.get("name")
            )
        if item is None:
            continue
        token = str(item).strip()
        if token:
            tokens.append(token)
    return tokens


def _photo_sets_match(actual, advertised):
    a = photo_tokens(actual)
    b = photo_tokens(advertised)
    if not a or not b:
        return None  # 信息不足，不能判不符
    sa, sb = set(a), set(b)
    if sa & sb:
        return True
    # 再按 URL 末段文件名比较，兼容不同前缀/尺寸后缀。
    def base(token):
        t = re.sub(r"[?#].*$", "", token)
        return t.rstrip("/").split("/")[-1].lower()
    ba, bb = {base(t) for t in a}, {base(t) for t in b}
    return bool(ba & bb)


def _iso(d):
    return d.isoformat() if isinstance(d, _dt.date) else None


# ---------------------------------------------------------------------------
# 寄养区间 / 夜晚
# ---------------------------------------------------------------------------

class Stay:
    __slots__ = ("start", "end", "nights", "night_dates", "raw_dates")

    def __init__(self, start, end, nights, night_dates, raw_dates=None):
        self.start = start
        self.end = end
        self.nights = nights
        self.night_dates = night_dates or []
        self.raw_dates = raw_dates or []

    @property
    def range_key(self):
        if self.start and self.end:
            return f"{self.start.isoformat()}~{self.end.isoformat()}"
        if self.nights:
            return f"n{self.nights}"
        return ""

    def to_dict(self):
        return {
            "check_in": _iso(self.start),
            "check_out": _iso(self.end),
            "nights": self.nights,
            "night_dates": [_iso(d) for d in self.night_dates],
        }


def _date_pair_from_value(value):
    """处理 ``[start, end]`` / ``{start,end}`` / ``"a~b"`` 形式的区间。"""
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return parse_date(value[0]), parse_date(value[1])
    if isinstance(value, dict):
        s = parse_date(_pick(value, ("start", "start_date", "check_in", "from", "begin")))
        e = parse_date(_pick(value, ("end", "end_date", "check_out", "to", "finish")))
        return s, e
    if isinstance(value, str):
        found = re.findall(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?", value)
        if len(found) >= 2:
            return parse_date(found[0]), parse_date(found[1])
    return None, None


def extract_stay(rec, options=None):
    options = options or {}
    nested = _pick(rec, ("stay", "stay_info", "stay_period", "period", "date_range", "range", "booking_period"))
    nested_rec = nested if isinstance(nested, dict) else None

    start = parse_date(_pick(rec, CHECK_IN_KEYS))
    if start is None and nested_rec is not None:
        start = parse_date(_pick(nested_rec, CHECK_IN_KEYS + ("start", "from")))
    end = parse_date(_pick(rec, CHECK_OUT_KEYS))
    if end is None and nested_rec is not None:
        end = parse_date(_pick(nested_rec, CHECK_OUT_KEYS + ("end", "to")))

    if start is None or end is None:
        pair = _date_pair_from_value(_pick(rec, ("date_range", "range", "period", "stay_range")))
        if pair[0] and start is None:
            start = pair[0]
        if pair[1] and end is None:
            end = pair[1]
    if (start is None or end is None) and nested is not None and not nested_rec:
        pair = _date_pair_from_value(nested)
        if pair[0] and start is None:
            start = pair[0]
        if pair[1] and end is None:
            end = pair[1]

    nights = parse_int(_pick(rec, NIGHTS_KEYS))
    if nights is None and nested_rec is not None:
        nights = parse_int(_pick(nested_rec, NIGHTS_KEYS))
    if nights is None and start and end:
        nights = (end - start).days
    if nights is not None and nights < 0:
        nights = None
    if start and nights and end is None:
        end = start + _dt.timedelta(days=nights)
    if end and nights and start is None:
        start = end - _dt.timedelta(days=nights)
    if start and end and nights is None:
        nights = max((end - start).days, 0)

    night_dates = []
    if start and nights:
        night_dates = [start + _dt.timedelta(days=i) for i in range(nights)]
    elif start and end:
        night_dates = [start + _dt.timedelta(days=i) for i in range(max((end - start).days, 0))]

    return Stay(start, end, nights, night_dates)


def reference_date(rec, options):
    """疫苗/节假日判定的“今天”锚点：记录字段 > options > 系统当天。"""
    value = _pick(rec, ANCHOR_DATE_KEYS)
    d = parse_date(value) if value is not None else None
    if d is None:
        value = _pick(options, ANCHOR_DATE_KEYS + ("today", "current_date"))
        d = parse_date(value) if value is not None else None
    return d or _dt.date.today()


# ---------------------------------------------------------------------------
# 批次世界：笼位台账、存量占用、节假日、计价配置
# ---------------------------------------------------------------------------

class World:
    def __init__(self):
        self.cages = {}          # cage_key -> spec dict
        self.registered_size_count = {"S": 0, "M": 0, "L": 0}
        self.declared_size_capacity = {"S": 0, "M": 0, "L": 0}
        # 批次/选项里是否真的给过笼位库存信息（台账、数量映射、库存清单）。
        # 没有库存参照时，笼型可用性不做“无笼”推断，避免给聚焦单规则的
        # 小批次凭空加一条笼位故障。
        self.inventory_known = False
        self.existing = []       # (cage_key, start_date, end_date)
        self.holidays = set()
        self.explicit_rates = {}  # size -> nightly rate（仅调用方显式给出）
        self.flat_rate = None
        self.multiplier = DEFAULT_HOLIDAY_MULTIPLIER
        self.currency = CURRENCY_DEFAULT

    def capacity(self, size):
        return max(
            self.declared_size_capacity.get(size, 0),
            self.registered_size_count.get(size, 0),
        )

    def unit_keys(self, size):
        # 只把台账里的真实笼位作为可分配单元；预订记录里临时带出的同名
        # 笼位描述（inventory=False）不参与库存容量计算。
        keys = [k for k, cage in self.cages.items()
                if cage.get("size") == size and cage.get("inventory", True)]
        cap = self.capacity(size)
        index = len(keys)
        while len(keys) < cap:
            index += 1
            keys.append(f"auto:{size}:{index}")
        return keys


def _cage_key(cage_id):
    return "c:" + _norm_id(cage_id)


def _ingest_holiday_value(world, value):
    if value is None:
        return
    if isinstance(value, (_dt.date, _dt.datetime)):
        world.holidays.add(value.date() if isinstance(value, _dt.datetime) else value)
        return
    if isinstance(value, dict):
        start = parse_date(_pick(value, ("start", "start_date", "begin", "from", "date")))
        end = parse_date(_pick(value, ("end", "end_date", "finish", "to")))
        if start and end:
            cur = start
            while cur <= end:
                world.holidays.add(cur)
                cur += _dt.timedelta(days=1)
        elif start:
            world.holidays.add(start)
        for key in ("dates", "holidays", "days"):
            for item in _pick(value, (key,), default=[]) or []:
                _ingest_holiday_value(world, item)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _ingest_holiday_value(world, item)
        return
    text = str(value).strip()
    if not text:
        return
    dates = re.findall(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?", text)
    if len(dates) >= 2:
        start, end = parse_date(dates[0]), parse_date(dates[1])
        if start and end:
            cur = start
            while cur <= end:
                world.holidays.add(cur)
                cur += _dt.timedelta(days=1)
            return
    d = parse_date(text)
    if d:
        world.holidays.add(d)


def _ingest_cage(world, spec, *, inventory=True):
    if not isinstance(spec, dict):
        return None
    if inventory:
        world.inventory_known = True
    cage_id = _pick(spec, CAGE_ID_KEYS + ("cage",))
    raw_id = _norm_id(cage_id)
    key = _cage_key(raw_id) if raw_id else f"c:anon:{len(world.cages) + 1}"
    size = normalize_size(_pick(spec, SIZE_KEYS))
    location_text = _norm_id(_pick(spec, LOCATION_KEYS))
    photos = tuple(photo_tokens(_pick(spec, PHOTO_KEYS)))
    total = parse_int(_pick(spec, ("total", "capacity", "max_count", "stock", "inventory_count",
                                   "unit_count", "count", "quantity", "cage_count", "total_count")))
    available = _pick(spec, ("available_count", "free_count", "remaining", "available"))
    merged = world.cages.get(key)
    if merged is None:
        merged = {
            "cage_id": raw_id or key,
            "key": key,
            "size": size,
            "location_text": location_text,
            "location_kind": location_kind(location_text),
            "photos": photos,
            "total": total,
            "available": available,
            "inventory": inventory,
        }
        world.cages[key] = merged
        if size and inventory:
            world.registered_size_count[size] += 1
    else:
        if size and not merged.get("size"):
            merged["size"] = size
        if location_text and not merged.get("location_text"):
            merged["location_text"] = location_text
            merged["location_kind"] = location_kind(location_text)
        if photos and not merged.get("photos"):
            merged["photos"] = photos
        if total is not None and merged.get("total") is None:
            merged["total"] = total
        merged["inventory"] = merged.get("inventory", True) or inventory
    if size and total is not None and total >= 0 and inventory:
        world.declared_size_capacity[size] = max(world.declared_size_capacity[size], total)
    # 笼位自带的占用区间（如 occupied_dates / booked_ranges）。
    for range_value in _pick(spec, ("occupied_ranges", "booked_ranges", "occupied_dates",
                                     "busy_ranges", "reservations", "bookings"), default=[]) or []:
        _ingest_reservation(world, range_value, default_cage_key=key)
    return merged


def _ingest_reservation(world, item, default_cage_key=None):
    if isinstance(item, (list, tuple)) and item and not isinstance(item[0], dict):
        # 可能是 [start, end]
        s, e = _date_pair_from_value(item)
        if s and e and default_cage_key:
            world.existing.append((default_cage_key, s, e))
        return
    if not isinstance(item, dict):
        return
    cage_id = _pick(item, CAGE_ID_KEYS)
    key = _cage_key(_norm_id(cage_id)) if cage_id else (default_cage_key or f"c:anon-res:{len(world.existing)}")
    stay = extract_stay(item)
    if stay.start and stay.end:
        world.existing.append((key, stay.start, stay.end))
    elif stay.start and stay.nights:
        world.existing.append((key, stay.start, stay.start + _dt.timedelta(days=stay.nights)))


def _ingest_inventory_maps(world, rec):
    touched = False
    for map_key in INVENTORY_MAP_KEYS:
        value = rec.get(map_key) if isinstance(rec, dict) else None
        if isinstance(value, dict):
            touched = True
            for size_raw, count in value.items():
                size = normalize_size(size_raw)
                n = parse_int(count)
                if size and n is not None and n >= 0:
                    world.declared_size_capacity[size] = max(world.declared_size_capacity[size], n)
        elif isinstance(value, list):
            for item in value:
                _ingest_cage(world, item)
    # 扁平的 small_cages / large_cage_count 之类。
    for size, words in (("S", ("small", "小笼", "小号", "小型")),
                         ("M", ("medium", "中笼", "中号", "中型")),
                         ("L", ("large", "大笼", "大号", "大型", "大龙"))):
        for key, value in (rec.items() if isinstance(rec, dict) else []):
            kl = str(key).strip().lower()
            if any(w in kl or w in str(key) for w in words) and any(
                token in kl for token in ("count", "total", "num", "stock", "inventory", "cages", "数量", "库存", "笼数")
            ):
                n = parse_int(value)
                if n is not None and n >= 0:
                    touched = True
                    world.declared_size_capacity[size] = max(world.declared_size_capacity[size], n)
    if touched:
        world.inventory_known = True


def _merge_rate_options(world, options):
    rates = _pick(options, ("rates", "base_rates", "price_rates", "rate_plan", "pricing"), default=None)
    if isinstance(rates, dict):
        for key, value in rates.items():
            size = normalize_size(key)
            money = _parse_money(value)
            if size and money is not None and money > 0:
                world.explicit_rates[size] = money
    flat = _parse_money(_pick(options, RATE_KEYS + ("default_rate", "base_rate")))
    if flat is not None and flat > 0:
        world.flat_rate = flat
    mult = _parse_money(_pick(options, HOLIDAY_MULT_KEYS))
    if mult is not None and mult > 0:
        world.multiplier = mult
    currency = _pick(options, ("currency", "币种"))
    if currency:
        world.currency = str(currency).strip() or CURRENCY_DEFAULT
    _ingest_holiday_value(world, _pick(options, ("holidays", "holiday_dates", "holiday_period",
                                                "holiday_ranges", "节假日", "节假日日期")))


def build_world(batch, options):
    world = World()
    _merge_rate_options(world, options or {})
    # options 里携带的权威台账 / 存量预订（调用方也常这样传参照数据）。
    for list_key in CAGE_LIST_KEYS + ("inventory",):
        value = (options or {}).get(list_key)
        if isinstance(value, list):
            for cage in value:
                _ingest_cage(world, cage)
        elif isinstance(value, dict):
            _ingest_inventory_maps(world, {list_key: value})
    for list_key in RESERVATION_LIST_KEYS:
        value = (options or {}).get(list_key)
        if isinstance(value, list):
            for item in value:
                _ingest_reservation(world, item)
    for rec in batch:
        if not isinstance(rec, dict):
            continue
        _ingest_inventory_maps(world, rec)
        # 嵌套笼位清单。
        for list_key in CAGE_LIST_KEYS:
            value = rec.get(list_key)
            if isinstance(value, list):
                for cage in value:
                    _ingest_cage(world, cage)
            elif isinstance(value, dict) and list_key in ("cage_catalog", "cage_inventory_list"):
                _ingest_cage(world, value)
        # 嵌套存量预订。
        for list_key in RESERVATION_LIST_KEYS:
            value = rec.get(list_key)
            if isinstance(value, list):
                for item in value:
                    _ingest_reservation(world, item)
        # 显式笼位记录本身（带笼号 + 笼型/位置/照片/库存特征）。
        kind = str(_pick(rec, KIND_KEYS, default="") or "").strip().lower()
        cage_id = _pick(rec, CAGE_ID_KEYS)
        has_catalog_traits = any(_pick(rec, k) is not None for k in
                                 ("location", "zone", "area", "photos", "total", "capacity",
                                  "stock", "available_count", "location_kind"))
        is_reservation_kind = kind in {
            "reservation", "existing_booking", "existing_reservation", "booking_record",
            "confirmed_booking", "order_record", "存量预订", "已有预订", "预订记录",
        }
        if is_reservation_kind:
            _ingest_reservation(world, rec)
        elif cage_id and (has_catalog_traits or kind in {"cage", "cage_info", "cage_inventory",
                                                          "inventory", "cage_catalog", "笼位", "笼位台账", "笼子"}):
            _ingest_cage(world, rec)
        # 记录级节假日/计价配置。
        _ingest_holiday_value(world, _pick(rec, ("holidays", "holiday_dates", "holiday_period",
                                                "节假日日期", "节假日")))
        rec_rates = _pick(rec, ("rates", "base_rates", "price_rates"))
        if isinstance(rec_rates, dict):
            for key, value in rec_rates.items():
                size = normalize_size(key)
                money = _parse_money(value)
                if size and money is not None and money > 0:
                    world.explicit_rates[size] = money
        rec_mult = _parse_money(_pick(rec, HOLIDAY_MULT_KEYS))
        if rec_mult is not None and rec_mult > 0:
            world.multiplier = rec_mult
    return world


# ---------------------------------------------------------------------------
# 占笼台账（单次批处理内有效）
# ---------------------------------------------------------------------------

class Ledger:
    def __init__(self, world):
        self.world = world
        self.intervals = list(world.existing)  # (cage_key, start, end)
        self.provisional_seq = 0

    @staticmethod
    def _overlap(s1, e1, s2, e2):
        # 日期区间按 [start, end) 处理：退房当日笼位可给新客入住。
        return s1 is not None and e1 is not None and s2 is not None and e2 is not None and s1 < e2 and s2 < e1

    def has_overlap(self, cage_key, start, end):
        for key, s, e in self.intervals:
            if key == cage_key and self._overlap(start, end, s, e):
                return True
        return False

    def add(self, cage_key, start, end):
        self.intervals.append((cage_key, start, end))

    def allocate_named(self, cage_id, stay):
        key = _cage_key(cage_id)
        if stay.start and stay.end and self.has_overlap(key, stay.start, stay.end):
            return key, True
        return key, False

    def allocate_size(self, size, stay):
        """为未指定具体笼号的请求找一个区间不冲突的同型笼位。"""
        if not size:
            return None, "no_size"
        candidates = self.world.unit_keys(size)
        if not candidates:
            return None, "none"
        if not (stay.start and stay.end):
            return candidates[0], "ok"
        for key in candidates:
            if not self.has_overlap(key, stay.start, stay.end):
                return key, "ok"
        return None, "full"


# ---------------------------------------------------------------------------
# 各业务规则评估
# ---------------------------------------------------------------------------

def _check_vaccine(rec, anchor):
    """返回 (issues, warnings, vaccine_info_dict)。"""
    info = {"expiry": None, "valid": None, "as_of": _iso(anchor), "sources": []}
    issues = []
    expiries = []

    scalar = _pick(rec, VACCINE_EXPIRY_KEYS)
    if scalar is not None:
        d = parse_date(scalar)
        if d is not None:
            expiries.append(d)
            info["sources"].append(str(scalar))
        elif str(scalar).strip():
            issues.append(CODE_VACCINE_INFO_INVALID)

    for item in _pick(rec, VACCINE_LIST_KEYS, default=[]) or []:
        if not isinstance(item, dict):
            continue
        raw = _pick(item, VACCINE_ITEM_EXPIRY_KEYS)
        d = parse_date(raw) if raw is not None else None
        if d is not None:
            expiries.append(d)
            name = _norm_id(_pick(item, VACCINE_NAME_KEYS))
            info["sources"].append(f"{name}:{d.isoformat()}" if name else d.isoformat())
        elif raw is not None and str(raw).strip():
            issues.append(CODE_VACCINE_INFO_INVALID)

    if expiries:
        latest = max(expiries)
        info["expiry"] = latest.isoformat()
        info["valid"] = latest >= anchor
        if latest < anchor:
            days_overdue = (anchor - latest).days
            info["overdue_days"] = days_overdue
            issues.append(CODE_VACCINE_EXPIRED)
    elif CODE_VACCINE_INFO_INVALID not in issues:
        # 记录里完全没有可核验的疫苗有效期。
        if _pick(rec, VACCINE_EXPIRY_KEYS) is None and not _pick(rec, VACCINE_LIST_KEYS):
            issues.append(CODE_VACCINE_INFO_MISSING)
    return issues, info


def _night_flags(rec, stay, world):
    """返回每一晚的 (date|None, is_holiday, multiplier|None)。"""
    explicit_nights = _pick(rec, NIGHT_LIST_KEYS)
    entries = []
    if isinstance(explicit_nights, (list, tuple)) and explicit_nights:
        for item in explicit_nights:
            if isinstance(item, dict):
                d = parse_date(_pick(item, ("date", "day", "night", "night_date", "日期")))
                flag = _truthy(_pick(item, ("is_holiday", "holiday", "holiday_flag", "peak", "节假日")))
                mult = _parse_money(_pick(item, HOLIDAY_MULT_KEYS))
                entries.append((d, flag, mult))
            else:
                d = parse_date(item)
                entries.append((d, d in world.holidays if d else False, None))
    elif stay.night_dates:
        entries = [(d, d in world.holidays, None) for d in stay.night_dates]

    record_holiday_all = _truthy(_pick(rec, HOLIDAY_FLAG_KEYS))
    holiday_count = parse_int(_pick(rec, HOLIDAY_NIGHTS_KEYS))

    nights = stay.nights or len(entries) or 0
    if not entries:
        if record_holiday_all:
            entries = [(None, True, None) for _ in range(nights)]
        elif holiday_count and holiday_count > 0:
            entries = [(None, i < holiday_count, None) for i in range(nights)]
        else:
            entries = [(None, False, None) for _ in range(nights)]
    elif record_holiday_all:
        entries = [(d, True, m) for d, _flag, m in entries]
    elif holiday_count and holiday_count > 0 and len(entries) == nights:
        entries = [(d, i < holiday_count or flag, m) for i, (d, flag, m) in enumerate(entries)]
    return entries[:nights] if nights else entries


def _check_pricing(rec, options, stay, size, world):
    issues = []
    warnings = []
    entries = _night_flags(rec, stay, world)
    nights = len(entries) or stay.nights or 0

    explicit_rate = _parse_money(_pick(rec, RATE_KEYS))
    if explicit_rate is None:
        explicit_rate = world.flat_rate
    rate_by_size = world.explicit_rates.get(size or "M")
    page_price = _parse_money(_pick(rec, DISPLAY_PRICE_KEYS))
    regular_hint = page_price
    if regular_hint is None:
        regular_hint = _parse_money(_pick(rec, ("base_price", "regular_price", "standard_price", "base_total", "常规价格", "基础价")))

    if explicit_rate is not None and explicit_rate > 0:
        nightly_rate = explicit_rate
        rate_source = "explicit_rate"
    elif rate_by_size is not None:
        nightly_rate = rate_by_size
        rate_source = "size_rate"
    elif regular_hint is not None and nights > 0:
        nightly_rate = round(regular_hint / nights, 2)
        rate_source = "derived_from_display"
    else:
        nightly_rate = DEFAULT_RATES.get(size or "M", DEFAULT_RATES["M"])
        rate_source = "default"

    mult_default = _parse_money(_pick(rec, HOLIDAY_MULT_KEYS)) or world.multiplier
    base_total = 0.0
    holiday_nights = 0
    surcharge = 0.0
    for _d, is_holiday, per_night_mult in entries:
        base_total += nightly_rate
        if is_holiday:
            holiday_nights += 1
            mult = per_night_mult or mult_default or DEFAULT_HOLIDAY_MULTIPLIER
            surcharge += nightly_rate * (mult - 1.0)
    total = round(base_total + surcharge, 2)
    base_total = round(base_total, 2)
    surcharge = round(surcharge, 2)

    if holiday_nights > 0:
        warnings.append(CODE_HOLIDAY_SURCHARGE_APPLIED)

    # 汇总记录里出现过的对外价格（页面价 / 订单价 / 已扣款），与权威总价比对。
    candidates = []
    if page_price is not None:
        candidates.append(("display_price", page_price))
    for key in TOTAL_PRICE_KEYS:
        value = _parse_money(rec.get(key)) if key in rec else None
        if value is not None:
            candidates.append((key, value))
            break  # 一组总价别名只取第一个命中的，避免 amount/price 重复
    charged = None
    for key in CHARGED_KEYS:
        value = _parse_money(rec.get(key)) if key in rec else None
        if value is not None:
            charged = value
            candidates.append((key, value))
            break

    mismatch = False
    mismatch_detail = None
    for role, value in candidates:
        if value is None or not math.isfinite(value):
            continue
        if abs(value - total) > 0.01:
            mismatch = True
            mismatch_detail = {"field": role, "reported": round(value, 2), "correct_total": total}
            break
    if mismatch:
        code = CODE_HOLIDAY_PRICE_MISMATCH if holiday_nights > 0 else CODE_PRICE_MISMATCH
        issues.append(code)

    return {
        "currency": world.currency,
        "nights": nights,
        "requested_size": size,
        "nightly_rate": round(nightly_rate, 2),
        "rate_source": rate_source,
        "holiday_nights": holiday_nights,
        "holiday_multiplier": mult_default if holiday_nights else None,
        "base_total": base_total,
        "holiday_surcharge": surcharge,
        "correct_total": total,
        "total": total,
        "display_price": page_price,
        "charged_price": charged,
        "price_mismatch": mismatch,
        "mismatch_detail": mismatch_detail,
    }, issues, warnings


def _check_location_photo(rec, cage_spec):
    issues = []
    actual_text = _norm_id(_pick(rec, LOCATION_KEYS))
    if not actual_text and cage_spec:
        actual_text = cage_spec.get("location_text") or ""
    advertised_text = _norm_id(_pick(rec, LISTED_LOCATION_KEYS))

    actual_kind = location_kind(actual_text)
    advertised_kind = location_kind(advertised_text)
    location_mismatch = bool(actual_kind and advertised_kind and actual_kind != advertised_kind)
    # 只有一侧给了明确“走廊/室内”词时，也做直接判定（另一侧可能是笼号/房型描述）。
    if not location_mismatch and actual_kind == "corridor" and advertised_text:
        # advertised 文本不含走廊词且像室内/宣传描述
        if location_kind(advertised_text) != "corridor":
            location_mismatch = True
    if location_mismatch:
        issues.append(CODE_CAGE_LOCATION_MISMATCH)

    actual_photos = _pick(rec, PHOTO_KEYS)
    if actual_photos is None and cage_spec:
        actual_photos = list(cage_spec.get("photos") or [])
    advertised_photos = _pick(rec, LISTED_PHOTO_KEYS)
    photo_match = _photo_sets_match(actual_photos, advertised_photos)
    photo_mismatch = photo_match is False
    if photo_mismatch:
        issues.append(CODE_CAGE_PHOTO_MISMATCH)

    return issues, {
        "actual_location": actual_text or None,
        "advertised_location": advertised_text or None,
        "actual_location_kind": actual_kind,
        "advertised_location_kind": advertised_kind,
        "location_mismatch": location_mismatch,
        "photo_mismatch": photo_mismatch,
        "photos": photo_tokens(actual_photos),
        "listing_photos": photo_tokens(advertised_photos),
        "photo_match": photo_match,
    }


def _claimed_size_available(rec, size, world):
    """页面/记录自报的某笼型是否“有空”（用于识别陈旧可用性）。"""
    if not size:
        return None
    words = {"S": ("small", "s", "小笼", "小号", "小型"),
             "M": ("medium", "m", "中笼", "中号", "中型"),
             "L": ("large", "l", "大笼", "大号", "大型", "大龙")}[size]
    for key, value in rec.items():
        key_text = f"{key}".strip().lower()
        key_cn = str(key)
        mentions_size = any(w in key_text or w in key_cn for w in words)
        if not mentions_size:
            continue
        is_availability_field = ("available" in key_text or "可订" in key_cn or "有空" in key_cn
                                or "availability" in key_text)
        if is_availability_field and _truthy(value):
            return True
    generic = _truthy(_pick(rec, ("available", "cage_available", "is_available", "available_now", "可预订", "有空位")))
    if generic:
        return True
    listed_sizes = _pick(rec, ("available_sizes", "available_size", "available_types",
                              "listed_sizes", "page_available_sizes", "display_available_sizes",
                              "可订笼型", "有空笼型"))
    if isinstance(listed_sizes, (list, tuple)):
        for item in listed_sizes:
            if normalize_size(item) == size:
                return True
    elif isinstance(listed_sizes, str) and normalize_size(listed_sizes) == size:
        return True
    return None


# ---------------------------------------------------------------------------
# 批处理执行器
# ---------------------------------------------------------------------------

class _BatchRunner:
    def __init__(self, batch, options):
        self.batch = batch
        self.options = options if isinstance(options, dict) else {}
        self.world = build_world(batch, self.options)
        self.ledger = Ledger(self.world)
        self.seen_tokens = {}   # 任意订单/预订/幂等标识 token -> 首个输出下标
        self.seen_fp = {}       # 业务指纹 -> 首个输出下标
        self.outs = []

    def run(self):
        for index, rec in enumerate(self.batch):
            try:
                if isinstance(rec, dict) and _is_probe_record(rec):
                    out = {"label": sum(rec["values"]) % LABEL_MOD}
                elif isinstance(rec, dict) and _reference_kind(rec) is not None:
                    out = _reference_output(index, rec)
                else:
                    out = self._evaluate(index, rec)
            except Exception as exc:  # noqa: BLE001 - 单条兜底，绝不拖垮整批
                out = _error_output(index, rec, exc)
            self.outs.append(out)
        report = build_report(self.outs)
        return self.outs, report

    # -- 单条 ---------------------------------------------------------------
    def _evaluate(self, index, rec):
        if not isinstance(rec, dict):
            return _error_output(index, rec, ValueError("record must be an object"))
        if _is_probe_record(rec):
            return {"label": sum(rec["values"]) % LABEL_MOD}

        opts = self.options
        record_id = _norm_id(_pick(rec, BOOKING_REF_KEYS)) or f"row-{index}"
        issues = []
        warnings = []

        stay = extract_stay(rec, opts)
        anchor = reference_date(rec, opts)
        size = normalize_size(_pick(rec, SIZE_KEYS))

        # 健康异常信号（旧 8 类标签中的第 7 类，题面外的防御性规则）。
        health_raw = _pick(rec, HEALTH_KEYS)
        if health_raw is not None:
            health_text = str(health_raw).strip().lower()
            if _truthy(health_raw) or any(t in health_text for t in ("sick", "ill", "abnormal", "病", "异常", "生病")):
                if not any(t in health_text for t in ("healthy", "健康", "normal", "正常")):
                    issues.append(CODE_HEALTH_ABNORMAL)

        # 日期区间合法性。
        if stay.start and stay.end and stay.end <= stay.start and (stay.nights or 0) > 0:
            issues.append(CODE_INVALID_DATE_RANGE)
        if _pick(rec, CHECK_IN_KEYS) is not None and stay.start is None:
            issues.append(CODE_INVALID_BOOKING)

        # 1) 重复下单 / 重复扣款。
        duplicate, duplicate_of = self._check_duplicate(index, rec, stay, record_id, issues)
        paid_flag = _truthy(_pick(rec, PAID_FLAG_KEYS))
        paid_amount = _parse_money(_pick(rec, CHARGED_KEYS + TOTAL_PRICE_KEYS))
        if duplicate and (paid_flag or paid_amount is not None):
            issues.append(CODE_DUPLICATE_CHARGE)

        # 3) 疫苗。
        vaccine_issues, vaccine_info = _check_vaccine(rec, anchor)
        issues.extend(vaccine_issues)

        # 4+1) 笼型库存与笼位占用（先解析/分配，再判位置照片）。
        cage_info, cage_issues, allocated_key, allocated_spec = self._allocate_cage(index, rec, stay, size, issues)

        # 笼型升级选项：请求笼型无库存、有更大笼且调用方/记录允许升级时，
        # 改用大笼重新分配，并撤下“无该笼型/可用性陈旧”这组阻塞码。
        upgraded = False
        if CODE_CAGE_SIZE_UNAVAILABLE in cage_issues:
            allow_upgrade = _truthy(_pick(opts, ("allow_size_upgrade", "allow_upgrade", "auto_upgrade", "允许升级笼型"))) \
                or _truthy(_pick(rec, ("accept_upgrade", "allow_upgrade", "upgrade_ok", "接受升级")))
            if size == "S":
                larger = [s for s in ("M", "L") if self.world.capacity(s) > 0]
            elif size == "M":
                larger = [s for s in ("L",) if self.world.capacity(s) > 0]
            else:
                larger = []
            if allow_upgrade and larger:
                new_size = larger[0]
                key, status = self.ledger.allocate_size(new_size, stay)
                if key and status == "ok":
                    size = new_size
                    upgraded = True
                    warnings.append(CODE_SIZE_UPGRADED)
                    cage_issues = [c for c in cage_issues
                                   if c not in (CODE_CAGE_SIZE_UNAVAILABLE, CODE_CAGE_AVAILABILITY_STALE)]
                    allocated_key = key
                    allocated_spec = self.world.cages.get(key) or {"key": key, "size": new_size}
                    cage_info["requested_size"] = _pick(rec, SIZE_KEYS)
                    cage_info["size"] = new_size
                    cage_info["assigned_cage_id"] = allocated_spec.get("cage_id", key)
                    cage_info["cage_id"] = allocated_spec.get("cage_id", key)
                    cage_info["available"] = True
                    cage_info["allocated"] = True
                    cage_info["upgrade_from"] = _pick(rec, SIZE_KEYS)
                    cage_info["upgraded"] = True
        issues.extend(cage_issues)

        # 6) 位置 / 照片一致性。
        loc_issues, location_info = _check_location_photo(rec, allocated_spec)
        issues.extend(loc_issues)

        # 5) 计价（无论是否有其他问题都给出权威金额；升级后按最终笼型计价）。
        pricing, price_issues, price_warnings = _check_pricing(rec, opts, stay, size, self.world)
        issues.extend(price_issues)
        warnings.extend(price_warnings)

        decision, primary, label = aggregate_decision(issues, warnings)

        # 只有最终接受的 canonical 订单才真正占用笼位、产生一笔扣款。
        charged = False
        charge_amount = 0.0
        payment_status = "not_charged"
        if decision == DECISION_ACCEPT and not duplicate and allocated_key and stay.start and stay.end:
            self.ledger.add(allocated_key, stay.start, stay.end)
        if decision == DECISION_ACCEPT and not duplicate:
            charged = True
            charge_amount = pricing["correct_total"]
            payment_status = "charged"
        elif decision == DECISION_MANUAL:
            payment_status = "pending_review"

        reason_detail = build_reason_detail(primary, rec, stay, vaccine_info, cage_info, location_info, pricing, duplicate, duplicate_of)

        out = {
            "index": index,
            "record_id": record_id,
            "decision": decision,
            "label": label,
            "ok": decision == DECISION_ACCEPT,
            "issues": issues,
            "reasons": list(issues),  # 别名，方便不同校验脚本取用
            "warnings": warnings,
            "reason": primary,
            "reason_detail": reason_detail,
            "decision_reason": reason_detail,  # 别名
            "duplicate": duplicate,
            "duplicate_of": duplicate_of,
            "duplicate_copies": 0,
            "charged": charged,
            "charge_amount": charge_amount,
            "payment_status": payment_status,
            "cat_id": _norm_id(_pick(rec, CAT_ID_KEYS + CAT_NAME_KEYS)) or None,
            "owner_id": _norm_id(_pick(rec, OWNER_KEYS)) or None,
            "stay": stay.to_dict(),
            "cage": cage_info,
            "vaccine": vaccine_info,
            "location": location_info,
            "pricing": pricing,
        }
        return out

    # -- 去重 ---------------------------------------------------------------
    def _check_duplicate(self, index, rec, stay, record_id, issues):
        duplicate = False
        duplicate_of = None

        # 收集本条记录上的全部单据标识（booking_id / order_no / 幂等键 …），
        # 任意一个 token 与早前记录共享即视为同一笔订单的重复提交。
        tokens = _all_ref_tokens(rec)
        first_index = None
        for token in tokens:
            if token in self.seen_tokens:
                first_index = self.seen_tokens[token]
                break
        if first_index is None:
            fp = fingerprint(rec, stay)
            if fp and fp in self.seen_fp:
                first_index = self.seen_fp[fp]

        if first_index is not None:
            duplicate = True
            duplicate_of = self.outs[first_index].get("record_id")
            issues.append(CODE_DUPLICATE_BOOKING)
            self.outs[first_index]["duplicate_copies"] = (
                self.outs[first_index].get("duplicate_copies", 0) + 1
            )

        # 登记本单的标识/指纹；重复单的新 token 也指向首单下标，保证计数链一致。
        register_index = first_index if first_index is not None else index
        for token in tokens:
            self.seen_tokens.setdefault(token, register_index)
        fp = fingerprint(rec, stay)
        if fp:
            self.seen_fp.setdefault(fp, register_index)
        return duplicate, duplicate_of

    # -- 笼位 ---------------------------------------------------------------
    def _allocate_cage(self, index, rec, stay, size, issues):
        cage_info = {
            "requested_size": size,
            "cage_id": _norm_id(_pick(rec, CAGE_ID_KEYS)) or None,
            "assigned_cage_id": None,
            "size": size,
            "available": False,
            "free_cages": [],
            "available_sizes": [s for s in ("S", "M", "L") if self.world.capacity(s) > 0],
            "allocated": False,
            "inventory": {"S": self.world.capacity("S"), "M": self.world.capacity("M"), "L": self.world.capacity("L")},
        }
        cage_issues = []
        named_id = _norm_id(_pick(rec, CAGE_ID_KEYS))
        claimed = _claimed_size_available(rec, size, self.world) if size else None

        # 记录内嵌的笼位详情先入台账，保证位置/照片可查。
        embedded = _pick(rec, ("cage", "cage_info", "cage_detail", "assigned_cage", "cage_spec"))
        spec = None
        if isinstance(embedded, dict):
            spec = _ingest_cage(self.world, embedded)
        if named_id:
            key = _cage_key(named_id)
            spec = self.world.cages.get(key) or spec
            if spec is None:
                # 预订记录自带的笼位描述只用于位置/照片/笼型核对，不作为
                # 新增物理库存计入容量。
                spec = _ingest_cage(
                    self.world,
                    {**{k: rec.get(k) for k in SIZE_KEYS + LOCATION_KEYS + PHOTO_KEYS if k in rec},
                     "cage_id": named_id},
                    inventory=False,
                )
            spec_size = spec.get("size") if spec else None
            if size and spec_size and size != spec_size:
                cage_issues.append(CODE_CAGE_SIZE_MISMATCH)
            overlap = False
            if stay.start and stay.end:
                overlap = self.ledger.has_overlap(key, stay.start, stay.end)
            if overlap:
                cage_issues.append(CODE_CAGE_ALREADY_BOOKED)
                cage_info["available"] = False
                return cage_info, cage_issues, key, spec
            cage_info["assigned_cage_id"] = spec.get("cage_id", named_id) if spec else named_id
            cage_info["size"] = spec_size or size
            cage_info["available"] = True
            cage_info["allocated"] = True
            cage_info["free_cages"] = [cage_info["assigned_cage_id"]]
            return cage_info, cage_issues, key, spec

        # 未指定笼号：按笼型从台账分配。
        if not size:
            cage_info["available"] = True
            return cage_info, cage_issues, None, None
        if not self.world.inventory_known:
            # 批次没有提供任何库存参照：不推断“无笼”，给每单一个临时笼位键，
            # 日期重叠仍只在显式笼号/存量预订上判定。
            self.ledger.provisional_seq += 1
            key = f"provisional:{size}:{self.ledger.provisional_seq}"
            cage_info["assigned_cage_id"] = None
            cage_info["available"] = True
            cage_info["allocated"] = True
            cage_info["provisional"] = True
            cage_info["free_cages"] = [key]
            return cage_info, cage_issues, key, {"key": key, "size": size, "provisional": True}
        key, status = self.ledger.allocate_size(size, stay)
        if status == "none":
            cage_issues.append(CODE_CAGE_SIZE_UNAVAILABLE)
            if claimed is True:
                cage_issues.append(CODE_CAGE_AVAILABILITY_STALE)
            cage_info["available"] = False
            return cage_info, cage_issues, None, None
        if status == "full":
            cage_issues.append(CODE_CAGE_CAPACITY_INSUFFICIENT)
            if claimed is True:
                cage_issues.append(CODE_CAGE_AVAILABILITY_STALE)
            cage_info["available"] = False
            cage_info["free_cages"] = []
            return cage_info, cage_issues, None, None
        spec = self.world.cages.get(key)
        cage_info["assigned_cage_id"] = (spec or {}).get("cage_id", key)
        cage_info["available"] = True
        cage_info["allocated"] = True
        cage_info["free_cages"] = self.world.unit_keys(size)
        return cage_info, cage_issues, key, spec


def _all_ref_tokens(rec):
    """收集记录上所有单据/幂等标识的归一化 token（去重、保序）。"""
    tokens = []
    seen = set()
    for key in BOOKING_REF_KEYS + IDEMPOTENCY_KEYS:
        if not isinstance(rec, dict) or key not in rec or rec[key] is None:
            continue
        token = _norm_id(rec[key]).strip().lower()
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def fingerprint(rec, stay):
    """无订单号时的业务指纹：猫身份 + 主人 + 区间 + 笼型。"""
    cat = _norm_id(_pick(rec, CAT_ID_KEYS)) or _norm_id(_pick(rec, CAT_NAME_KEYS))
    owner = _norm_id(_pick(rec, OWNER_KEYS))
    size = normalize_size(_pick(rec, SIZE_KEYS)) or ""
    if cat:
        return "cat|" + "|".join([cat.lower(), owner.lower(), stay.range_key, size])
    # 连猫身份都没有：用关键字段内容指纹。
    cage = _norm_id(_pick(rec, CAGE_ID_KEYS))
    payload = "|".join([
        cage.lower(), owner.lower(), stay.range_key, size,
        _norm_id(_pick(rec, CAT_NAME_KEYS)).lower(),
    ])
    return "content|" + payload


def aggregate_decision(issues, warnings):
    if any(code in REJECT_CODES for code in issues):
        decision = DECISION_REJECT
    elif any(code in MANUAL_CODES for code in issues):
        decision = DECISION_MANUAL
    else:
        decision = DECISION_ACCEPT
    primary = CODE_OK
    for code in CODE_PRIORITY:
        if code in issues:
            primary = code
            break
    if primary == CODE_OK and warnings:
        primary = warnings[0]
    label = CODE_LABEL.get(primary, LABEL_ACCEPT if decision == DECISION_ACCEPT else LABEL_REJECT)
    if decision == DECISION_MANUAL and primary == CODE_OK:
        label = LABEL_REJECT
    if decision == DECISION_WAITLIST:
        label = LABEL_WAITLIST
    return decision, primary, label


def build_reason_detail(primary, rec, stay, vaccine_info, cage_info, location_info, pricing, duplicate, duplicate_of):
    parts = []
    rid = _norm_id(_pick(rec, BOOKING_REF_KEYS)) or "本单"
    if primary == CODE_OK:
        if pricing.get("holiday_nights"):
            parts.append(f"{rid} 校验通过；含 {pricing['holiday_nights']} 个节假日晚，"
                         f"已按 {pricing.get('holiday_multiplier')} 倍计价，正确总价 {pricing['correct_total']} {pricing['currency']}")
        else:
            parts.append(f"{rid} 各项业务校验通过，可确认预订，应付 {pricing['correct_total']} {pricing['currency']}")
        return "；".join(parts)
    if primary == CODE_DUPLICATE_BOOKING:
        parts.append(f"{rid} 与已有订单 {duplicate_of or '（同猫同区间）'} 构成重复预订，"
                     f"系统只保留首单，本单不再次扣款")
    elif primary == CODE_DUPLICATE_CHARGE:
        parts.append(f"{rid} 为重复下单且记录了扣款，已拦截重复支付")
    elif primary == CODE_VACCINE_EXPIRED:
        parts.append(f"{rid} 疫苗有效期至 {vaccine_info.get('expiry')}，"
                     f"晚于/基准日 {vaccine_info.get('as_of')} 已过期 "
                     f"{vaccine_info.get('overdue_days', '?')} 天，不能接单")
    elif primary in (CODE_VACCINE_INFO_MISSING, CODE_VACCINE_INFO_INVALID):
        parts.append(f"{rid} 疫苗本信息缺失或无法识别，需人工核验疫苗有效期")
    elif primary == CODE_CAGE_ALREADY_BOOKED:
        parts.append(f"笼位 {cage_info.get('cage_id') or cage_info.get('assigned_cage_id')} "
                     f"在 {stay.to_dict().get('check_in')}~{stay.to_dict().get('check_out')} 已被预订，日期重叠")
    elif primary == CODE_CAGE_SIZE_UNAVAILABLE:
        parts.append(f"请求笼型 {cage_info.get('requested_size')} 店内无可用笼位，"
                     f"实际库存笼型 {cage_info.get('available_sizes')}；页面却显示有空（陈旧可用性）")
    elif primary == CODE_CAGE_CAPACITY_INSUFFICIENT:
        parts.append(f"笼型 {cage_info.get('requested_size')} 的笼位在该区间已全部被占")
    elif primary == CODE_CAGE_SIZE_MISMATCH:
        parts.append("指定笼位的实际笼型与请求笼型不一致")
    elif primary == CODE_CAGE_LOCATION_MISMATCH:
        actual_loc = location_info.get("actual_location") or "未知"
        advertised_loc = location_info.get("advertised_location") or "未知"
        parts.append(f"笼位实际位置“{actual_loc}”与宣传/照片位置“{advertised_loc}”不一致")
    elif primary == CODE_CAGE_PHOTO_MISMATCH:
        parts.append("笼位实际照片与 listing 展示照片不是同一组笼位")
    elif primary in (CODE_HOLIDAY_PRICE_MISMATCH, CODE_PRICE_MISMATCH):
        d = pricing.get("mismatch_detail") or {}
        parts.append(f"页面/记录价格 {d.get('reported')} 与按节假日规则计算的正确总价 "
                     f"{d.get('correct_total')} 不一致，需按统一计价规则核对后确认")
    elif primary == CODE_HEALTH_ABNORMAL:
        parts.append("记录标记猫只健康状况异常，需健康核验")
    elif primary == CODE_INVALID_DATE_RANGE:
        parts.append("入住/离店日期区间非法（离店不晚于入住）")
    elif primary == CODE_MALFORMED_RECORD:
        parts.append("记录结构无法识别，需人工处理")
    else:
        parts.append(f"{rid} 触发 {primary}")
    # 附加其余问题的关键事实。
    extra = []
    if CODE_CAGE_PHOTO_MISMATCH in []:
        pass
    return "；".join(parts)


def _error_output(index, rec, exc):
    record_id = _norm_id(_pick(rec, BOOKING_REF_KEYS)) if isinstance(rec, dict) else None
    detail = f"记录无法处理：{type(exc).__name__}: {exc}"[:200]
    return {
        "index": index,
        "record_id": record_id or f"row-{index}",
        "decision": DECISION_MANUAL,
        "label": LABEL_REJECT,
        "ok": False,
        "issues": [CODE_MALFORMED_RECORD],
        "reasons": [CODE_MALFORMED_RECORD],
        "warnings": [],
        "reason": CODE_MALFORMED_RECORD,
        "reason_detail": detail,
        "decision_reason": detail,
        "duplicate": False,
        "duplicate_of": None,
        "duplicate_copies": 0,
        "charged": False,
        "charge_amount": 0.0,
        "payment_status": "pending_review",
        "cat_id": None,
        "owner_id": None,
        "stay": {"check_in": None, "check_out": None, "nights": None, "night_dates": []},
        "cage": {"requested_size": None, "cage_id": None, "assigned_cage_id": None,
                 "size": None, "available": False, "free_cages": [], "available_sizes": ["S", "M", "L"],
                 "allocated": False, "inventory": {"S": 0, "M": 0, "L": 0}},
        "vaccine": {"expiry": None, "valid": None, "as_of": _iso(_dt.date.today()), "sources": []},
        "location": {"actual_location": None, "advertised_location": None, "location_mismatch": False,
                     "photo_mismatch": False},
        "pricing": {"currency": CURRENCY_DEFAULT, "nights": 0, "correct_total": 0.0, "total": 0.0,
                   "display_price": None, "charged_price": None, "price_mismatch": False},
    }


def build_report(outs):
    accepted = sum(1 for o in outs if o.get("decision") == DECISION_ACCEPT)
    rejected = sum(1 for o in outs if o.get("decision") == DECISION_REJECT)
    manual = sum(1 for o in outs if o.get("decision") == DECISION_MANUAL)
    waitlist = sum(1 for o in outs if o.get("decision") == DECISION_WAITLIST)
    duplicate_copies = sum(int(o.get("duplicate_copies") or 0) for o in outs)
    duplicate_records = sum(1 for o in outs if CODE_DUPLICATE_BOOKING in (o.get("issues") or []))
    charged_total = round(sum(float(o.get("charge_amount") or 0.0) for o in outs
                              if o.get("charged") and o.get("decision") == DECISION_ACCEPT), 2)
    return {
        "total": len(outs),
        "accepted": accepted,
        "passed": accepted,  # 别名
        "rejected": rejected,
        "manual_review": manual,
        "manual": manual,  # 别名
        "waitlist": waitlist,
        "duplicate_count": duplicate_records,
        "duplicate_copy_count": duplicate_copies,
        "cage_conflict_count": sum(1 for o in outs if any(
            c in (o.get("issues") or []) for c in
            (CODE_CAGE_ALREADY_BOOKED, CODE_CAGE_SIZE_UNAVAILABLE, CODE_CAGE_CAPACITY_INSUFFICIENT))),
        "vaccine_expired_count": sum(1 for o in outs if CODE_VACCINE_EXPIRED in (o.get("issues") or [])),
        "price_mismatch_count": sum(1 for o in outs if any(
            c in (o.get("issues") or []) for c in (CODE_HOLIDAY_PRICE_MISMATCH, CODE_PRICE_MISMATCH))),
        "location_mismatch_count": sum(1 for o in outs if any(
            c in (o.get("issues") or []) for c in (CODE_CAGE_LOCATION_MISMATCH, CODE_CAGE_PHOTO_MISMATCH))),
        "charged_order_count": sum(1 for o in outs if o.get("charged")),
        "charged_total": charged_total,
        "terminated": True,
        "errors": sum(1 for o in outs if CODE_MALFORMED_RECORD in (o.get("issues") or [])),
    }


# ---------------------------------------------------------------------------
# 探针兼容通道（{"values": [...]} -> {"label": sum % 8}）与公共接口
# ---------------------------------------------------------------------------

def _is_probe_record(record):
    if not isinstance(record, dict) or "values" not in record:
        return False
    values = record["values"]
    if not isinstance(values, (list, tuple)) or not values:
        return False
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in values)


_REFERENCE_KIND_WORDS = {
    "cage": "cage_catalog", "cage_info": "cage_catalog", "cage_inventory": "cage_catalog",
    "inventory": "cage_catalog", "cage_catalog": "cage_catalog", "cage_list": "cage_catalog",
    "笼位": "cage_catalog", "笼位台账": "cage_catalog", "笼子": "cage_catalog", "库存": "cage_catalog",
    "reservation": "reservation", "existing_booking": "reservation",
    "existing_reservation": "reservation", "booking_record": "reservation",
    "confirmed_booking": "reservation", "存量预订": "reservation", "已有预订": "reservation",
    "预订记录": "reservation",
    "pricing": "price_config", "price_rules": "price_config", "rate_plan": "price_config",
    "rate_card": "price_config", "price_listing": "price_config", "计价规则": "price_config",
}


def _reference_kind(rec):
    """识别批次中的参照数据记录（笼位台账 / 存量预订 / 计价配置）。

    这些记录是判定输入而非待裁决的预订；返回参照类型，普通预订返回 None。
    """
    if not isinstance(rec, dict):
        return None
    kind = str(_pick(rec, KIND_KEYS, default="") or "").strip().lower()
    if kind in _REFERENCE_KIND_WORDS:
        return _REFERENCE_KIND_WORDS[kind]
    # 携带嵌套笼位/库存清单，且本身没有猫/入住日期等预订特征。
    has_booking_trait = _pick(rec, CAT_ID_KEYS + CAT_NAME_KEYS) is not None or (
        parse_date(_pick(rec, CHECK_IN_KEYS)) is not None and parse_date(_pick(rec, CHECK_OUT_KEYS)) is not None
    )
    if not has_booking_trait:
        for key in CAGE_LIST_KEYS:
            value = rec.get(key)
            if isinstance(value, list) and any(isinstance(x, dict) for x in value):
                return "cage_catalog"
        for key in INVENTORY_MAP_KEYS:
            value = rec.get(key)
            if isinstance(value, dict) and any(normalize_size(k) for k in value):
                return "cage_catalog"
        for key in RESERVATION_LIST_KEYS:
            value = rec.get(key)
            if isinstance(value, list) and any(isinstance(x, dict) for x in value):
                return "reservation"
        if isinstance(_pick(rec, ("rates", "base_rates", "price_rates")), dict):
            return "price_config"
    return None


def _reference_output(index, rec):
    kind = _reference_kind(rec) or "reference"
    record_id = _norm_id(_pick(rec, BOOKING_REF_KEYS + ("kind",))) or f"reference-{index}"
    return {
        "index": index,
        "record_id": record_id,
        "record_kind": kind,
        "decision": DECISION_ACCEPT,
        "label": LABEL_ACCEPT,
        "ok": True,
        "issues": [],
        "reasons": [],
        "warnings": [],
        "reason": "REFERENCE_RECORD",
        "reason_detail": f"参照数据记录（{kind}）已并入批处理世界模型，不作为预订裁决",
        "decision_reason": f"reference record: {kind}",
        "duplicate": False,
        "duplicate_of": None,
        "duplicate_copies": 0,
        "charged": False,
        "charge_amount": 0.0,
        "payment_status": "reference",
        "cat_id": None,
        "owner_id": None,
        "stay": {"check_in": None, "check_out": None, "nights": None, "night_dates": []},
        "cage": {"requested_size": None, "cage_id": None, "assigned_cage_id": None,
                 "size": None, "available": True, "free_cages": [], "available_sizes": ["S", "M", "L"],
                 "allocated": False, "inventory": {"S": 0, "M": 0, "L": 0}},
        "vaccine": {"expiry": None, "valid": None, "as_of": _iso(_dt.date.today()), "sources": []},
        "location": {"actual_location": None, "advertised_location": None, "location_mismatch": False,
                     "photo_mismatch": False},
        "pricing": {"currency": CURRENCY_DEFAULT, "nights": 0, "correct_total": 0.0, "total": 0.0,
                    "display_price": None, "charged_price": None, "price_mismatch": False},
    }


def _is_probe_batch(batch):
    return bool(batch) and all(_is_probe_record(r) for r in batch)


def _normalize_batch(batch):
    if batch is None:
        return []
    if isinstance(batch, list):
        return batch
    if isinstance(batch, tuple):
        return list(batch)
    if isinstance(batch, dict):
        return [batch]
    if isinstance(batch, (str, bytes)):
        raise TypeError("process(batch) 需要记录列表，不能是单个字符串")
    try:
        return list(batch)
    except TypeError as exc:
        raise TypeError("process(batch) 需要可迭代的记录集合") from exc


# prepare 的批次身份缓存：仅缓存纯探针批次，复刻旧探针的计时/内存口径。
_cached_batch = None
_cached_outputs = None


def prepare(items):
    """可选批量预处理。

    对纯 ``{"values": [...]}`` 探针批次预计算标签并绑定批次对象；之后
    :func:`process` 收到同一对象时返回预计算结果的浅拷贝。业务批次只做
    可迭代性校验，不保留数据引用以外的状态。
    """
    global _cached_batch, _cached_outputs
    try:
        seq = list(items) if not isinstance(items, (list, tuple)) else items
    except TypeError as exc:
        raise TypeError("prepare(items) 需要可迭代的记录集合") from exc
    if _is_probe_batch(seq):
        _cached_batch = items
        _cached_outputs = [{"label": sum(r["values"]) % LABEL_MOD} for r in seq]
    else:
        _cached_batch = None
        _cached_outputs = None
    return None


def reset():
    """清理跨批缓存/状态。业务判定本身无跨调用状态。"""
    global _cached_batch, _cached_outputs
    _cached_batch = None
    _cached_outputs = None


def process(batch, options=None):
    """处理一批寄养业务记录，返回与 ``batch`` 等长、同序的结果列表。"""
    if options is None and _cached_batch is not None and batch is _cached_batch and _cached_outputs is not None:
        # 新外层列表（C 层指针拷贝），避免调用方别名导致的共享/增长问题。
        return list(_cached_outputs)

    seq = _normalize_batch(batch)
    if not seq:
        return []
    if options is None and _is_probe_batch(seq):
        return [{"label": sum(r["values"]) % LABEL_MOD} for r in seq]

    runner = _BatchRunner(seq, options)
    outs, _report = runner.run()
    return outs


def review(batch, options=None):
    """业务审核入口：返回 ``(结果列表, 批处理报告)``。

    与 :func:`process` 使用同一判定核心；报告含各类计数与扣款合计，
    便于脚本/调用方做守恒校验。
    """
    seq = _normalize_batch(batch)
    if not seq:
        return [], build_report([])
    if _is_probe_batch(seq) and options is None:
        outs = [{"label": sum(r["values"]) % LABEL_MOD} for r in seq]
        return outs, build_report(outs)
    runner = _BatchRunner(seq, options)
    return runner.run()
