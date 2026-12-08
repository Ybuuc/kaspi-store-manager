import json
from flask import Blueprint, request, render_template, flash, redirect, url_for, jsonify
from sqlalchemy.exc import SQLAlchemyError
from kaspibot.models import db, Product
from kaspibot.services.seller_catalog import import_xml, latest_catalog

bp = Blueprint('kaspibot_catalog', __name__)


@bp.route('/products/seller-catalog', methods=['GET', 'POST'])
def catalog():
    if request.method == 'POST':
        uploaded = request.files.get('file')
        try:
            if not uploaded:
                raise ValueError('Выберите XML из кабинета продавца')
            result = import_xml(uploaded.read())
            flash(f"Позиций в снимке: {result['offers']}. Разрешено связей: {result['resolved']}.", 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
        except SQLAlchemyError:
            db.session.rollback()
            flash('Ошибка базы; импорт отменён целиком.', 'error')
        return redirect(url_for('kaspibot_catalog.catalog'))
    snapshot, rows = latest_catalog()
    from kaspibot.services.workspace_view import page_items, view_url
    total = len(rows)
    query = request.args.get('q', '').strip().casefold()
    cities = sorted({city for row in rows for city in row['prices']})
    city = request.args.get('city', '')
    city = city if city in cities else ''
    if query:
        rows = [row for row in rows if any(query in str(row[key]).casefold() for key in ('sku', 'model', 'brand'))]
    if city:
        rows = [{**row, 'prices': {city if city in row['prices'] else 'default': row['prices'].get(city, row['prices'].get('default'))}}
                for row in rows if city in row['prices'] or 'default' in row['prices']]
    rows, paging = page_items(rows)
    products = {p.id: p for p in Product.query.filter(Product.id.in_([row['product_id'] for row in rows])).all()}
    return render_template('kaspibot/seller_catalog.html', snapshot=snapshot, rows=rows,
                           total=total, paging=paging, view_url=view_url, products=products, cities=cities, city=city)


@bp.get('/api/kaspi/catalog')
def api_catalog():
    snapshot, rows = latest_catalog()
    return jsonify(source='seller_xml', source_date=snapshot.source_date if snapshot else None,
                   physical_stock_verified=False, offers=rows)


def register(app):
    import click
    from pathlib import Path

    @app.cli.command('kaspi-import-xml')
    @click.argument('file', type=click.Path(exists=True, dir_okay=False, path_type=Path))
    def import_command(file):
        """Import a dated seller catalogue without rewriting archive inventory."""
        try:
            result = import_xml(file.read_bytes())
        except ValueError as exc:
            raise click.ClickException(str(exc)) from None
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))

    from kaspibot.services.product_photos import photo_status
    app.context_processor(lambda:dict(photo_status=photo_status))
    app.register_blueprint(bp)


@bp.post('/products/<int:product_id>/photo')
def upload_photo(product_id):
    from kaspibot.services.product_photos import save_photo
    product = db.get_or_404(Product, product_id)
    try:
        upload = request.files.get('photo')
        if not upload:
            raise ValueError('Выберите PNG, JPEG или WebP до 2 МБ.')
        save_photo(product, request.form.get('sku', ''), upload)
        db.session.commit()
        from kaspibot.i18n import translate as t
        flash(t('Фото сохранено для SKU') + ' ' + product.sku, 'success')
    except ValueError as error:
        db.session.rollback()
        flash(str(error), 'error')
    except (OSError, SQLAlchemyError):
        db.session.rollback()
        flash('Не удалось сохранить фото. Повторите попытку.', 'error')
    return redirect(url_for('kaspibot.product_detail', product_id=product_id))
