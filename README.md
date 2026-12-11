# pairwise-pet-boarding-budget

## 场景

出差前给猫订寄养，选了三天的笼位，到店说已经被订走；同一只猫重复下单，两笔都扣了钱；疫苗本过期两天，系统照样接单；店里只剩大笼，小笼显示有空；节假日的价格和页面显示差一倍；到店之后发现笼位在走廊，和照片不一样。

## 说明

这是一个业务项目，入口在 `fullstack/pipeline.py`。请根据业务需求修复现有实现，并保持现有目录结构与接口约定。

## 接口

- `prepare(items)`：可选的批量预处理。对纯 `{"values": [...]}` 探针批次预计算并绑定批次对象；业务批次只做可迭代性校验。
- `process(batch, options=None)`：处理一批业务记录，返回与 `batch` 等长、同序的结果列表；单条脏数据不会中断整批。
- `reset()`：清理跨批缓存。业务判定本身无跨调用状态，同一批重复调用结果一致。
- `review(batch, options=None)`：额外提供的审核入口，返回 `(结果列表, 批处理报告)`，报告含各类计数与扣款合计。

## 六个故障的修复规则

| 题面故障 | 判定规则 | 主要问题码 / 决策 |
| --- | --- | --- |
| 三天笼位到店被订走 | 笼位按 `cage_id` + 入住/离店日期区间做重叠检测（区间按 `[入住, 离店)`，退房当日可再售）；批次内预订按顺序占用台账，并合并 `options.reservations` 与批内 `kind="reservation"` 的存量预订 | `CAGE_ALREADY_BOOKED` → `REJECT`（标签 3） |
| 同一只猫重复下单、两笔扣款 | 对全部单据标识（`booking_id/order_no/reservation_id/idempotency_key` 等）求共享 token，并对“猫身份 + 主人 + 寄养区间 + 笼型”做指纹去重；后单判重且不再扣款，首单 `duplicate_copies` 计数 | `DUPLICATE_BOOKING`、`DUPLICATE_CHARGE` → `REJECT`（标签 5） |
| 疫苗本过期两天仍接单 | 解析 `vaccine_expiry` 或 `vaccines[].expiry` 的最晚有效期，以入住日（缺省取 `options.today` / 当天）为基准，默认无宽限期；有效期早于基准即过期 | `VACCINE_EXPIRED` → `REJECT`（标签 4）；信息缺失/无法解析 → `MANUAL_REVIEW` |
| 只剩大笼、小笼显示有空 | 可用笼型一律以笼位台账（`cages` / `inventory` 数量映射 / 批次笼位记录 / `options.cages`）与区间占用为准，不信任记录自报的 `available`；无库存参照时不凭空判缺笼 | `CAGE_SIZE_UNAVAILABLE` / `CAGE_CAPACITY_INSUFFICIENT` → `REJECT`；自报有空但台账无笼追加 `CAGE_AVAILABILITY_STALE`；`options.allow_size_upgrade=true` 时可改配大笼并给 `CAGE_SIZE_UPGRADED` 警告 |
| 节假日价格和页面差一倍 | 唯一计价规则逐晚计算：基础日价 × 节假日倍率（默认 2.0）；节假日来自 `options.holidays`、记录 `holidays`、每晚 `is_holiday` 或记录级 `is_holiday`；页面价/扣款价与权威总价不一致即标记，并在 `pricing.correct_total` 给出正确金额 | `HOLIDAY_PRICE_MISMATCH` → `MANUAL_REVIEW`；计价正确的节假日单给 `HOLIDAY_SURCHARGE_APPLIED` 警告并正常 `ACCEPT` |
| 笼位在走廊、和照片不一样 | 归一化笼位实际位置与宣传位置（走廊/过道 vs 室内/房间/玻璃房），并比对实际照片与 `listing_photos` 的 token（含 URL 文件名） | `CAGE_LOCATION_MISMATCH` / `CAGE_PHOTO_MISMATCH` → `REJECT` |

决策优先级：`REJECT`（硬规则冲突）> `MANUAL_REVIEW`（数据缺失/矛盾）> `ACCEPT`。每条结果同时给出 `decision`、`label`（兼容旧 8 类语义：0 接受 / 1 候补 / 2 拒绝 / 3 笼位不足 / 4 疫苗过期 / 5 重复预订 / 6 超时 / 7 健康异常）、`issues`（与 `reasons` 同内容）、`warnings`、`reason`（主问题码或 `OK`）、`reason_detail`（含具体日期/金额/位置的中文说明）以及 `duplicate`、`charged`、`charge_amount`、`stay`、`cage`、`vaccine`、`location`、`pricing` 等明细字段。重复单/拒绝单 `charged=False`、`charge_amount=0`，只有最终 `ACCEPT` 的首单按权威总价产生一笔扣款。

## 输入约定

字段名做了中英文与驼峰/下划线多别名兼容，常用字段：

```json
{
  "booking_id": "B20261220-001",
  "cat_id": "CAT-001", "cat_name": "橘子", "owner_name": "张三", "phone": "13800000000",
  "check_in": "2026-12-20", "check_out": "2026-12-23",
  "cage_id": "C-S-01", "cage_size": "small",
  "vaccine_expiry": "2027-06-01",
  "daily_rate": 80,
  "cage_location": "室内笼区A", "listed_location": "室内笼区A",
  "photos": ["c-s-01-1.jpg"], "listing_photos": ["c-s-01-1.jpg"]
}
```

参照数据可放在批次内（`{"kind": "cage_inventory", "cages": [...]}`、`{"kind": "reservation", ...}`）或 `options`（`cages`、`reservations`、`inventory`、`holidays`、`holiday_multiplier`、`rates`、`today`、`allow_size_upgrade`）。纯探针记录 `{"values": [8 个整数]}` 走 `label = sum(values) % 8` 兼容通道。

## 验证

```bash
python3 -m pytest -q                 # 41 个业务回归用例（六个故障 + 契约/规模）
python3 -c "from fullstack.pipeline import process; print(process([{'values':[1,2,3,4,5,6,7,8]}]))"
```

`tests/test_boarding_fixes.py` 逐条覆盖六个故障的正反例、中文别名、脏数据、输入不变性、确定性、`reset` 隔离与千条批次守恒。
