"""Read-only, bounded presentation of immutable audit values; raw payloads stay private."""
import json
from decimal import Decimal, InvalidOperation

ACTION_LABELS = {'assistant_action': 'Действие помощника', 'low_stock_threshold': 'Порог остатка', 'inventory_source': 'Подтверждение остатка', 'image_url': 'Изменение фото', 'create': 'Создание товара', 'edit': 'Изменение карточки', 'update': 'Обновление товара',
                 'price': 'Изменение цены', 'stock_qty': 'Изменение остатка', 'threshold': 'Порог остатка',
                 'archive': 'Архивирование', 'restore': 'Восстановление', 'stock': 'Изменение остатка',
                 'name': 'Изменение названия', 'sku': 'Изменение SKU', 'purchase_price': 'Изменение закупочной цены'}
FIELDS = {'image_url': 'Фото товара', 'name': 'Название', 'sku': 'SKU', 'category_name': 'Категория', 'category': 'Категория',
          'price_cents': 'Цена', 'current_price': 'Цена Kaspi', 'stock_qty': 'Остаток',
          'reserved_qty': 'Резерв', 'onway_qty': 'В пути', 'purchase_price': 'Закупочная цена',
          'low_stock_threshold': 'Порог остатка', 'inventory_source': 'Источник учёта',
          'archived_at': 'Архив', 'is_active': 'Активность'}


def snapshot(value, action):
    if value is None:
        return {}
    text = str(value)
    if len(text) > 1024 * 1024:
        return {}
    if action in FIELDS:
        return {action: text}
    if action in ('price', 'stock_qty', 'stock', 'threshold'):
        return {dict(price='price_cents', stock_qty='stock_qty', stock='stock_qty', threshold='low_stock_threshold')[action]: text}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return {key: parsed[key] for key in FIELDS if key in parsed and not isinstance(parsed[key], (dict, list))}
    except (ValueError, TypeError):
        pass
    if action == 'create' and '|' not in text:
        return {'name': text}
    if action in ('create', 'edit'):
        parts = text.rsplit('|', 4)
        if len(parts) == 5:
            return dict(zip(('name', 'sku', 'category_name', 'price_cents', 'stock_qty'), parts))
    if action in ('archive', 'restore'):
        return {'archived_at': text}
    return {}


def display(value, field):
    if value is None or value == '':
        return '—'
    if field == 'price_cents':
        try:
            if len(str(value)) > 24:
                return '—'
            amount = Decimal(str(value))
            if not amount.is_finite() or amount.copy_abs() > 9223372036854775807:
                return '—'
            return f'{amount / 100:,.2f}'.replace(',', ' ') + ' ₸'
        except (InvalidOperation, ValueError):
            return '—'
    if field in ('current_price', 'purchase_price'):
        return str(value)[:40] + ' ₸'
    if field == 'is_active':
        return 'Да' if value in (True, 1, '1', 'true') else 'Нет'
    return str(value)[:240]


def present(entry):
    row = dict(entry)
    old, new = snapshot(row['old_value'], row['action']), snapshot(row['new_value'], row['action'])
    changes = [dict(field=FIELDS[key], before=display(old.get(key), key), after=display(new.get(key), key))
               for key in FIELDS if key in old or key in new if old.get(key) != new.get(key)]
    return dict(id=row['id'], action=row['action'], action_label=ACTION_LABELS.get(row['action'], 'Обновление служебных данных'),
                occurred_at=row['occurred_at'], username=row['username'] or 'Система',
                product_id=row['product_id'], name=row['name'] or 'Товар', sku=row['sku'] or '—', changes=changes)
