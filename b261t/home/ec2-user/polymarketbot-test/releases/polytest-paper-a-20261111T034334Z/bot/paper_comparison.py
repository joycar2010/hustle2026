"""Isolated, forward-only BASELINE/FILTERED Paper experiment.

Both lanes consume the exact same public events and execution simulator.
There is deliberately no live order client, signer, credential loader or
production-ledger import in this module.
"""
from __future__ import annotations

from dataclasses import asdict,dataclass,fields
from datetime import datetime,timedelta,timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time

from bot.execution_costs import FeeSchedule,estimate_execution,evaluate_net_exit
from bot.book import BookLevel,TopOfBook
from bot.paper_execution import PaperBroker
from bot.paper_filters import BinnedCalibration,FeatureWindow,FilterPolicy,evaluate_filters,inventory_reason

BJ=timezone(timedelta(hours=8))
TERMINAL={'FILLED','CANCELLED','REJECTED','EXPIRED','CLOSED_UNFILLED','SETTLED_CANCELLED'}


@dataclass(frozen=True)
class PaperComparisonConfig:
    schema_version: int=1
    mode: str='paper'
    execution_model_version: str='p3-stream-v2'
    capital_usd: float=236.006313
    min_entry_price: float=.84
    max_entry_price: float=.90
    seconds_before_close: float=120.
    min_t_remaining_sec: float=30.
    btc_up_min_delta_usd: float=10.
    btc_down_max_delta_usd: float=-10.
    confirm_checks: int=2
    order_risk_fraction: float=.02
    max_open_positions: int=3
    max_daily_loss_fraction: float=.03
    max_daily_realized_profit_fraction: float=.07
    reversal_held_bid_drawdown: float=.10
    reversal_confirm_checks: int=2
    reversal_exit_window_sec: float=180.
    entry_maker_ttl_sec: float=3.
    profit_maker_ttl_sec: float=2.
    profit_target_fraction: float=.05
    profit_target_ticks: int=2
    near_close_exit_window_sec: float=15.
    min_order_size: float=5.
    min_order_notional_usd: float=1.
    max_book_age_sec: float=1.5
    signal_max_age_sec: float=5.
    submission_latency_sec: float=.1
    cancel_latency_sec: float=.1
    duration_hours: float=72.
    validation_after_hours: float=48.
    calibration_min_markets: int=30
    calibration_observation_remaining_sec: float=90.
    clob_host: str='https://clob.polymarket.com'
    gamma_host: str='https://gamma-api.polymarket.com'
    series_slug: str='btc-up-or-down-5m'
    rtds_ws_url: str='wss://ws-live-data.polymarket.com'
    rtds_topic: str='crypto_prices_twap_sixty'
    expected_twap_seconds: int=60
    poll_interval_sec: float=.25

    @classmethod
    def read(cls,path):
        data=json.loads(Path(path).read_text(encoding='utf-8'))
        allowed={field.name for field in fields(cls)}
        if not isinstance(data,dict) or set(data)-allowed:
            raise ValueError('Paper config accepts only the public parameter allowlist')
        cfg=cls(**data)
        cfg.validate()
        return cfg

    def validate(self):
        if self.mode!='paper' or self.schema_version!=1:
            raise ValueError('This runner supports only isolated Paper mode')
        if self.execution_model_version!='p3-stream-v2':
            raise ValueError('Paper execution model version is unsupported')
        for field,value in asdict(self).items():
            if isinstance(value,(int,float)) and not isinstance(value,bool) and not math.isfinite(value):
                raise ValueError('Non-finite Paper configuration')
        if not 0<self.min_entry_price<self.max_entry_price<1 or not 0<self.order_risk_fraction<=.05:
            raise ValueError('Invalid price/risk parameters')
        if not 0<self.max_daily_loss_fraction<1 or not 0<self.max_daily_realized_profit_fraction<1:
            raise ValueError('Daily risk must be explicit fractions')
        if self.capital_usd<=0 or self.min_order_size<5 or not 0<self.min_t_remaining_sec<self.seconds_before_close<=300:
            raise ValueError('Invalid capital, minimum size or entry window')
        if not 0<self.validation_after_hours<=self.duration_hours<=168:
            raise ValueError('Invalid experiment deadlines')
        if self.expected_twap_seconds!=60 or self.rtds_topic!='crypto_prices_twap_sixty' or self.calibration_min_markets<1:
            raise ValueError('Invalid settlement-source/calibration parameters')
        if self.confirm_checks<1 or self.reversal_confirm_checks<1 or self.max_open_positions<1:
            raise ValueError('Invalid confirmation/inventory limits')
        if min(self.max_book_age_sec,self.signal_max_age_sec,self.poll_interval_sec)<=0 or min(self.submission_latency_sec,self.cancel_latency_sec)<0:
            raise ValueError('Invalid time/freshness parameters')

    def digest(self):
        return hashlib.sha256(json.dumps(asdict(self),sort_keys=True,separators=(',',':')).encode()).hexdigest()


def atomic_json(path,payload):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,temp=tempfile.mkstemp(prefix=path.name+'.',suffix='.tmp',dir=path.parent)
    try:
        os.chmod(temp,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(payload,stream,ensure_ascii=False,allow_nan=False,separators=(',',':'))
            stream.flush();os.fsync(stream.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)


class PaperComparison:
    VERSION='polytest-p3-same-events-v2'
    def __init__(self,cfg:PaperComparisonConfig,directory,*,now=None):
        cfg.validate()
        self.cfg=cfg;self.directory=Path(directory)
        self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.db=sqlite3.connect(self.directory/'comparison.sqlite3')
        os.chmod(self.directory/'comparison.sqlite3',0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS fills(lane TEXT,fill_id TEXT,ts REAL,market_id TEXT,payload TEXT,PRIMARY KEY(lane,fill_id));
        CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY,ts REAL,market_id TEXT,lane TEXT,action TEXT,payload TEXT);
        CREATE TABLE IF NOT EXISTS windows(market_id TEXT PRIMARY KEY,end_ts REAL,payload TEXT,winner TEXT,resolved_at REAL);
        CREATE TABLE IF NOT EXISTS calibration(market_id TEXT PRIMARY KEY,observed_at REAL,payload TEXT,winner TEXT,resolved_at REAL);
        ''')
        self.features=FeatureWindow()
        self.books={};self.last_signal={};self.confirm={};self.last_source_ts={}
        self._stream_levels={};self._missing_snapshot_reported=set()
        self.policy=FilterPolicy(model_min_markets_per_bin=cfg.calibration_min_markets,
            max_book_age_sec=cfg.max_book_age_sec,min_order_size=cfg.min_order_size,max_positions=cfg.max_open_positions)
        saved=self.directory/'experiment-state.json'
        if saved.exists():
            state=json.loads(saved.read_text(encoding='utf-8'))
            if state.get('version')!=self.VERSION or state.get('config_sha256')!=cfg.digest():
                self.db.close()
                raise ValueError('Existing experiment config/version differs; use a new isolated directory')
            self.started_at=state['started_at'];self.markets=state.get('markets',{})
            self.groups=state['groups'];self.day_state=state.get('day_state',{})
            self.brokers={key:PaperBroker.from_snapshot(value) for key,value in state['brokers'].items()}
            self.model=BinnedCalibration(cfg.calibration_min_markets,state['model'])
            self.event_count=state.get('event_count',0);self.frame_count=state.get('frame_count',0)
            self.last_equity=state.get('last_equity',{})
            self.daily_rows=state.get('daily_rows',{})
        else:
            self.started_at=time.time() if now is None else now
            self.markets={};self.day_state={};self.last_equity={};self.daily_rows={}
            self.brokers={lane:PaperBroker(cfg.capital_usd,submission_latency_sec=cfg.submission_latency_sec,
                cancel_latency_sec=cfg.cancel_latency_sec,max_book_age_sec=cfg.max_book_age_sec,
                min_size=cfg.min_order_size,min_notional=cfg.min_order_notional_usd) for lane in ('BASELINE','FILTERED')}
            self.groups={lane:{'entered':{},'entry_attempted':{},'pending':{},'stop_counts':{},
                'candidates':0,'accepted':0,'blocked':{},'fills':0,'fees_usd':0.,'realized_pnl_usd':0.,
                'last_decision':None,'max_equity':cfg.capital_usd,'max_drawdown_usd':0.,'worst_market_usd':0.}
                for lane in self.brokers}
            self.model=BinnedCalibration(cfg.calibration_min_markets)
            self.event_count=0;self.frame_count=0
        self.last_health={'status':'WAITING_PUBLIC_MARKET_DATA','mode':'paper'}
        self.runner_running=False
        self.last_persist=0.

    def add_market(self,market,metadata,*,now):
        market_id=market.condition_id
        schedule=FeeSchedule.from_market(metadata,as_of=now)
        document={'condition_id':market_id,'market_slug':market.market_slug,'up_token':market.up_token,
            'down_token':market.down_token,'start_ts':market.start_ts,'end_ts':market.end_ts,
            'tick_size':market.tick_size,'twap_seconds':self.cfg.expected_twap_seconds,
            'fee_schedule':asdict(schedule),'winner':None,'source':'gamma_market_metadata'}
        # Caller must verify the actual contract description/source window.
        if metadata.get('_verified_twap_seconds')!=self.cfg.expected_twap_seconds:
            raise ValueError('Official market settlement window was not verified')
        self.markets.setdefault(market_id,document)
        self.db.execute('INSERT OR IGNORE INTO windows VALUES(?,?,?,?,?)',
            (market_id,market.end_ts,json.dumps(document),None,None));self.db.commit()
        for broker in self.brokers.values():
            for token in (market.up_token,market.down_token):
                broker.register_market(token,schedule,tick_size=market.tick_size,min_size=self.cfg.min_order_size,
                                       min_notional=self.cfg.min_order_notional_usd)
        return document

    def _decision(self,lane,market_id,action,payload,now):
        self.groups[lane]['last_decision']={'action':action,'market_id':market_id,'ts':now,**payload}
        if action.startswith('SKIP'):
            for reason in payload.get('reasons') or [action]:
                counts=self.groups[lane]['blocked'];counts[reason]=counts.get(reason,0)+1
        self.db.execute('INSERT INTO decisions(ts,market_id,lane,action,payload) VALUES(?,?,?,?,?)',
                        (now,market_id,lane,action,json.dumps(payload,allow_nan=False)))

    def data_gap(self,reason,*,now):
        """Lost queue events cannot be reconstructed from a fresh price alone."""
        for lane,broker in self.brokers.items():
            self.groups[lane]['coverage_block']=str(reason)
            for order in broker.orders.values():
                if order.status not in TERMINAL:broker.cancel(order.order_id,now=now)
            self._decision(lane,'','SKIP_PUBLIC_DATA_GAP',{'reasons':[str(reason)]},now)
        self.last_health={'status':'QUEUE_GAP','mode':'paper','source_reason':str(reason),'last_frame_at':now}
        self.db.commit();self.persist(now)

    def _market_for_token(self,token):
        return next((m for m in self.markets.values() if token in (m['up_token'],m['down_token'])),None)

    def _collect(self,lane):
        broker=self.brokers[lane];group=self.groups[lane]
        touched={}
        for fill in broker.drain_fills():
            market=self._market_for_token(fill['token_id']) or {}
            cur=self.db.execute('INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?)',
                (lane,fill['fill_id'],fill['ts'],market.get('condition_id'),json.dumps(fill)))
            if not cur.rowcount:continue
            group['fills']+=1;group['fees_usd']+=fill['fee_usd']
            group['realized_pnl_usd']+=fill.get('realized_pnl_usd') or 0.
            market_id=market.get('condition_id')
            if market_id:
                totals=group.setdefault('market_realized_usd',{})
                totals[market_id]=totals.get(market_id,0.)+(fill.get('realized_pnl_usd') or 0.)
                touched[market_id]=fill['ts']
            day=datetime.fromtimestamp(fill['ts'],BJ).strftime('%Y-%m-%d')
            row=self.daily_rows.setdefault(lane,{}).setdefault(day,{'day':day,'realized_pnl_usd':0.,'fees_usd':0.,'wins':0,'losses':0,'fills':0,'denominator_usd':None})
            row['realized_pnl_usd']+=fill.get('realized_pnl_usd') or 0.;row['fees_usd']+=fill['fee_usd'];row['fills']+=1
            if fill['side']=='BUY':
                group['entered'][market.get('condition_id','unknown')]=True
        for market_id,stamp in touched.items():
            market=self.markets[market_id];tokens=(market['up_token'],market['down_token'])
            if market_id in group.setdefault('closed_market_outcomes',{}):continue
            if any(broker.inventory(token)['quantity']>1e-9 for token in tokens):continue
            if any(o.token_id in tokens and o.side=='BUY' and o.status not in TERMINAL for o in broker.orders.values()):continue
            pnl=group.get('market_realized_usd',{}).get(market_id,0.)
            day=datetime.fromtimestamp(stamp,BJ).strftime('%Y-%m-%d')
            row=self.daily_rows[lane][day]
            row['wins']+=int(pnl>0);row['losses']+=int(pnl<0)
            row['outcome_unit']='fully_closed_market_net_pnl'
            group['closed_market_outcomes'][market_id]={'pnl_usd':pnl,'day':day,'closed_at':stamp}

    def _equity(self,lane,now):
        broker=self.brokers[lane];value=broker.cash;unknown=[];position_count=0
        for market in self.markets.values():
            for token in (market['up_token'],market['down_token']):
                pos=broker.inventory(token)
                if pos['quantity']<=1e-9:continue
                position_count+=1
                if market.get('winner'):
                    price=1. if token==market['up_token'] and market['winner']=='UP' or token==market['down_token'] and market['winner']=='DOWN' else 0.
                else:
                    book=self.books.get(token)
                    if book is None or book.best_bid is None or now-book.fetched_at>self.cfg.max_book_age_sec:
                        unknown.append(token);continue
                    price=book.best_bid
                value+=pos['quantity']*price
        return value,not unknown,position_count

    def _daily_gate(self,lane,now):
        start=datetime.fromtimestamp(now,BJ).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        day=datetime.fromtimestamp(now,BJ).strftime('%Y-%m-%d')
        equity,complete,_=self._equity(lane,now)
        state=self.day_state.setdefault(lane,{})
        if state.get('day')!=day:
            previous=self.last_equity.get(lane) or {}
            first_day=not state
            valid=first_day or (previous.get('complete') and 0<=start-previous.get('ts',0)<=5.)
            base=self.cfg.capital_usd if first_day else previous.get('equity') if valid else None
            state={'day':day,'baseline_usd':base,'baseline_complete':valid,'halt':None,
                   'baseline_scope':'experiment_start_partial_day' if first_day else 'last_mark_at_beijing_midnight'}
            self.day_state[lane]=state
        row=self.daily_rows.setdefault(lane,{}).setdefault(day,{'day':day,'realized_pnl_usd':0.,'fees_usd':0.,'wins':0,'losses':0,'fills':0,'denominator_usd':None})
        row['denominator_usd']=state.get('baseline_usd')
        if complete:self.last_equity[lane]={'ts':now,'equity':equity,'complete':True}
        base=state.get('baseline_usd')
        if not complete or not state.get('baseline_complete') or not base:
            return False,'PAPER_EQUITY_UNAVAILABLE',None
        pnl=equity-base
        row['net_pnl_usd']=pnl
        row['return_fraction']=pnl/base
        row['baseline_scope']=state['baseline_scope']
        if pnl<=-base*self.cfg.max_daily_loss_fraction:state['halt']='DAILY_LOSS_LIMIT'
        elif pnl>=base*self.cfg.max_daily_realized_profit_fraction:state['halt']='DAILY_PROFIT_LIMIT'
        return not state.get('halt'),state.get('halt'),pnl

    def _source_reason(self,market,signal,now):
        if not signal or signal.get('available') is not True:return signal.get('reason','SETTLEMENT_SIGNAL_UNAVAILABLE') if signal else 'SETTLEMENT_SIGNAL_UNAVAILABLE'
        if signal.get('window_sec')!=market['twap_seconds'] or 'chainlink' not in str(signal.get('source','')).lower():return 'SETTLEMENT_SOURCE_MISMATCH'
        if not signal.get('anchor_verified'):return 'ANCHOR_UNVERIFIED'
        if not 0<=now-float(signal.get('source_ts',0))<=self.cfg.signal_max_age_sec:return 'SETTLEMENT_SIGNAL_STALE'
        return None

    def _base(self,market,signal,now,*,count=True):
        reason=self._source_reason(market,signal,now)
        if reason:return None,reason
        rem=market['end_ts']-now
        if not self.cfg.min_t_remaining_sec<=rem<=self.cfg.seconds_before_close:return None,'ENTRY_TIME_WINDOW'
        delta=float(signal['price'])-float(signal['anchor'])
        side='UP' if delta>=self.cfg.btc_up_min_delta_usd else 'DOWN' if delta<=self.cfg.btc_down_max_delta_usd else None
        if side is None:return None,'BTC_DELTA_THRESHOLD'
        token=market['up_token'] if side=='UP' else market['down_token'];book=self.books.get(token)
        if book is None or not 0<=now-book.fetched_at<=self.cfg.max_book_age_sec:return None,'BOOK_UNAVAILABLE'
        ask=book.best_ask
        if ask is None or not self.cfg.min_entry_price<=ask<=self.cfg.max_entry_price:return None,'ENTRY_PRICE_RANGE'
        if count:
            key=market['condition_id'];old=self.confirm.get(key,{})
            if old.get('source_ts')!=signal['source_ts']:
                self.confirm[key]={'side':side,'count':old.get('count',0)+1 if old.get('side')==side else 1,'source_ts':signal['source_ts']}
            if self.confirm.get(key,{}).get('count',0)<self.cfg.confirm_checks:return None,'ENTRY_CONFIRMATIONS'
        return {'side':side,'token':token,'book':book,'remaining':rem,'delta':delta},None

    def _budget_size(self,lane,market,candidate,now):
        broker=self.brokers[lane];book=candidate['book'];ask=book.best_ask
        equity,complete,count=self._equity(lane,now)
        if not complete:return None,'PAPER_EQUITY_UNAVAILABLE'
        schedule=FeeSchedule(**market['fee_schedule'])
        budget=min(equity*self.cfg.order_risk_fraction,broker.cash)
        fee_one=float(schedule.fee(1.,ask,role='TAKER',conservative=True))
        quantity=math.floor(budget/(ask+fee_one)*100)/100
        estimate=estimate_execution(book,'BUY',quantity,ask,schedule,now=now,max_book_age_sec=self.cfg.max_book_age_sec)
        if not estimate.available:return None,estimate.reason
        reason=inventory_reason(cash=broker.cash,quantity=quantity,price=estimate.vwap,entry_fee=estimate.fee_usd,
            budget=budget,reserved_buy_usd=float(broker.reserved_cash()),open_positions=count,
            market_buy_count=int(bool(self.groups[lane]['entered'].get(market['condition_id']))),
            min_size=self.cfg.min_order_size,max_positions=self.cfg.max_open_positions)
        if reason:return None,reason
        return {'quantity':quantity,'budget':budget,'estimate':estimate},None

    def _filtered(self,market,candidate,sized,now):
        f=self.features.features(market['condition_id'],candidate['side'],now=now,remaining=candidate['remaining'],
            threshold=self.cfg.btc_up_min_delta_usd if candidate['side']=='UP' else abs(self.cfg.btc_down_max_delta_usd))
        p=self.model.estimate(f.get('normalized_delta'),now=now)
        estimate=sized['estimate']
        worst_exit_fee=float(FeeSchedule(**market['fee_schedule']).fee(sized['quantity'],.5,role='TAKER',conservative=True))
        return evaluate_filters(f,p,book=candidate['book'],quantity=sized['quantity'],
            executable_cost_usd=estimate.gross_amount_usd,entry_fee_usd=estimate.fee_usd,now=now,policy=self.policy,
            exit_fee_reserve_usd=worst_exit_fee)

    def _submit_entry(self,lane,market,candidate,sized,now):
        broker=self.brokers[lane];book=candidate['book'];tick=market['tick_size']
        quote=max(self.cfg.min_entry_price,book.best_bid or self.cfg.min_entry_price)
        quote=math.floor((quote+1e-9)/tick)*tick
        order=broker.submit('BUY',candidate['token'],sized['quantity'],quote,kind='GTC',post_only=True,now=now)
        self.groups[lane]['pending'][candidate['token']]={'order_id':order.order_id,'kind':'entry','phase':'maker',
            'deadline':now+self.cfg.entry_maker_ttl_sec,'quantity':sized['quantity'],'budget':sized['budget'],
            'market_id':market['condition_id'],'side':candidate['side'],'created_at':now}
        self.groups[lane]['entry_attempted'][market['condition_id']]=True
        self.groups[lane]['accepted']+=1
        self._decision(lane,market['condition_id'],'PAPER_ENTRY_SUBMITTED',{'side':candidate['side'],'quantity':sized['quantity'],
            'quote':quote,'order_id':order.order_id,'budget_usd':sized['budget']},now)

    def _route_exit(self,lane,market,token,tier,now):
        broker=self.brokers[lane];group=self.groups[lane];book=self.books.get(token)
        if book is None or not 0<=now-book.fetched_at<=self.cfg.max_book_age_sec:return
        existing=group['pending'].get(token)
        if existing:
            order=broker.orders.get(existing['order_id'])
            if order and order.status not in TERMINAL:
                broker.cancel(order.order_id,now=now)
                existing.update(cancel_requested=True,force_tier=tier)
                return
            group['pending'].pop(token,None)
        inv=broker.inventory(token);quantity=math.floor(inv['available_quantity']*100)/100
        if quantity<self.cfg.min_order_size-1e-9:return
        if tier=='profit' and book.best_ask is not None and book.best_bid is not None and book.best_ask>book.best_bid:
            quote=book.best_ask;kind='GTC';post_only=True;phase='maker';ttl=self.cfg.profit_maker_ttl_sec
        else:
            if book.best_bid is None:return
            quote=max(market['tick_size'],book.best_bid-market['tick_size']);kind='FAK';post_only=False;phase='taker';ttl=.5
        order=broker.submit('SELL',token,quantity,quote,kind=kind,post_only=post_only,now=now)
        group['pending'][token]={'order_id':order.order_id,'kind':'exit','phase':phase,'deadline':now+ttl,
            'market_id':market['condition_id'],'tier':tier,'quantity':quantity,'created_at':now}
        self._decision(lane,market['condition_id'],'PAPER_EXIT_SUBMITTED',{'tier':tier,'quantity':quantity,
            'quote':quote,'order_id':order.order_id,'route':phase},now)

    def _pending(self,lane,signal,now):
        broker=self.brokers[lane];group=self.groups[lane]
        for token,pending in list(group['pending'].items()):
            order=broker.orders.get(pending['order_id'])
            if order is None:raise ValueError('Persisted Paper order evidence is missing')
            terminal=order.status in TERMINAL
            if not terminal:
                if now>=pending['deadline'] and pending['phase']=='maker' and not pending.get('cancel_requested'):
                    broker.cancel(order.order_id,now=now);pending['cancel_requested']=True
                continue
            group['pending'].pop(token,None)
            market=self.markets[pending['market_id']]
            if pending['kind']=='entry' and pending['phase']=='maker' and order.remaining_size>=self.cfg.min_order_size-1e-9:
                if group.get('coverage_block') or now>=self.started_at+self.cfg.duration_hours*3600:continue
                allowed,why,_=self._daily_gate(lane,now)
                candidate,reason=self._base(market,signal,now,count=False)
                if not allowed or candidate is None or candidate['token']!=token:continue
                # Previously filled inventory consumes the original intent's
                # budget; it is not a second independent BUY allowance.
                inv=broker.inventory(token)
                remaining_budget=max(0.,pending['budget']-inv['cost_usd']-inv['entry_fees_usd'])
                schedule=FeeSchedule(**market['fee_schedule']);ask=candidate['book'].best_ask
                fee_one=float(schedule.fee(1,ask,role='TAKER',conservative=True))
                qty=math.floor(min(order.remaining_size,remaining_budget/(ask+fee_one),max(0.,broker.cash-float(broker.reserved_cash()))/(ask+fee_one))*100)/100
                if qty<self.cfg.min_order_size-1e-9:continue
                estimate=estimate_execution(candidate['book'],'BUY',qty,ask,schedule,now=now)
                if not estimate.available:continue
                sized={'quantity':qty,'estimate':estimate,'budget':remaining_budget}
                if lane=='FILTERED' and not self._filtered(market,candidate,sized,now)['allow']:continue
                replacement=broker.submit('BUY',token,qty,ask,kind='FOK',now=now)
                group['pending'][token]={**pending,'order_id':replacement.order_id,'phase':'taker','deadline':now+1.}
            elif pending['kind']=='exit' and pending.get('force_tier'):
                self._route_exit(lane,market,token,pending['force_tier'],now)
            elif pending['kind']=='exit' and pending['phase']=='maker' and order.remaining_size>=self.cfg.min_order_size-1e-9:
                # Profit fallback is admitted only while fresh executable net
                # proceeds still satisfy the same target; emergencies bypass.
                book=self.books.get(token);inv=broker.inventory(token)
                if book and book.best_bid and inv['quantity']>=self.cfg.min_order_size:
                    estimate=estimate_execution(book,'SELL',inv['quantity'],max(market['tick_size'],book.best_bid-market['tick_size']),
                        FeeSchedule(**market['fee_schedule']),now=now,require_complete=False)
                    net=evaluate_net_exit(estimate,position_size=inv['quantity'],
                        remaining_cost_usd=inv['cost_usd'],entry_fees_usd=inv['entry_fees_usd'],target_fraction=self.cfg.profit_target_fraction,
                        profit_buffer_usd=self.cfg.profit_target_ticks*market['tick_size']*estimate.filled_size)
                    if net.should_exit:self._route_exit(lane,market,token,'profit_taker',now)

    def _exits(self,lane,now):
        broker=self.brokers[lane];group=self.groups[lane]
        for market in self.markets.values():
            rem=market['end_ts']-now
            if rem<=0:continue
            for token in (market['up_token'],market['down_token']):
                inv=broker.inventory(token);qty=inv['quantity'];book=self.books.get(token)
                if qty<self.cfg.min_order_size-1e-9 or book is None or book.best_bid is None or not 0<=now-book.fetched_at<=self.cfg.max_book_age_sec:continue
                average=inv['cost_usd']/qty
                stop=book.best_bid<=average*(1-self.cfg.reversal_held_bid_drawdown)
                counts=group['stop_counts'];stamps=group.setdefault('stop_stamps',{})
                if stamps.get(token)!=book.fetched_at:
                    counts[token]=counts.get(token,0)+1 if stop else 0
                    stamps[token]=book.fetched_at
                # Distinct public frame timestamps, never HTTP retry count.
                if rem<=self.cfg.near_close_exit_window_sec:
                    self._route_exit(lane,market,token,'near_close',now);continue
                if rem<=self.cfg.reversal_exit_window_sec and counts[token]>=self.cfg.reversal_confirm_checks:
                    self._route_exit(lane,market,token,'stop',now);continue
                if token in group['pending']:continue
                estimate=estimate_execution(book,'SELL',qty,max(market['tick_size'],book.best_bid-market['tick_size']),
                    FeeSchedule(**market['fee_schedule']),now=now,require_complete=False)
                net=evaluate_net_exit(estimate,position_size=qty,
                    remaining_cost_usd=inv['cost_usd'],entry_fees_usd=inv['entry_fees_usd'],target_fraction=self.cfg.profit_target_fraction,
                    profit_buffer_usd=self.cfg.profit_target_ticks*market['tick_size']*estimate.filled_size)
                if net.should_exit:self._route_exit(lane,market,token,'profit',now)

    def process(self,market_id,books,signal,*,events=(),now=None,stream_health=None):
        now=time.time() if now is None else now;market=self.markets[market_id]
        replay_started=time.perf_counter()
        self.frame_count+=1;self.last_signal=signal
        valid_tokens={m[key] for m in self.markets.values() if not m.get('winner') for key in ('up_token','down_token')}
        clob_health=(stream_health or {}).get('clob',stream_health or {})
        invalid_tokens={str(token) for token,state in (clob_health.get('books') or {}).items()
                        if isinstance(state,dict) and state.get('snapshot_valid') is False}
        # Explicit stream invalidation overrides a seemingly fresh cached
        # timestamp. Resting Maker queues still consume genuine trade prints;
        # newly activating orders may not execute against the rejected depth.
        for token in invalid_tokens:
            self.books.pop(token,None)
            for broker in self.brokers.values():broker.books.pop(token,None)
        buffered_books={};applied_books=0;seen_books=0
        def next_wakeup():
            result=[]
            for broker in self.brokers.values():
                for order in broker.orders.values():
                    if order.status in TERMINAL:continue
                    if order.status=='PENDING':result.append(order.eligible_at)
                    if order.cancel_at is not None:result.append(order.cancel_at)
                    if order.expiration is not None:result.append(order.expiration)
            return min(result) if result else math.inf
        wakeup=next_wakeup()
        def flush_books():
            nonlocal applied_books
            for token,event in buffered_books.items():
                if token in invalid_tokens:continue
                received=float(event.get('received_ts') or event.get('received_at') or now)
                levels=self._stream_levels[token]
                bids=tuple(BookLevel(p,q) for p,q in sorted(levels['bids'].items(),reverse=True))
                asks=tuple(BookLevel(p,q) for p,q in sorted(levels['asks'].items()))
                book=TopOfBook(bids[0].price if bids else None,bids[0].size if bids else 0.,
                    asks[0].price if asks else None,asks[0].size if asks else 0.,bids,asks,received)
                self.books[token]=book
                # The WS sequence is process-local, not a durable exchange
                # sequence. Broker freshness uses receive timestamps; replay
                # must not reject a new connection's smaller local cursor.
                for broker in self.brokers.values():broker.on_book(token,book)
                applied_books+=1
            buffered_books.clear()
        for event in events:
            received=float(event.get('received_ts') or event.get('received_at') or now)
            if received>now:continue
            token=event.get('token_id')
            if token not in valid_tokens:continue
            if event.get('type')=='book':
                if event.get('is_delta'):
                    levels=self._stream_levels.get(token)
                    if levels is None or levels.get('generation')!=event.get('generation'):
                        if token not in self._missing_snapshot_reported:
                            self._missing_snapshot_reported.add(token)
                            self.data_gap('PUBLIC_DELTA_WITHOUT_SNAPSHOT',now=now)
                        continue
                    for change in event.get('changes',()):
                        side='bids' if str(change['side']).upper()=='BUY' else 'asks'
                        price,size=float(change['price']),float(change['size'])
                        if size>0:levels[side][price]=size
                        else:levels[side].pop(price,None)
                else:
                    self._stream_levels[token]={'bids':{float(x['price']):float(x['size']) for x in event.get('bids',())},
                        'asks':{float(x['price']):float(x['size']) for x in event.get('asks',())},'generation':event.get('generation')}
                buffered_books[token]=event;seen_books+=1
                # Only activation/cancellation needs intervening books.
                # A resting Maker's queue changes solely on actual prints;
                # redundant full-book frames must not consume the exit loop.
                if received>=wakeup:
                    flush_books()
                    for broker in self.brokers.values():broker.advance(received)
                    wakeup=next_wakeup()
            elif event.get('type')=='trade' and event.get('size') is not None:
                # Any due order must activate against the last book observed
                # BEFORE this trade, never against the end-of-batch snapshot.
                if received>=wakeup:flush_books()
                for broker in self.brokers.values():
                    broker.on_trade(token,event['price'],event['size'],event['side'],received,
                                    str(event.get('event_id') or event.get('trade_id') or event.get('sequence')),received_at=received)
                self.event_count+=1
                wakeup=next_wakeup()
        flush_books()
        # A batch-end snapshot is usable only at its own observed timestamp.
        # In particular it must never determine a preceding historical fill.
        for broker in self.brokers.values():
            for token,book in books.items():
                if token not in valid_tokens or token in invalid_tokens:continue
                previous=broker.books.get(token)
                if previous is None or book.fetched_at>previous.fetched_at:
                    broker.on_book(token,book)
            broker.advance(now)
        for token,book in books.items():
            if token not in valid_tokens or token in invalid_tokens:continue
            if token not in self.books or book.fetched_at>self.books[token].fetched_at:self.books[token]=book
        for lane in self.brokers:self._collect(lane)
        source_reason=self._source_reason(market,signal,now)
        if source_reason is None:
            self.features.observe(market_id,float(signal['source_ts']),float(signal['price']),float(signal['anchor']))
            rem=market['end_ts']-now
            if 0<rem<=self.cfg.calibration_observation_remaining_sec and market_id not in self.model._samples:
                delta=signal['price']-signal['anchor'];side='UP' if delta>=0 else 'DOWN'
                feat=self.features.features(market_id,side,now=now,remaining=rem,threshold=0.)
                if feat.get('ready') and feat.get('normalized_delta') is not None:
                    self.model.record(market_id,observed_at=now,end_ts=market['end_ts'],side=side,
                                      normalized_delta=feat['normalized_delta'],feature_hash=feat.get('feature_hash',''))
                    self.db.execute('INSERT OR IGNORE INTO calibration VALUES(?,?,?,?,?)',
                        (market_id,now,json.dumps(feat),None,None))
        for lane in self.brokers:
            self._pending(lane,signal,now);self._exits(lane,now);self._collect(lane)
        candidate,reason=self._base(market,signal,now)
        ended=now>=self.started_at+self.cfg.duration_hours*3600
        if candidate is not None:
            for lane in self.brokers:
                group=self.groups[lane]
                if group['entry_attempted'].get(market_id) or candidate['token'] in group['pending']:continue
                group['candidates']+=1
                group.setdefault('candidate_markets',{})[market_id]=True
                if group.get('coverage_block'):
                    self._decision(lane,market_id,'SKIP_PUBLIC_DATA_GAP',{'reasons':[group['coverage_block']]},now);continue
                if ended:
                    self._decision(lane,market_id,'SKIP_EXPERIMENT_ENDED',{'reasons':['EXPERIMENT_ENDED']},now);continue
                allowed,gate,_=self._daily_gate(lane,now)
                if not allowed:
                    self._decision(lane,market_id,'SKIP_DAILY_RISK',{'reasons':[gate]},now);continue
                sized,size_reason=self._budget_size(lane,market,candidate,now)
                if sized is None:
                    self._decision(lane,market_id,'SKIP_EXECUTION_COST',{'reasons':[size_reason]},now);continue
                if lane=='FILTERED':
                    verdict=self._filtered(market,candidate,sized,now)
                    if not verdict['allow']:
                        self._decision(lane,market_id,'SKIP_PAPER_FILTER',verdict,now);continue
                self._submit_entry(lane,market,candidate,sized,now)
        elif self.frame_count%4==0:
            for lane in self.brokers:self._decision(lane,market_id,'SKIP_BASE_RULE',{'reasons':[reason]},now)
        self.last_health={'status':'SOURCE_BLOCKED' if source_reason else 'RUNNING','mode':'paper',
            'source_reason':source_reason,'last_frame_at':now,'stream':stream_health or {},
            'signal_source':signal.get('source'),'signal_window_sec':signal.get('window_sec'),
            'input_book_events':seen_books,'replayed_book_events':applied_books,
            'coalesced_book_events':seen_books-applied_books,
            'book_execution_blocked_tokens':sorted(invalid_tokens),
            'decision_processing_ms':(time.perf_counter()-replay_started)*1000.}
        self.db.commit()
        if now-self.last_persist>=1.:
            self.persist(now);self.last_persist=now

    def resolve(self,market_id,winner,*,now,source='gamma_closed_outcome_prices'):
        market=self.markets.get(market_id)
        if not market or market.get('winner'):return
        if winner not in {'UP','DOWN'} or now<market['end_ts'] or not source.startswith('gamma_closed'):
            raise ValueError('A proved official closed outcome is required')
        market['winner']=winner;market['resolved_at']=now
        for lane,broker in self.brokers.items():
            for token,side in ((market['up_token'],'UP'),(market['down_token'],'DOWN')):
                broker.settle(token,1. if side==winner else 0.,now,f'{market_id}:{winner}:{token}')
                self.groups[lane]['pending'].pop(token,None)
            self._collect(lane)
        self._prune_settled_cache(market)
        self.model.resolve(market_id,winner,resolved_at=now,source=source)
        self.db.execute('UPDATE windows SET winner=?,resolved_at=? WHERE market_id=?',(winner,now,market_id))
        self.db.execute('UPDATE calibration SET winner=?,resolved_at=? WHERE market_id=?',(winner,now,market_id))
        self.db.commit();self.persist(now)

    def _prune_settled_cache(self,market):
        """Discard depth only after proved settlement and zero inventory.

        Markets, official payouts, orders, fills and calibration are durable
        audit evidence. The transient full depth for a closed window is not.
        This guard deliberately retains every unresolved or non-flat token.
        """
        if market.get('winner') not in {'UP','DOWN'}:return False
        tokens=(market['up_token'],market['down_token'])
        for broker in self.brokers.values():
            if any(token not in broker._settled or broker.inventory(token)['quantity']>1e-9 for token in tokens):return False
            if any(order.token_id in tokens and order.status not in TERMINAL for order in broker.orders.values()):return False
        for token in tokens:
            self.books.pop(token,None);self._stream_levels.pop(token,None)
            self._missing_snapshot_reported.discard(token)
            for broker in self.brokers.values():
                broker.books.pop(token,None)
                broker._book_consumed.pop(token,None)
                broker._book_sequence.pop(token,None)
                broker._last_trade_ts.pop(token,None)
                for key in [key for key in broker.queues if key[0]==token]:broker.queues.pop(key,None)
            for group in self.groups.values():
                group.get('stop_counts',{}).pop(token,None)
                group.get('stop_stamps',{}).pop(token,None)
        self.confirm.pop(market['condition_id'],None)
        self.features._markets.pop(market['condition_id'],None)
        return True

    def summary(self,now=None):
        now=time.time() if now is None else now
        groups={}
        for lane,broker in self.brokers.items():
            eq,complete,count=self._equity(lane,now)
            group=self.groups[lane]
            if complete:
                group['max_equity']=max(group['max_equity'],eq)
                group['max_drawdown_usd']=max(group['max_drawdown_usd'],group['max_equity']-eq)
            allowed,reason,daily=self._daily_gate(lane,now)
            positions=[]
            for market in self.markets.values():
                for token in (market['up_token'],market['down_token']):
                    inv=broker.inventory(token)
                    if inv['quantity']>1e-9:positions.append({'market_id':market['condition_id'],'market_slug':market['market_slug'],
                        'side':'UP' if token==market['up_token'] else 'DOWN','entry_price':inv['cost_usd']/inv['quantity'],
                        'token_id':token,**inv})
            groups[lane]={'label':'生产参数基线' if lane=='BASELINE' else '过滤与净优势',
                'mode':'paper','virtual_capital_usd':self.cfg.capital_usd,'cash_usd':broker.cash,
                'equity_usd':eq if complete else None,'equity_complete':complete,
                'net_pnl_usd':eq-self.cfg.capital_usd if complete else None,
                'realized_pnl_usd':group['realized_pnl_usd'],'fees_usd':group['fees_usd'],
                'fills':group['fills'],'open_positions_count':count,'pending_orders':len(group['pending']),
                'candidates':group['candidates'],'accepted':group['accepted'],'blocked':group['blocked'],
                'candidate_markets':len(group.get('candidate_markets',{})),'candidate_observations':group['candidates'],
                'last_decision':group['last_decision'],'max_drawdown_usd':group['max_drawdown_usd'],
                'daily_net_pnl_usd':daily,'daily_allow_entries':allowed,'daily_block_reason':reason,
                'positions':positions,'costs_included':True,'execution_model':'shared_latency_queue_partial_fills_v1'}
            groups[lane]['daily_rows']=sorted(self.daily_rows.get(lane,{}).values(),key=lambda x:x['day'],reverse=True)
            groups[lane]['comparison_coverage_complete']=not bool(group.get('coverage_block'))
            groups[lane]['coverage_block']=group.get('coverage_block')
        warmup=self.model.progress()
        elapsed=max(0.,now-self.started_at)
        return {'schema_version':1,'version':self.VERSION,'mode':'paper','live_trading_allowed':False,
            'config_sha256':self.cfg.digest(),'configuration':asdict(self.cfg),'started_at':self.started_at,
            'validation_after_ts':self.started_at+self.cfg.validation_after_hours*3600,
            'ends_at':self.started_at+self.cfg.duration_hours*3600,'elapsed_hours':elapsed/3600,
            'validation_complete':False,'validation_state':'COLLECTING' if elapsed<self.cfg.validation_after_hours*3600 else 'READY_FOR_REVIEW',
            'experiment_state':'DRAINING' if elapsed>=self.cfg.duration_hours*3600 else 'RUNNING',
            'updated_at':now,'health':{**self.last_health,'runner_running':self.runner_running,'worker_pid':os.getpid()},'worker_pid':os.getpid(),'groups':groups,'calibration':warmup,
            'warmup_note':'过滤组在对应概率桶达到独立已结算样本门槛前不新开仓；零成交可能是正常校准等待。',
            'frame_count':self.frame_count,'market_trade_events':self.event_count,
            'comparison_scope':'same_public_frames_same_fees_same_latency_distinct_virtual_ledgers',
            'baseline_scope':'production_parameter_rules_with_corrected_public_source_and_cost_model',
            'result_note':'运行48–72小时仅形成待复核样本，不自动宣称盈利或切换实盘。'}

    def persist(self,now):
        summary=self.summary(now)
        state={'version':self.VERSION,'config_sha256':self.cfg.digest(),'started_at':self.started_at,
            'brokers':{lane:b.snapshot() for lane,b in self.brokers.items()},'groups':self.groups,
            'markets':self.markets,'day_state':self.day_state,'model':self.model.snapshot(),
            'event_count':self.event_count,'frame_count':self.frame_count,'last_equity':self.last_equity,
            'daily_rows':self.daily_rows}
        atomic_json(self.directory/'experiment-state.json',state)
        atomic_json(self.directory/'summary.json',summary)

    def close(self):
        self.db.commit();self.db.close()
