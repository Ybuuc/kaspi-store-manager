"""Run a bounded missing-photo pass; credentials and source payloads stay local."""
# ruff: noqa: E402
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import create_app
from kaspibot.models import db
from kaspibot.services.photo_sync import run_once, public_status

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sku',action='append',default=[])
    parser.add_argument('--limit',type=int,choices=range(1,6),default=2)
    parser.add_argument('--status',action='store_true')
    args=parser.parse_args()
    app=create_app({'KASPI_AUTO_SYNC':False})
    with app.app_context():
        try:
            result=public_status() if args.status else run_once(args.limit,args.sku)
            print(json.dumps(result,ensure_ascii=False,indent=2))
        finally:
            db.session.remove()
            db.engine.dispose()

if __name__=='__main__':
    main()
