#!/usr/bin/env python3
import argparse, json, sqlite3, time
from pathlib import Path

def summarize(path):
 c=sqlite3.connect(path)
 def one(sql): return c.execute(sql).fetchone()[0] or 0
 decisions=one("select count(*) from events where kind='decision'")
 entries=one("select count(*) from events where kind='entry'")
 closed=one("select count(*) from positions where status='closed'")
 wins=one("select count(*) from positions where status='closed' and pnl_usd>0")
 gross=one("select sum(coalesce(pnl_usd,0)) from positions where status='closed'")
 fees=one("select sum(coalesce(fee_usd,0)) from positions where status='closed'")
 net=one("select sum(coalesce(pnl_net_usd,0)) from positions where status='closed'")
 reasons={}
 for (payload,) in c.execute("select payload from events where kind='decision'"):
  try: reason=json.loads(payload).get('reason','').split(' ')[0]
  except Exception: reason='unknown'
  reasons[reason]=reasons.get(reason,0)+1
 return {'decisions':decisions,'entries':entries,'closed':closed,'wins':wins,'win_rate':(wins/closed if closed else None),'gross_pnl':gross,'fees':fees,'net_pnl':net,'skip_reasons':reasons}

def main():
 ap=argparse.ArgumentParser(); ap.add_argument('--root',default='/home/ec2-user/polyhustle-hft'); args=ap.parse_args(); root=Path(args.root)
 pairs={'btc15m_le':('paper_btc15m.db','shadow_btc15m_le.db'),'sol5m':('paper_sol5m.db','shadow_sol5m.db'),'xrp5m':('paper_xrp5m.db','shadow_xrp5m.db'),'bnb5m':('paper_bnb5m.db','shadow_bnb5m.db')}
 out={'generated_at':time.time(),'products':{}}
 for key,(base,shadow) in pairs.items(): out['products'][key]={'baseline':summarize(root/'multiproduct/data'/base),'shadow':summarize(root/'multiproduct/data'/shadow)}
 print(json.dumps(out,ensure_ascii=False,indent=2))
if __name__=='__main__': main()
