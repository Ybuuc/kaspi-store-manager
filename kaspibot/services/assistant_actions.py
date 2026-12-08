"""Local allowlisted actions. Models never receive credentials or execute writes."""
import csv
import io
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import abort, current_app, g, jsonify, request, Response
from sqlalchemy import inspect
from kaspibot.models import db, Product, IncomingItem, StockMovement, SellerCatalogImport, SellerCatalogOffer, AssistantDraft, AssistantActionEvent
from kaspibot.i18n import translate as t

KINDS = {'purchase', 'threshold', 'receipt', 'expense', 'photos', 'sync'}


class ActionError(ValueError):
    def __init__(self, key, status=400):
        super().__init__(key)
        self.status = status


def admin():
    if not getattr(g, 'user', None) or g.user['role'] != 'admin':
        abort(403)


def ensure():
    if not inspect(db.engine).has_table(AssistantDraft.__tablename__):
        from kaspibot.services.photo_sync import backup_once
        backup_once()
        AssistantDraft.__table__.create(db.engine, checkfirst=True)
    AssistantActionEvent.__table__.create(db.engine, checkfirst=True)


def integer(value, minimum=0):
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch('[0-9]{1,8}', value):
        result = int(value)
    else:
        raise ActionError('Введите целое число в допустимых пределах.')
    if not minimum <= result <= 1000000:
        raise ActionError('Введите целое число в допустимых пределах.')
    return result


def product_for(sku):
    if not isinstance(sku, str) or not sku or len(sku) > 120:
        raise ActionError('Укажите точный SKU товара.')
    product = Product.query.filter_by(sku=sku).first()
    if not product or product.archived_at:
        raise ActionError('Активный товар с таким SKU не найден.', 404)
    return product


def incoming(product):
    return IncomingItem.query.filter_by(product_id=product.id, is_active=True).order_by(IncomingItem.id).all()


def snapshot(product, kind):
    state = dict(id=product.id, sku=product.sku, archived_at=product.archived_at)
    if kind == 'threshold':
        state['threshold'] = product.low_stock_threshold
    else:
        state.update(stock_qty=product.stock_qty, purchase_price=product.purchase_price,
                     reserved_qty=product.reserved_qty, onway_qty=product.onway_qty,
                     inventory_source=product.inventory_source,
                     incoming=[[x.id, x.qty, x.purchase_price] for x in incoming(product)])
    return state


def audit(draft, product_id=None, outcome='done'):
    db.session.add(AssistantActionEvent(draft_id=draft.id, actor_id=g.user['id'], event=outcome))
    if product_id is None:
        return
    db.session.execute(db.text('INSERT INTO audit_log(product_id,actor_id,action,old_value,new_value) VALUES(:p,:a,:k,NULL,:v)'),
        dict(p=product_id, a=g.user['id'], k='assistant_action',
             v=json.dumps(dict(draft=draft.id, kind=draft.kind, status=outcome), ensure_ascii=False)))


def preview(row):
    payload = json.loads(row.payload_json)
    result = json.loads(row.result_json) if row.result_json else None
    return dict(id=row.id, kind=row.kind, status=row.state, status_label=t(row.state),
                payload=payload, expires_at=row.expires_at.isoformat()+'Z',
                result=dict(message=t(result['message']), **{k:v for k,v in result.items() if k!='message'}) if result else None)


def prepare(kind, params):
    admin()
    if not isinstance(kind, str) or kind not in KINDS or not isinstance(params, dict):
        raise ActionError('Неизвестное действие помощника.')
    allowed = {'purchase':set(), 'photos':set(), 'sync':set(), 'threshold':{'sku','value'}, 'receipt':{'sku','qty'}, 'expense':{'sku','qty','reason'}}[kind]
    if set(params) != allowed:
        raise ActionError('Параметры действия не соответствуют выбранному инструменту.')
    payload, baseline = {}, {}
    if kind in ('threshold', 'receipt', 'expense'):
        product = product_for(params['sku'])
        baseline = snapshot(product, kind)
        payload = dict(product_id=product.id, sku=product.sku, name=product.name)
        if kind == 'threshold':
            payload.update(before=product.low_stock_threshold, after=integer(params['value']))
        elif kind == 'expense':
            qty = integer(params['qty'], 1)
            reason = params['reason']
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 160:
                raise ActionError('Укажите причину расхода до 160 символов.')
            if product.inventory_source != 'manual' or qty > product.available_qty:
                raise ActionError('Расход допустим только в пределах подтверждённого доступного остатка.', 409)
            payload.update(qty=qty, before=product.stock_qty, after=product.stock_qty-qty, reason=reason.strip())
        else:
            qty = integer(params['qty'], 1)
            remaining, lines = qty, []
            for item in incoming(product):
                take = min(remaining, max(item.qty, 0))
                if take:
                    lines.append(dict(incoming_id=item.id, qty=take, unit_cost=item.purchase_price))
                    remaining -= take
            if remaining:
                raise ActionError('Количество превышает ожидаемую поставку. Сначала проверьте документ поставки.')
            payload.update(qty=qty, before=product.stock_qty, after=product.stock_qty+qty, lines=lines,
                           total_cost=sum(x['qty']*x['unit_cost'] for x in lines))
    elif kind == 'purchase':
        latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
        products = Product.query.filter(Product.archived_at.is_(None))
        if latest:
            products = products.join(SellerCatalogOffer, (SellerCatalogOffer.product_id==Product.id)&(SellerCatalogOffer.sku==Product.sku)).filter(SellerCatalogOffer.import_id==latest.id)
        items, unconfirmed, unset = [], 0, 0
        for p in products.all():
            if p.inventory_source != 'manual':
                unconfirmed += 1
                continue
            if p.low_stock_threshold is None or not p.sku:
                unset += 1
                continue
            expected = sum(max(x.qty, 0) for x in incoming(p))
            available = max(0, p.stock_qty-p.reserved_qty-p.onway_qty)
            quantity = max(0, p.low_stock_threshold-available-expected)
            if quantity:
                items.append(dict(sku=p.sku, name=p.name, available=available, incoming=expected,
                                  threshold=p.low_stock_threshold, qty=quantity))
        payload = dict(items=items, unconfirmed=unconfirmed, without_threshold=unset,
                       source_date=latest.source_date if latest else None)
    elif kind == 'photos':
        from kaspibot.services.photo_sync import confirmed_candidates, public_status
        payload = dict(eligible=len(confirmed_candidates()), with_photo=public_status()['with_photo'])
    elif kind == 'sync':
        payload = dict(source='kaspi_orders_api')
    ensure()
    row = AssistantDraft(id=secrets.token_urlsafe(24), owner_id=g.user['id'], kind=kind,
        payload_json=json.dumps(payload, ensure_ascii=False), baseline_json=json.dumps(baseline, ensure_ascii=False),
        state='pending', expires_at=datetime.utcnow()+timedelta(minutes=30))
    db.session.add(row)
    db.session.flush()
    audit(row, outcome='prepared')
    db.session.commit()
    return preview(row)


def owned(token):
    if not inspect(db.engine).has_table(AssistantDraft.__tablename__):
        abort(404)
    row = AssistantDraft.query.filter_by(id=token, owner_id=g.user['id']).first()
    if not row:
        abort(404)
    return row


def execute(token):
    admin()
    from kaspibot.services.photo_sync import backup_once
    backup_once()
    ensure()
    db.session.rollback()
    db.session.execute(db.text('BEGIN IMMEDIATE'))
    try:
        row = owned(token)
        if row.state in ('done', 'submitted'):
            result = preview(row)
            db.session.rollback()
            return result
        if row.state != 'pending' or row.expires_at < datetime.utcnow():
            raise ActionError('Черновик отменён или устарел. Подготовьте новый.', 409)
        payload = json.loads(row.payload_json)
        product = None
        if row.kind in ('threshold', 'receipt', 'expense'):
            product = product_for(payload['sku'])
            if snapshot(product, row.kind) != json.loads(row.baseline_json):
                raise ActionError('Данные изменились после предпросмотра. Подготовьте новый черновик.', 409)
        if row.kind == 'threshold':
            product.low_stock_threshold = payload['after']
            result = dict(message='Порог остатка сохранён.', url='/products/'+str(product.id))
        elif row.kind == 'receipt':
            for line in payload['lines']:
                item = db.session.get(IncomingItem, line['incoming_id'])
                item.qty -= line['qty']
                item.is_active = item.qty > 0
            previous = product.stock_qty
            product.stock_qty += payload['qty']
            if previous == 0 or product.inventory_source == 'manual':
                product.inventory_source = 'manual'
            db.session.add(StockMovement(product_id=product.id, kind='IN_RECEIVE', qty_change=payload['qty'],
                sale_sum=0, delivery_cost=0, commission_pct=0, note='Assistant receipt '+row.id))
            result = dict(message='Приход проведён по ожидаемой поставке.', url='/products/'+str(product.id))
        elif row.kind == 'expense':
            if product.inventory_source != 'manual' or payload['qty'] > product.available_qty:
                raise ActionError('Доступный остаток изменился. Подготовьте новый черновик.', 409)
            product.stock_qty -= payload['qty']
            db.session.add(StockMovement(product_id=product.id, kind='WRITE_OFF', qty_change=-payload['qty'],
                sale_sum=0, delivery_cost=0, commission_pct=0, note='Assistant expense '+row.id+': '+payload['reason']))
            result = dict(message='Расход проведён в локальном учёте.', url='/products/'+str(product.id))
        elif row.kind == 'purchase':
            result = dict(message='Черновик закупки сохранён. Заказ поставщику не отправлялся.',
                          download_url='/api/assistant/drafts/'+row.id+'/export.csv')
        else:
            # Reserve before calling the existing coordinator, which uses its own
            # transactions. A repeated confirmation cannot launch a second job.
            row.state = 'submitted'
            row.result_json = json.dumps(dict(message='Запрос принят. Проверьте состояние источников.'), ensure_ascii=False)
            audit(row, outcome='submitted')
            db.session.commit()
            return dispatch(row)
        row.state, row.result_json = 'done', json.dumps(result, ensure_ascii=False)
        audit(row, product.id if product else None)
        db.session.commit()
        return preview(row)
    except Exception:
        db.session.rollback()
        raise


def dispatch(row):
    try:
        if row.kind == 'photos':
            from kaspibot.services.photo_sync import load_state, confirmed_candidates
            state = load_state()
            if not confirmed_candidates():
                result = dict(message='Подтверждённых товаров без фото нет.', url='/products')
            elif state.get('next_attempt', 0) > time.time():
                result = dict(message='Сохранена пауза очереди фото. Повтор будет выполнен по расписанию.', url='/products')
            else:
                subprocess.Popen([sys.executable, str(Path(current_app.root_path)/'tools/sync_product_photos.py'), '--limit', '5'],
                    env=dict(os.environ, KASPIBOT_DATABASE=current_app.config['DATABASE'], KSM_SECRET_KEY=current_app.secret_key),
                    cwd=current_app.root_path, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                result = dict(message='Запущена ограниченная проверка недостающих фото. Результат появится в каталоге.', url='/products')
        else:
            from kaspibot.services.sync_job import launch
            run = launch(current_app.config['KASPI_HISTORY_DAYS'])
            result = dict(message='Обновление заказов запрошено. XML обновляется независимо по расписанию.', url='/orders', run_id=run)
        row.state = 'done'
    except Exception:
        db.session.rollback()
        row = owned(row.id)
        row.state = 'failed'
        result = dict(message='Задача не запущена: проверьте состояние источников и сохранённую паузу.', url='/orders' if row.kind=='sync' else '/products')
    row.result_json = json.dumps(result, ensure_ascii=False)
    audit(row, outcome=row.state)
    db.session.commit()
    return preview(row)


def csv_response(rows, name):
    output = io.StringIO(newline='')
    writer = csv.writer(output, delimiter=';')
    for row in rows:
        writer.writerow(["'"+value if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')) else value for value in row])
    return Response('\ufeff'+output.getvalue(), content_type='text/csv; charset=utf-8',
        headers={'Content-Disposition':'attachment; filename="'+name+'"','Cache-Control':'no-store'})


def report_csv():
    admin()
    if request.args.get('scope') == 'orders':
        from kaspibot.services.real_report import verified_rows
        from collections import defaultdict
        totals = defaultdict(lambda:[0, 0, 0])
        for row in verified_rows():
            value = totals[row['status'] or 'UNKNOWN']
            value[0] += 1
            value[1] += row['quantity'] or 0
            value[2] += row['amount'] or 0
        return csv_response([[t('Статус'), t('Позиций'), t('Количество'), t('Сумма')]]+
                            [[t(status), *values] for status, values in totals.items()], 'kaspi-order-summary.csv')
    latest = SellerCatalogImport.query.order_by(SellerCatalogImport.source_date.desc(), SellerCatalogImport.id.desc()).first()
    rows = [[t('SKU'), t('Товар'), t('Физический остаток'), t('Порог остатка'), t('Снимок XML')]]
    if latest:
        for offer in SellerCatalogOffer.query.filter_by(import_id=latest.id).order_by(SellerCatalogOffer.sku):
            p = db.session.get(Product, offer.product_id)
            if p and p.sku == offer.sku:
                rows.append([p.sku, offer.model, p.stock_qty if p.inventory_source=='manual' else t('Не подтверждён'), p.low_stock_threshold, latest.source_date])
    return csv_response(rows, 'kaspi-stock-summary.csv')


def handle_message(text):
    lowered = text.casefold().strip()
    simple = {'подготовь закупку':'purchase', 'составь список закупки':'purchase', 'сатып алу тізімін дайында':'purchase',
              'загрузи недостающие фото':'photos', 'жетіспейтін фотоларды жүкте':'photos',
              'обнови заказы':'sync', 'тапсырыстарды жаңарт':'sync'}
    if lowered in ('ежедневная сводка', 'сводка за сегодня', 'күнделікті қорытынды'):
        from kaspibot.services.business_insights import daily_summary
        data = daily_summary()
        return dict(reply=t('Ежедневная сводка')+' · '+data['day']+' · '+data['timezone']+'\n'+
            t('Заказы созданы')+': '+str(data['orders_created']['count'])+'\n'+
            t('Подтверждённый склад')+': '+str(data['confirmed_local_products'])+'\n'+data['notice'], mode='local_management')
    kind, params = simple.get(lowered), {}
    match = re.fullmatch(r'(порог|шек|приход|кіріс)\s+(\S{1,120})\s+([0-9]{1,8})', text.strip(), re.I)
    if match:
        kind = 'threshold' if match[1].casefold() in ('порог','шек') else 'receipt'
        params = dict(sku=match[2], **({'value':match[3]} if kind=='threshold' else {'qty':match[3]}))
    if kind:
        draft = prepare(kind, params)
        return dict(reply=t('Подготовлен предпросмотр. Проверьте данные перед подтверждением.'), mode='local_management', tool_draft=draft)
    return None


def register(bp):
    def protected(fn):
        def wrapped(*args, **kwargs):
            admin()
            try:
                return fn(*args, **kwargs)
            except ActionError as e:
                db.session.rollback()
                return jsonify(error=t(str(e))), e.status
        wrapped.__name__ = fn.__name__
        return wrapped

    @bp.get('/api/assistant/daily', endpoint='assistant_daily')
    @protected
    def daily_api():
        from kaspibot.services.business_insights import daily_summary
        try:
            return jsonify(summary=daily_summary(request.args.get('day')))
        except ValueError:
            raise ActionError('Укажите дату YYYY-MM-DD.') from None

    @bp.post('/api/assistant/price-quote', endpoint='assistant_price_quote')
    @protected
    def price_api():
        if request.content_length and request.content_length > 8192:
            abort(413)
        from kaspibot.services.business_insights import price_quote
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ActionError('Укажите SKU и подтверждённые затраты.')
        product = product_for(body.get('sku'))
        try:
            return jsonify(quote=price_quote(product, body))
        except ValueError as error:
            raise ActionError(str(error)) from None

    @bp.get('/api/assistant/catalog-audit', endpoint='assistant_catalog_audit')
    @protected
    def catalog_audit_api():
        from kaspibot.services.catalog_audit import summary
        return jsonify(audit=summary())

    @bp.post('/api/assistant/prepare', endpoint='assistant_prepare')
    @protected
    def prepare_api():
        if request.content_length and request.content_length > 8192:
            abort(413)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {'kind', 'params'}:
            raise ActionError('Неизвестное действие помощника.')
        return jsonify(draft=prepare(body['kind'], body['params']))

    @bp.post('/api/assistant/drafts/<token>/confirm', endpoint='assistant_confirm')
    @protected
    def confirm_api(token):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {'confirm'} or body['confirm'] is not True:
            raise ActionError('Подтвердите действие кнопкой предпросмотра.')
        return jsonify(draft=execute(token))

    @bp.post('/api/assistant/drafts/<token>/cancel', endpoint='assistant_cancel')
    @protected
    def cancel_api(token):
        db.session.rollback()
        db.session.execute(db.text('BEGIN IMMEDIATE'))
        row = owned(token)
        if row.state != 'pending':
            raise ActionError('Действие уже завершено. Отмена не выполнялась.', 409)
        row.state = 'cancelled'
        audit(row, outcome='cancelled')
        db.session.commit()
        return jsonify(draft=preview(row))

    @bp.get('/api/assistant/drafts', endpoint='assistant_drafts')
    @protected
    def drafts_api():
        if not inspect(db.engine).has_table(AssistantDraft.__tablename__):
            return jsonify(drafts=[])
        rows = AssistantDraft.query.filter_by(owner_id=g.user['id']).order_by(AssistantDraft.created_at.desc()).limit(10)
        return jsonify(drafts=[preview(row) for row in rows])

    @bp.get('/api/assistant/history', endpoint='assistant_history')
    @protected
    def history_api():
        if not inspect(db.engine).has_table(AssistantActionEvent.__tablename__):
            return jsonify(events=[])
        titles = {'purchase':'Черновик закупки', 'threshold':'Изменение порога', 'receipt':'Приход товара', 'expense':'Расход товара',
                  'photos':'Проверка недостающих фото', 'sync':'Обновление заказов'}
        rows = (db.session.query(AssistantActionEvent, AssistantDraft.kind)
                .join(AssistantDraft, AssistantDraft.id==AssistantActionEvent.draft_id)
                .filter(AssistantDraft.owner_id==g.user['id'], AssistantActionEvent.actor_id==g.user['id'])
                .order_by(AssistantActionEvent.id.desc()).limit(30).all())
        return jsonify(events=[dict(kind=t(titles[kind]), event=t(row.event), at=row.created_at.isoformat()+'Z') for row,kind in rows])

    @bp.get('/api/assistant/report.csv', endpoint='assistant_report')
    @protected
    def report_api():
        return report_csv()

    @bp.get('/api/assistant/drafts/<token>/export.csv', endpoint='assistant_draft_export')
    @protected
    def export_api(token):
        row = owned(token)
        if row.kind != 'purchase':
            abort(404)
        data = json.loads(row.payload_json)
        return csv_response([[t('SKU'), t('Товар'), t('Доступно'), t('Ожидается'), t('Порог остатка'), t('Количество')]]+
            [[x[k] for k in ('sku','name','available','incoming','threshold','qty')] for x in data['items']], 'purchase-draft.csv')
