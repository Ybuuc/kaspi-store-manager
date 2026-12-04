"""Save price observations updating only the sale price, never identity or stock."""
import json
from datetime import datetime, timedelta
from kaspibot.models import db, Product, ParserJob, ParserObservation


def expire_stale_jobs():
    jobs = ParserJob.query.filter(ParserJob.active_slot == 'kaspi', ParserJob.created_at < datetime.utcnow()-timedelta(minutes=35)).all()
    for job in jobs:
        job.status = 'partial' if job.processed else 'failed'
        job.active_slot = None
        job.finished_at = datetime.utcnow()
        job.message = 'Процесс прерван или превышено время ожидания. Можно запустить проверку снова.'
    if jobs:
        db.session.commit()


def apply_observation(job_id, item):
    job = db.session.get(ParserJob, job_id)
    if not job or job.status != 'running':
        raise RuntimeError('Проверка уже завершена.')
    product = db.session.get(Product, item.get('product_id')) if item.get('product_id') else None
    if not product or product.sku != item.get('sku') or product.archived_at:
        product = None
    # Targets came from exact API evidence. Legacy rows with just an ID can link
    # an existing card for history, but never create/reidentify/change a product.
    if product is None and not item.get('sku'):
        product = Product.query.filter_by(kaspi_product_id=item['kaspi_id']).first()
    # Only the sale price of an exactly matched active card is updated.
    price = item.get('our_price')
    if (not json.loads(job.config_json or '{}').get('record_only') and product and not product.archived_at
            and not item.get('error') and price is not None and price > 0):
        product.current_price = price
    db.session.add(ParserObservation(job_id=job_id, product_id=product.id if product else None,
        kaspi_id=item['kaspi_id'], data_json=json.dumps(item, ensure_ascii=False)))
    job.processed += 1
    job.errors += int(bool(item.get('error')))
    db.session.commit()


def latest_observations():
    latest = (db.session.query(db.func.max(ParserObservation.id).label('id'))
              .filter(ParserObservation.product_id.isnot(None)).group_by(ParserObservation.product_id).subquery())
    return {row.product_id: row for row in ParserObservation.query.join(latest, ParserObservation.id == latest.c.id).all()}
