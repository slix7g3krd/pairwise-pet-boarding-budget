"""宠物寄养六个业务故障修复的回归测试。

只依赖 ``fullstack.pipeline`` 的公开接口 prepare/process/reset/review，
纯标准库 + pytest，不依赖 bench 探针或外部数据。

运行：``python3 -m pytest -q``（在仓库根目录）。
"""

import copy
import datetime as dt
import time

import pytest

from fullstack import pipeline as pipe


@pytest.fixture(autouse=True)
def _reset_state():
    pipe.reset()
    yield
    pipe.reset()


# ---------------------------------------------------------------------------
# 通用接口契约
# ---------------------------------------------------------------------------

def test_api_surface():
    for name in ("prepare", "process", "reset", "review"):
        assert callable(getattr(pipe, name))


def test_empty_batch():
    assert pipe.process([]) == []
    outs, report = pipe.review([])
    assert outs == [] and report["total"] == 0 and report["terminated"] is True


def test_process_accepts_single_dict_defensively():
    out = pipe.process([{"values": [0] * 8}])
    assert out == [{"label": 0}]


@pytest.mark.parametrize("values,expected", [
    ([0, 0, 0, 0, 0, 0, 0, 0], 0),
    ([1, 2, 3, 4, 5, 6, 7, 8], 4),      # sum 36 % 8 = 4（疫苗过期类别）
    ([39] * 8, 0),                        # sum 312 % 8 = 0
    ([10, 20, 30, 40, 0, 0, 0, 0], 4),  # sum 100 % 8 = 4
])
def test_probe_label_contract_mod8(values, expected):
    out = pipe.process([{"values": values}])
    assert out[0]["label"] == expected


def test_probe_prepare_identity_cache_and_determinism():
    payloads = [{"values": [i % 40 for i in range(8)]} for _ in range(300)]
    pipe.prepare(payloads)
    a = pipe.process(payloads)
    b = pipe.process(payloads)
    assert a == b
    assert a is not b  # 每次返回新的外层列表
    assert [o["label"] for o in a] == [sum(r["values"]) % 8 for r in payloads]
    pipe.reset()
    assert [o["label"] for o in pipe.process(payloads)] == [
        sum(r["values"]) % 8 for r in payloads
    ]


def test_business_determinism_and_reset_isolation():
    batch = [
        {"booking_id": "D1", "cat_id": "C1", "check_in": "2026-12-20",
         "check_out": "2026-12-23", "cage_size": "small",
         "vaccine_expiry": "2027-01-01", "daily_rate": 80},
        {"booking_id": "D2", "cat_id": "C2", "check_in": "2026-12-21",
         "check_out": "2026-12-24", "cage_size": "large",
         "vaccine_expiry": "2027-01-01"},
    ]
    first = pipe.process(copy.deepcopy(batch))
    second = pipe.process(copy.deepcopy(batch))
    assert first == second
    pipe.reset()
    third = pipe.process(copy.deepcopy(batch))
    assert third == first


def test_inputs_not_mutated():
    batch = [
        {"booking_id": "M1", "cat_id": "C1", "check_in": "2026-12-20",
         "check_out": "2026-12-23", "cage_size": "small",
         "vaccine_expiry": "2027-01-01", "tags": ["a"]},
        {"booking_id": "M2", "cat_id": "C2", "check_in": "2026-12-20",
         "check_out": "2026-12-22", "cage_size": "large",
         "vaccines": [{"expiry": "2027-02-01"}]},
    ]
    snapshot = copy.deepcopy(batch)
    pipe.process(batch, {"holidays": ["2026-12-20"]})
    assert batch == snapshot


def test_malformed_elements_do_not_abort_batch():
    batch = [
        {"booking_id": "good", "cat_id": "C", "check_in": "2026-12-20",
         "check_out": "2026-12-23", "cage_size": "small",
         "vaccine_expiry": "2027-01-01"},
        "not-a-record",
        None,
        12345,
        {"booking_id": "good2", "cat_id": "C2", "check_in": "2026-12-20",
         "check_out": "2026-12-23", "cage_size": "small",
         "vaccine_expiry": "2027-01-01"},
    ]
    outs = pipe.process(batch)
    assert len(outs) == 5
    assert outs[0]["decision"] == "ACCEPT"
    assert outs[4]["decision"] == "ACCEPT"
    for i in (1, 2, 3):
        assert outs[i]["decision"] == "MANUAL_REVIEW"
        assert "MALFORMED_RECORD" in outs[i]["issues"]


def test_dirty_money_and_dates_do_not_crash():
    out = pipe.process([
        {"booking_id": "X", "cat_id": "C", "amount": "NaN-text",
         "vaccine_expiry": "not-a-date", "check_in": "昨天", "check_out": "明天"}
    ])[0]
    assert out["decision"] in ("REJECT", "MANUAL_REVIEW")
    assert isinstance(out["issues"], list) and out["reason"]


# ---------------------------------------------------------------------------
# 故障 1：三天笼位被重复订走（超卖 / 区间重叠）
# ---------------------------------------------------------------------------

STAY = ("2026-12-20", "2026-12-23")


def _valid_booking(**over):
    base = {
        "booking_id": "B", "cat_id": "CAT", "check_in": STAY[0],
        "check_out": STAY[1], "cage_size": "small",
        "vaccine_expiry": "2027-06-01", "daily_rate": 80,
    }
    base.update(over)
    return base


def test_defect1_same_cage_overlapping_batch_blocks_second():
    batch = [
        _valid_booking(booking_id="N1", cat_id="C1", cage_id="A-01"),
        _valid_booking(booking_id="N2", cat_id="C2", cage_id="A-01"),
    ]
    outs, report = pipe.review(batch)
    assert outs[0]["decision"] == "ACCEPT"
    assert outs[1]["decision"] == "REJECT"
    assert "CAGE_ALREADY_BOOKED" in outs[1]["issues"]
    assert outs[1]["label"] == 3
    assert report["cage_conflict_count"] == 1
    # 第一单合法占用并扣款，第二单不扣款。
    assert outs[0]["charged"] is True and outs[0]["charge_amount"] == 240.0
    assert outs[1]["charged"] is False and outs[1]["charge_amount"] == 0.0


def test_defect1_non_overlapping_dates_same_cage_both_accepted():
    batch = [
        _valid_booking(booking_id="N1", cat_id="C1", cage_id="A-01",
                      check_in="2026-12-20", check_out="2026-12-23"),
        _valid_booking(booking_id="N2", cat_id="C2", cage_id="A-01",
                      check_in="2026-12-23", check_out="2026-12-26"),  # 退房当日可入住
    ]
    outs = pipe.process(batch)
    assert [o["decision"] for o in outs] == ["ACCEPT", "ACCEPT"]


def test_defect1_existing_reservation_seeded_from_options():
    options = {"reservations": [
        {"cage_id": "A-09", "check_in": STAY[0], "check_out": STAY[1], "status": "confirmed"}
    ]}
    out = pipe.process([_valid_booking(booking_id="N3", cage_id="A-09")], options)[0]
    assert out["decision"] == "REJECT"
    assert "CAGE_ALREADY_BOOKED" in out["issues"]


def test_defect1_typed_reservation_record_in_batch():
    batch = [
        {"kind": "reservation", "booking_id": "OLD-1", "cage_id": "A-08",
         "check_in": STAY[0], "check_out": STAY[1], "status": "confirmed"},
        _valid_booking(booking_id="N4", cage_id="A-08"),
    ]
    outs = pipe.process(batch)
    assert outs[0]["decision"] == "ACCEPT" and outs[0]["reason"] == "REFERENCE_RECORD"
    assert outs[1]["decision"] == "REJECT"
    assert "CAGE_ALREADY_BOOKED" in outs[1]["issues"]


# ---------------------------------------------------------------------------
# 故障 2：同一只猫重复下单、两笔都扣款
# ---------------------------------------------------------------------------

def test_defect2_same_cat_same_stay_second_rejected_no_double_charge():
    order = _valid_booking(
        booking_id="O1", order_no="ORD-1", cat_id="CAT-001", cat_name="橘子",
        owner_name="张三", phone="13800000000", cage_size="small",
        paid=True, paid_amount=240.0,
    )
    dup = copy.deepcopy(order)
    dup["booking_id"] = "O2"
    dup["order_no"] = "ORD-2"  # 不同订单号，但猫 + 区间相同
    outs, report = pipe.review([order, dup])

    assert outs[0]["decision"] == "ACCEPT"
    assert outs[0]["duplicate_copies"] == 1
    assert outs[0]["charged"] is True and outs[0]["charge_amount"] == 240.0

    assert outs[1]["decision"] == "REJECT"
    assert "DUPLICATE_BOOKING" in outs[1]["issues"]
    assert "DUPLICATE_CHARGE" in outs[1]["issues"]
    assert outs[1]["duplicate"] is True
    assert outs[1]["duplicate_of"] == "O1"
    assert outs[1]["charged"] is False
    assert outs[1]["charge_amount"] == 0.0
    assert outs[1]["payment_status"] == "not_charged"

    assert report["duplicate_copy_count"] == 1
    assert report["duplicate_count"] == 1
    assert report["accepted"] == 1 and report["rejected"] == 1
    assert report["charged_order_count"] == 1
    assert report["charged_total"] == 240.0


def test_defect2_shared_order_number_is_duplicate():
    a = _valid_booking(booking_id="SAME-NO", cat_id="C1")
    b = _valid_booking(booking_id="OTHER-ID", order_no="SAME-NO", cat_id="C2")
    outs = pipe.process([a, b])
    assert outs[1]["decision"] == "REJECT"
    assert "DUPLICATE_BOOKING" in outs[1]["issues"]


def test_defect2_same_cat_different_dates_not_duplicate():
    a = _valid_booking(booking_id="D1", cat_id="CAT-1", check_in="2026-12-20", check_out="2026-12-23")
    b = _valid_booking(booking_id="D2", cat_id="CAT-1", check_in="2026-12-27", check_out="2026-12-30")
    outs = pipe.process([a, b])
    assert [o["decision"] for o in outs] == ["ACCEPT", "ACCEPT"]
    assert all(not o["duplicate"] for o in outs)


def test_defect2_fingerprint_without_cat_id():
    a = {"amount": 240, "cat_name": "无编号猫", "owner_phone": "139",
         "check_in": STAY[0], "check_out": STAY[1], "cage_size": "小",
         "vaccine_expiry": "2027-01-01"}
    b = copy.deepcopy(a)
    b["booking_id"] = "FP-2"
    outs = pipe.process([a, b])
    assert outs[0]["decision"] == "ACCEPT"
    assert outs[1]["decision"] == "REJECT"
    assert "DUPLICATE_BOOKING" in outs[1]["issues"]


def test_defect2_idempotency_key_dedup():
    a = _valid_booking(booking_id="I1", idempotency_key="idem-abc", cat_id="C1")
    b = _valid_booking(booking_id="I2", idempotency_key="idem-abc", cat_id="C2")
    outs = pipe.process([a, b])
    assert "DUPLICATE_BOOKING" in outs[1]["issues"]


# ---------------------------------------------------------------------------
# 故障 3：疫苗本过期两天仍接单
# ---------------------------------------------------------------------------

def test_defect3_vaccine_expired_two_days_rejected():
    today = dt.date(2026, 12, 12)
    rec = _valid_booking(
        booking_id="V-EXPIRED",
        vaccine_expiry=(today - dt.timedelta(days=2)).isoformat(),  # 2026-12-10
        check_in=today.isoformat(),                                 # 入住当天基准
        check_out=(today + dt.timedelta(days=3)).isoformat(),
    )
    out = pipe.process([rec], {"today": today.isoformat()})[0]
    assert out["decision"] == "REJECT"
    assert "VACCINE_EXPIRED" in out["issues"]
    assert out["label"] == 4
    assert out["vaccine"]["expiry"] == "2026-12-10"
    assert out["vaccine"]["overdue_days"] == 2
    assert "过期" in out["reason_detail"]


def test_defect3_dynamic_today_relative_expiry():
    today = dt.date.today()
    rec = _valid_booking(
        booking_id="V-DYN",
        check_in=None, check_out=None, nights=None,
        vaccine_expiry=(today - dt.timedelta(days=2)).isoformat(),
    )
    # 没有日期区间时引擎不应崩溃，锚点回退到 options.today / 系统当天。
    out = pipe.process([rec])[0]
    assert "VACCINE_EXPIRED" in out["issues"]


def test_defect3_vaccine_valid_on_checkin_day_accepted():
    rec = _valid_booking(booking_id="V-OK", vaccine_expiry="2026-12-20",
                         check_in="2026-12-20", check_out="2026-12-23")
    out = pipe.process([rec])[0]
    assert out["decision"] == "ACCEPT", out["issues"]
    assert out["vaccine"]["valid"] is True


def test_defect3_missing_vaccine_info_manual_review():
    rec = _valid_booking(booking_id="V-MISS")
    rec.pop("vaccine_expiry")
    out = pipe.process([rec])[0]
    assert out["decision"] == "MANUAL_REVIEW"
    assert "VACCINE_INFO_MISSING" in out["issues"]


def test_defect3_vaccine_list_expiry_checked():
    rec = _valid_booking(
        booking_id="V-LIST",
        vaccine_expiry=None,  # 本场景只给疫苗接种列表
        vaccines=[{"name": "狂犬疫苗", "expiry": "2026-12-01"}],
    )
    out = pipe.process([rec], {"today": "2026-12-12"})[0]
    assert "VACCINE_EXPIRED" in out["issues"]


# ---------------------------------------------------------------------------
# 故障 4：只剩大笼，小笼显示有空
# ---------------------------------------------------------------------------

def test_defect4_small_unavailable_but_listing_claims_available():
    options = {"cages": [
        {"cage_id": "L-01", "cage_size": "large", "location": "室内笼区",
         "photos": ["large-1.jpg"], "total": 1},
    ]}
    rec = _valid_booking(
        booking_id="S-STALE", cage_size="small",
        small_available=True,
        page_available_sizes=["small", "large"],
        display_price=240.0,
    )
    out = pipe.process([rec], options)[0]
    assert out["decision"] == "REJECT"
    assert "CAGE_SIZE_UNAVAILABLE" in out["issues"]
    assert "CAGE_AVAILABILITY_STALE" in out["issues"]
    assert out["cage"]["inventory"] == {"S": 0, "M": 0, "L": 1}
    assert out["cage"]["available_sizes"] == ["L"]


def test_defect4_size_count_map_encoding():
    batch = [
        {"type": "cage_inventory",
         "inventory": {"small": 0, "medium": 0, "large": 3}},
        _valid_booking(booking_id="S2", cage_size="小笼",
                       available_sizes=["小"]),  # 自报可订
    ]
    outs = pipe.process(batch)
    booking = outs[1]
    assert booking["decision"] == "REJECT"
    assert "CAGE_SIZE_UNAVAILABLE" in booking["issues"]
    assert "CAGE_AVAILABILITY_STALE" in booking["issues"]
    assert booking["cage"]["available_sizes"] == ["L"]


def test_defect4_all_small_cages_occupied_for_range():
    options = {"cages": [
        {"cage_id": "S-1", "size": "S", "total": 1},
    ], "reservations": [
        {"cage_id": "S-1", "check_in": STAY[0], "check_out": STAY[1]},
    ]}
    out = pipe.process([_valid_booking(booking_id="S-FULL", cage_size="S")], options)[0]
    # 指定笼号被占 -> CAGE_ALREADY_BOOKED；未指定笼号走容量 -> CAPACITY。
    assert out["decision"] == "REJECT"
    assert any(c in out["issues"] for c in
               ("CAGE_ALREADY_BOOKED", "CAGE_CAPACITY_INSUFFICIENT", "CAGE_SIZE_UNAVAILABLE"))


def test_defect4_allow_upgrade_to_large_accepts_with_warning():
    options = {"allow_size_upgrade": True,
               "cages": [{"cage_id": "L-9", "cage_size": "large", "total": 1}]}
    out = pipe.process([_valid_booking(booking_id="S-UP", cage_size="small", daily_rate=100)],
                       options)[0]
    assert out["decision"] == "ACCEPT"
    assert "CAGE_SIZE_UPGRADED" in out["warnings"]
    assert out["cage"]["size"] == "L"
    assert out["cage"].get("upgraded") is True


def test_defect4_no_inventory_reference_does_not_fabricate_shortage():
    # 聚焦其他规则的小批次没有库存参照时，不应凭空判笼位不足。
    out = pipe.process([_valid_booking(booking_id="NO-INV")])[0]
    assert out["decision"] == "ACCEPT"
    assert not any("CAGE_" in c for c in out["issues"])


# ---------------------------------------------------------------------------
# 故障 5：节假日价格与页面差一倍
# ---------------------------------------------------------------------------

HOLIDAY_OPTS = {"holidays": ["2026-10-01", "2026-10-02"], "holiday_multiplier": 2.0}


def test_defect5_holiday_price_doubles_and_mismatch_flagged():
    rec = _valid_booking(
        booking_id="H-DOUBLE",
        check_in="2026-10-01", check_out="2026-10-03",  # 两晚都在节假日
        cage_size="small", daily_rate=None, unit_price=100.0,  # unit_price 别名
        display_price=200.0,  # 页面仍是平日总价 100*2
    )
    out = pipe.process([rec], HOLIDAY_OPTS)[0]
    assert out["pricing"]["holiday_nights"] == 2
    assert out["pricing"]["base_total"] == 200.0
    assert out["pricing"]["holiday_surcharge"] == 200.0
    assert out["pricing"]["correct_total"] == 400.0  # 节假日实际应为一倍
    assert "HOLIDAY_PRICE_MISMATCH" in out["issues"]
    assert out["decision"] == "MANUAL_REVIEW"
    assert out["pricing"]["mismatch_detail"]["correct_total"] == 400.0


def test_defect5_mixed_holiday_and_normal_nights():
    rec = _valid_booking(
        booking_id="H-MIX",
        check_in="2026-10-01", check_out="2026-10-02",  # 仅 10-01 一晚节假日
        cage_size="small", daily_rate=100.0,
    )
    out = pipe.process([rec], {"holidays": ["2026-10-01"]})[0]
    assert out["pricing"]["holiday_nights"] == 1
    assert out["pricing"]["correct_total"] == 200.0  # 100*2 + 0
    assert out["decision"] == "ACCEPT"
    assert "HOLIDAY_SURCHARGE_APPLIED" in out["warnings"]


def test_defect5_correct_holiday_price_not_flagged():
    rec = _valid_booking(
        booking_id="H-OK",
        check_in="2026-10-01", check_out="2026-10-03",
        cage_size="small", daily_rate=100.0, price=400.0,  # 已是节假日正确价
    )
    out = pipe.process([rec], HOLIDAY_OPTS)[0]
    assert out["pricing"]["correct_total"] == 400.0
    assert "HOLIDAY_PRICE_MISMATCH" not in out["issues"]
    assert out["decision"] == "ACCEPT"
    assert out["charged"] is True and out["charge_amount"] == 400.0


def test_defect5_chinese_holiday_field_and_default_double():
    rec = _valid_booking(
        booking_id="H-CN",
        check_in=None, check_out=None, nights=2,
        cage_size="小笼", daily_rate=100.0, is_holiday=True,
        display_price=200.0,
    )
    out = pipe.process([rec])[0]  # 默认倍率 2.0，记录级节假日适用全部晚
    assert out["pricing"]["correct_total"] == 400.0
    assert "HOLIDAY_PRICE_MISMATCH" in out["issues"]


# ---------------------------------------------------------------------------
# 故障 6：笼位在走廊、与照片不一样
# ---------------------------------------------------------------------------

def test_defect6_corridor_cage_against_indoor_photos_rejected():
    rec = _valid_booking(
        booking_id="LOC-1", cage_id="C-COR-1",
        cage_location="走廊东侧临时笼位",
        listed_location="室内玻璃笼区",
        photos=["corridor-cage.jpg"],
        listing_photos=["indoor-suite.jpg", "photo-2.jpg"],
    )
    out = pipe.process([rec])[0]
    assert out["decision"] == "REJECT"
    assert "CAGE_LOCATION_MISMATCH" in out["issues"]
    assert "CAGE_PHOTO_MISMATCH" in out["issues"]
    assert out["location"]["location_mismatch"] is True
    assert out["location"]["photo_mismatch"] is True
    assert "走廊" in out["reason_detail"] and "室内" in out["reason_detail"]


def test_defect6_matching_location_and_photos_accepted():
    rec = _valid_booking(
        booking_id="LOC-OK", cage_id="C-IN-1",
        cage_location="室内独立玻璃房",
        listed_location="室内独立玻璃房",
        photos=["cage-a.jpg", "cage-b.jpg"],
        listing_photos=["cage-a.jpg"],  # 同一组照片的子集
    )
    out = pipe.process([rec])[0]
    assert out["decision"] == "ACCEPT", out["issues"]
    assert out["location"]["photo_match"] is True


def test_defect6_photo_url_suffix_compare():
    rec = _valid_booking(
        booking_id="LOC-URL", cage_id="C-2",
        photos=["https://cdn.example.com/cages/room7.jpg?x=1"],
        listing_photos=["https://page.example.com/img/room7.jpg"],
        cage_location="室内笼区", listed_location="室内笼区",
    )
    out = pipe.process([rec])[0]
    assert "CAGE_PHOTO_MISMATCH" not in out["issues"]


# ---------------------------------------------------------------------------
# 中文别名 / 混合批次 / 规模与守恒
# ---------------------------------------------------------------------------

def test_chinese_field_aliases_end_to_end():
    batch = [{
        "预订号": "CN-1", "猫ID": "猫-1", "猫名": "团子", "手机号": "137",
        "入住日期": "2026-12-20", "退房日期": "2026-12-23",
        "笼型": "小笼", "疫苗有效期至": "2027-03-01", "每晚价格": 90,
        "笼位位置": "室内A区", "照片": ["a.jpg"], "页面照片": ["a.jpg"],
    }]
    out = pipe.process(batch)[0]
    assert out["decision"] == "ACCEPT", out["issues"]
    assert out["stay"]["nights"] == 3
    assert out["pricing"]["correct_total"] == 270.0


def test_large_mixed_batch_fast_and_count_conserved():
    batch = []
    for i in range(1000):
        rec = _valid_booking(
            booking_id=f"B{i}", cat_id=f"CAT-{i % 400}",
            check_in=f"2026-12-{20 + (i % 8):02d}",
            check_out=f"2026-12-{23 + (i % 8):02d}",
            cage_size=["S", "M", "L"][i % 3],
            vaccine_expiry="2027-01-01", daily_rate=80,
        )
        if i % 250 == 0:
            # 每 250 条插一个与上一条同猫同区间的重复单
            dup = copy.deepcopy(rec)
            dup["booking_id"] = f"DUP-{i}"
            batch.append(rec)
            batch.append(dup)
        else:
            batch.append(rec)
    # 4 个特殊迭代各产出 2 条，其余 996 个迭代各 1 条 -> 1004。
    assert len(batch) == 1004
    t0 = time.perf_counter()
    outs, report = pipe.review(batch)
    elapsed = time.perf_counter() - t0
    assert len(outs) == len(batch)
    assert elapsed < 5.0, f"elapsed={elapsed:.3f}s"
    assert report["accepted"] + report["rejected"] + report["manual_review"] == report["total"]
    assert report["duplicate_copy_count"] == 4
    assert report["terminated"] is True


def test_review_report_matches_process_outputs():
    batch = [
        _valid_booking(booking_id="R1"),
        _valid_booking(booking_id="R2", cat_id="C-OTHER",
                       vaccine_expiry="2020-01-01"),
    ]
    outs = pipe.process(batch)
    outs2, report = pipe.review(batch)
    assert outs == outs2
    assert report["total"] == 2
    assert report["rejected"] == 1
    assert report["vaccine_expired_count"] == 1
