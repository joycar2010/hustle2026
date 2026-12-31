from __future__ import annotations
import os, sqlite3, time
from pathlib import Path
from product_runtime import PRODUCTS, DATA_DIR, ROOT

OUT = Path(os.getenv("POLYHUSTLE_ROUTER_DB", str(ROOT / "multiproduct" / "mixed_router.db")))
OUT.parent.mkdir(parents=True, exist_ok=True)

def init(db):
    db.execute("""create table if not exists order_intents (
      product_id text not null, source_db text not null, source_id integer not null,
      condition_id text, token_id text, side text, size real, price real,
      status text, pnl_net_usd real, fee_usd real, captured_ts real not null,
      primary key(product_id, source_db, source_id)
    )""")
    db.execute("create index if not exists idx_router_ts on order_intents(captured_ts)")

def run():
    db=sqlite3.connect(OUT, timeout=10)
    db.execute('pragma journal_mode=WAL')
    init(db)
    while True:
        for p in PRODUCTS:
            src=DATA_DIR / p['db']
            if not src.exists():
                continue
            try:
                ro=sqlite3.connect(f'file:{src}?mode=ro', uri=True, timeout=2)
                cols={r[1] for r in ro.execute('pragma table_info(positions)')}
                if 'positions' not in {r[0] for r in ro.execute("select name from sqlite_master where type='table'")}: ro.close(); continue
                sel=', '.join(x for x in ['id','condition_id','token_id','side','size','entry_price','status','pnl_net_usd','fee_usd'] if x in cols)
                rows=ro.execute(f'select {sel} from positions order by id desc limit 500').fetchall(); names=[x.strip() for x in sel.split(',')]
                ro.close()
                for row in rows:
                    d=dict(zip(names,row)); db.execute('''insert or ignore into order_intents(product_id,source_db,source_id,condition_id,token_id,side,size,price,status,pnl_net_usd,fee_usd,captured_ts) values(?,?,?,?,?,?,?,?,?,?,?,?)''', (p['product_id'],p['db'],int(d.get('id') or 0),d.get('condition_id'),d.get('token_id'),d.get('side'),d.get('size'),d.get('entry_price'),d.get('status'),d.get('pnl_net_usd'),d.get('fee_usd'),time.time()))
            except Exception:
                continue
        db.commit(); time.sleep(2)

if __name__=='__main__': run()
