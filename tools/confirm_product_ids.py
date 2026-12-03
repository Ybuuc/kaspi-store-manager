# ruff: noqa: E402
"""Check exact SKU/ID candidate pairs against the official Kaspi API; resumable."""
import argparse
import json
import sys
import time
from pathlib import Path
from sqlalchemy.exc import SQLAlchemyError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import create_app
from kaspibot.models import db
from kaspibot.services.product_identity import confirm_hint, IdentityError
from kaspibot.services.kaspi_transport import KaspiAPIError
from kaspibot.services.sync_schedule import Deferred
from kaspibot.services.catalog_source import atomic_write


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidates', type=Path, required=True, help='Local JSON [{sku, kaspi_id}]; hints are never trusted by themselves')
    parser.add_argument('--pacing-seconds', type=int, default=2, help='Delay between candidate pairs, 1–60 seconds')
    args = parser.parse_args()
    if not 1 <= args.pacing_seconds <= 60:
        parser.error('Pacing must be 1–60 seconds')
    if args.candidates.stat().st_size > 1024*1024:
        parser.error('Candidate file exceeds 1 MiB')
    hints = json.loads(args.candidates.read_text(encoding='utf-8-sig'))
    if (not isinstance(hints, list) or len(hints) > 10000
            or any(not isinstance(h, dict) or set(h) != {'sku','kaspi_id'}
                   or not isinstance(h['sku'], str) or not isinstance(h['kaspi_id'], str) for h in hints)
            or len({h['sku'] for h in hints}) != len(hints)):
        parser.error('Expected unique exact SKU and ID pairs')
    app = create_app({'KASPI_AUTO_SYNC':False})
    with app.app_context():
        from kaspibot.services.photo_sync import private
        path = private()/'product-id-discovery-state.json'
        results = []
        for index, hint in enumerate(hints):
            try:
                state = confirm_hint(hint['sku'], hint['kaspi_id'])
                stop = False
            except IdentityError as error:
                state, stop = str(error), False
            except (KaspiAPIError, Deferred) as error:
                state, stop = error.code, True
            except (OSError, SQLAlchemyError):
                db.session.rollback()
                state, stop = 'storage_error', True
            results.append(dict(**hint, state=state))
            report = dict(processed=len(results), total=len(hints), results=results, stopped=stop)
            atomic_write(path, json.dumps(report, ensure_ascii=False).encode())
            print(json.dumps(dict(processed=len(results), total=len(hints), **results[-1]), ensure_ascii=False), flush=True)
            db.session.remove()
            if stop:
                break
            if state not in ('already_confirmed', 'existing_photo') and index < len(hints)-1:
                time.sleep(args.pacing_seconds)


if __name__ == '__main__':
    main()
