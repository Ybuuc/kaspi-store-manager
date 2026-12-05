"""Local numeric tools: explicit costs and dated observations, never shop writes."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import json

from kaspibot.models import db, KaspiOrderSync, StockMovement

SHOP_ZONE = timezone(timedelta(hours=5), 'UTC+05:00')
COST_FIELDS = {'unit_cost', 'delivery', 'packaging', 'other_cost', 'commission_pct', 'tax_pct', 'margin_pct'}


def price_quote(product, params):
    if set(params) != COST_FIELDS | {'sku'}:
        raise ValueError('Укажите все затраты и ставки явно. Неизвестные значения нельзя заменять нулём.')
    values = {}
    for key in COST_FIELDS:
        value = params[key]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or len(str(value)) > 64:
            raise ValueError('Затраты и ставки должны быть конечными неотрицательными числами.')
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise ValueError('Затраты и ставки должны быть числами.') from None
        if not number.is_finite() or not 0 <= number <= 100000000:
            raise ValueError('Затраты и ставки должны быть конечными неотрицательными числами.')
        values[key] = number
    fees = values['commission_pct'] + values['tax_pct']
    margin = values['margin_pct']
    if fees + margin >= 100:
        raise ValueError('Сумма комиссии, налога и целевой маржи должна быть меньше 100%.')
    fixed = sum(values[k] for k in ('unit_cost', 'delivery', 'packaging', 'other_cost'))
    if fixed <= 0:
        raise ValueError('Подтвердите положительную себестоимость. Расчёт по нулевой себестоимости недоступен.')
    break_even = (fixed / (1-fees/100)).quantize(Decimal('1'), rounding=ROUND_CEILING)
    suggested = (fixed / (1-(fees+margin)/100)).quantize(Decimal('1'), rounding=ROUND_CEILING)
    contribution = suggested*(1-fees/100)-fixed
    return dict(sku=product.sku, name=product.name, currency='KZT',
                inputs={k:str(v) for k,v in values.items()}, fixed_cost=str(fixed),
                break_even=str(break_even), suggested_price=str(suggested),
                contribution=str(contribution.quantize(Decimal('.01'))),
                formula='(unit_cost + delivery + packaging + other_cost) / (1 - (commission_pct + tax_pct + margin_pct)/100)',
                notice='Расчёт по введённым затратам на единицу товара. Маржа — доля цены. Это не подтверждение рыночной цены или чистой прибыли; цена магазина не изменена.')


def daily_summary(day=None, now=None):
    now = now or datetime.now(timezone.utc)
    local_day = datetime.strptime(day, '%Y-%m-%d').date() if day else now.astimezone(SHOP_ZONE).date()
    start = datetime.combine(local_day, datetime.min.time(), SHOP_ZONE).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    statuses, codes = Counter(), set()
    amount, lines, unknown_dates = Decimal(0), 0, 0
    # No sample cap: a daily total must not silently describe only a sample.
    for row in KaspiOrderSync.query.yield_per(200):
        try:
            raw = json.loads(row.raw_json or '{}')
            if not isinstance(raw, dict) or raw.get('source') != 'kaspi_api':
                continue
            attrs = (raw.get('order') or {}).get('attributes') or {}
            stamp = attrs.get('creationDate')
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
                unknown_dates += 1
                continue
            created = datetime.fromtimestamp(stamp/1000, timezone.utc)
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            unknown_dates += 1
            continue
        if not start <= created < end:
            continue
        lines += 1
        if row.order_code not in codes:
            statuses[row.detailed_status or row.status_text or 'UNKNOWN'] += 1
            codes.add(row.order_code)
        amount += Decimal(str(row.sale_sum))
    moves = db.session.query(StockMovement.kind, db.func.count(StockMovement.id),
                            db.func.sum(StockMovement.qty_change)).filter(
        StockMovement.created_at >= start.replace(tzinfo=None),
        StockMovement.created_at < end.replace(tzinfo=None)).group_by(StockMovement.kind).all()
    from kaspibot.services.management_assistant import snapshot
    facts, _ = snapshot()
    return dict(day=local_day.isoformat(), timezone='UTC+05:00', generated_at=now.isoformat(),
                orders_created=dict(count=len(codes), lines=lines, statuses=dict(statuses), amount=str(amount)),
                undated_api_lines=unknown_dates,
                local_movements=[dict(kind=k, count=n, quantity=q) for k,n,q in moves],
                catalog_offers=facts['catalog_offers'], catalog_date=facts['catalog_date'],
                confirmed_local_products=facts['confirmed_local_products'],
                unconfirmed_local_products=facts['unconfirmed_local_products'], channels=facts['channels'],
                profit=None, notice='Заказы отобраны по дате создания, статусы — последние сохранённые наблюдения. Сумма не равна выручке за день завершения или прибыли. Пустой результат не доказывает отсутствие заказов в кабинете. Склад и свежесть источников показаны отдельно.')
