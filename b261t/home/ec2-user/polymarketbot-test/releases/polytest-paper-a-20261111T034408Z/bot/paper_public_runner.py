"""Public-data-only runtime for the isolated P3 comparison.

No environment or credential file is loaded. Only allowlisted JSON settings,
public Gamma, public market WS and public Chainlink RTDS are consumed.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict
import gzip
import json
import logging
import math
import queue
import signal as signals
from pathlib import Path
import re
import shutil
import threading
import time
from urllib.parse import urlsplit

import requests
import websockets

from bot.clob_stream import ClobStreams
from bot.markets import _parse_market
from bot.paper_comparison import PaperComparison,PaperComparisonConfig,atomic_json

log=logging.getLogger('paper-p3')


class PublicTwapFeed:
    def __init__(self,cfg):
        self.cfg=cfg;self.samples=deque(maxlen=1800);self.anchors={}
        self.stop_event=threading.Event();self.lock=threading.RLock()
        self.connected=False;self.last_received=0.;self.error_type=None;self.thread=None

    def start(self):
        self.thread=threading.Thread(target=self._run,name='paper-public-twap',daemon=True);self.thread.start()

    def stop(self):self.stop_event.set()

    def subscription(self):
        # This RTDS TWAP service emits only an initial history response when
        # a symbol filter is supplied. Subscribe to updates without that
        # server-side filter; ingest enforces BTC/USD and 60s locally.
        return {'action':'subscribe','subscriptions':[{'topic':self.cfg.rtds_topic,'type':'update'}]}

    def ingest(self,message,*,received_at=None):
        received=time.time() if received_at is None else received_at
        if not isinstance(message,dict) or message.get('topic')!=self.cfg.rtds_topic:return False
        payload=message.get('payload') or {}
        if str(payload.get('symbol','')).lower()!='btc/usd' or payload.get('window_s')!=self.cfg.expected_twap_seconds:return False
        rows=payload.get('data') if isinstance(payload.get('data'),list) else [payload]
        accepted=False
        with self.lock:
            for row in rows:
                try:
                    stamp=float(row['timestamp']);stamp=stamp/1000 if stamp>10_000_000_000 else stamp
                    value=float(row['value'])
                    if not math.isfinite(stamp) or not math.isfinite(value) or value<=0 or stamp>received+.5:continue
                except (KeyError,ValueError,TypeError,OverflowError):continue
                if self.samples and stamp<=self.samples[-1]['ts']:continue
                self.samples.append({'ts':stamp,'value':value,'received_at':received,'window_sec':payload['window_s']})
                accepted=True
            if accepted:self.last_received=received
        return accepted

    async def _connection(self):
        async with websockets.connect(self.cfg.rtds_ws_url,ping_interval=10,ping_timeout=10,close_timeout=2) as ws:
            await ws.send(json.dumps(self.subscription()))
            self.connected=True;last_ping=0.
            try:
                while not self.stop_event.is_set():
                    if time.time()-last_ping>=5.:
                        await ws.send('PING');last_ping=time.time()
                    try:raw=await asyncio.wait_for(ws.recv(),timeout=1.)
                    except asyncio.TimeoutError:continue
                    if raw in ('PING',b'PING'):
                        await ws.send('PONG');continue
                    if raw in ('PONG',b'PONG','',b''):continue
                    try:self.ingest(json.loads(raw))
                    except (ValueError,TypeError):continue
            finally:self.connected=False

    def _run(self):
        backoff=1.
        while not self.stop_event.is_set():
            try:asyncio.run(self._connection());backoff=1.
            except Exception as exc:self.error_type=type(exc).__name__
            self.stop_event.wait(backoff);backoff=min(backoff*2,15.)

    def anchor(self,market):
        if market.condition_id in self.anchors:return self.anchors[market.condition_id]
        with self.lock:
            near=[s for s in self.samples if abs(s['ts']-market.start_ts)<.01]
        if near:
            sample=min(near,key=lambda s:abs(s['ts']-market.start_ts))
            result={'price':sample['value'],'source':'chainlink_rtds_exact_window_anchor',
                    'source_ts':sample['ts'],'window_sec':self.cfg.expected_twap_seconds,'verified':True}
        else:
            # Official public candle endpoint requested with the contract's
            # explicit TWAP window; never use Binance or previous candle close.
            response=requests.get('https://polymarket.com/api/chainlink-candles',params={'symbol':'BTC','interval':'5m',
                'limit':30,'twapEnabled':'true','twapLookbackSeconds':self.cfg.expected_twap_seconds},timeout=5)
            response.raise_for_status();data=response.json();candles=data.get('candles') if isinstance(data,dict) else data
            result=None
            for row in candles or []:
                if int(row.get('time',0))==int(market.start_ts):
                    value=float(row['open'])
                    if math.isfinite(value) and value>0:
                        result={'price':value,'source':'chainlink_official_candles_explicit_twap',
                            'source_ts':market.start_ts,'window_sec':self.cfg.expected_twap_seconds,'verified':True}
                        break
            if result is None:raise ValueError('Official matching-window anchor is unavailable')
        self.anchors[market.condition_id]=result
        return result

    def signal(self,market,*,now):
        with self.lock:latest=dict(self.samples[-1]) if self.samples else None
        if latest is None:return {'available':False,'reason':'WAITING_SETTLEMENT_TWAP','window_sec':self.cfg.expected_twap_seconds}
        if not 0<=now-latest['ts']<=self.cfg.signal_max_age_sec or now-latest['received_at']>self.cfg.signal_max_age_sec:
            return {'available':False,'reason':'SETTLEMENT_TWAP_STALE','window_sec':self.cfg.expected_twap_seconds}
        # Network anchor discovery is performed only by PublicMetadataWorker.
        # The decision/exit loop may never wait for a REST request.
        anchor=self.anchors.get(market.condition_id)
        if anchor is None:
            return {'available':False,'reason':'OFFICIAL_WINDOW_ANCHOR_UNAVAILABLE','window_sec':self.cfg.expected_twap_seconds}
        return {'available':True,'source':'chainlink_rtds_twap','source_ts':latest['ts'],'received_at':latest['received_at'],
            'window_sec':latest['window_sec'],'price':latest['value'],'anchor':anchor['price'],
            'anchor_source':anchor['source'],'anchor_source_ts':anchor['source_ts'],'anchor_verified':anchor['verified']}

    def health(self):
        with self.lock:latest=self.samples[-1]['ts'] if self.samples else None
        return {'connected':self.connected,'topic':self.cfg.rtds_topic,'window_sec':self.cfg.expected_twap_seconds,
                'last_source_ts':latest,'last_received_at':self.last_received,'error_type':self.error_type}


def verify_metadata(metadata,expected_window):
    text=' '.join(str(metadata.get(k) or '') for k in ('description','resolutionSource','resolution_source')).lower()
    if 'chainlink' not in text or 'twap' not in text or not re.search(r'\b'+str(expected_window)+r'[\s-]*(?:second|sec|s)\b',text):
        raise ValueError('Official contract TWAP source/window could not be verified')
    return {**metadata,'_verified_twap_seconds':expected_window}


def fetch_market(cfg,now):
    slug='btc-updown-5m-'+str(int(now//300)*300)
    response=requests.get(cfg.gamma_host.rstrip('/')+'/markets',params={'slug':slug,'limit':1},timeout=5)
    response.raise_for_status();rows=response.json()
    if not isinstance(rows,list) or not rows:raise ValueError('Current official 5m market unavailable')
    metadata=verify_metadata(rows[0],cfg.expected_twap_seconds)
    market=_parse_market(metadata)
    if market is None or not market.start_ts<=now<market.end_ts:raise ValueError('Official market is not current')
    return market,metadata


def official_winner(metadata):
    if metadata.get('closed') is not True:return None
    prices=metadata.get('outcomePrices');outcomes=metadata.get('outcomes')
    if isinstance(prices,str):prices=json.loads(prices)
    if isinstance(outcomes,str):outcomes=json.loads(outcomes)
    if not isinstance(prices,list) or not isinstance(outcomes,list) or len(prices)!=2 or len(outcomes)!=2:return None
    values=[float(v) for v in prices]
    if sorted(values)!=[0.,1.]:return None
    winner=str(outcomes[values.index(1.)]).upper()
    return winner if winner in {'UP','DOWN'} else None


class PublicMetadataWorker:
    """Slow public REST discovery/anchor/resolution never blocks execution."""
    def __init__(self,cfg,feed):
        self.cfg=cfg;self.feed=feed;self.stop_event=threading.Event();self.lock=threading.RLock()
        self.tracked={};self.discoveries=deque();self.resolutions=deque();self.error_type=None;self.thread=None

    def track(self,markets):
        with self.lock:
            for market in markets:
                if not market.get('winner'):self.tracked.setdefault(market['condition_id'],dict(market))

    def drain(self):
        with self.lock:
            found=list(self.discoveries);resolved=list(self.resolutions)
            self.discoveries.clear();self.resolutions.clear()
        return found,resolved

    def start(self):
        self.thread=threading.Thread(target=self._run,name='paper-public-metadata',daemon=True);self.thread.start()

    def stop(self):self.stop_event.set()

    def _run(self):
        last_discovery=0.;last_resolve=0.;market=None;known=None;anchor_attempt=0.
        while not self.stop_event.is_set():
            now=time.time()
            if now-last_discovery>=2. and (market is None or now>=market.end_ts or now-last_discovery>=30.):
                try:
                    found,metadata=fetch_market(self.cfg,now)
                    market=found
                    if known!=market.condition_id:
                        with self.lock:self.discoveries.append((market,metadata))
                        known=market.condition_id
                    self.error_type=None
                except (requests.RequestException,ValueError,TypeError,KeyError) as exc:self.error_type=type(exc).__name__
                last_discovery=time.time()
            if market is not None and market.condition_id not in self.feed.anchors and now-anchor_attempt>=10.:
                try:self.feed.anchor(market)
                except (requests.RequestException,ValueError,TypeError,KeyError) as exc:self.error_type=type(exc).__name__
                anchor_attempt=time.time()
            if now-last_resolve>=15.:
                with self.lock:unresolved=[dict(m) for m in self.tracked.values() if m['end_ts']<now]
                for old in unresolved[:10]:
                    if self.stop_event.is_set():break
                    try:
                        response=requests.get(self.cfg.gamma_host.rstrip('/')+'/markets',
                            params={'slug':old['market_slug'],'closed':'true','limit':1},timeout=3)
                        response.raise_for_status();rows=response.json()
                        exact=next((r for r in rows if str(r.get('conditionId','')).lower()==str(old['condition_id']).lower()),None) if isinstance(rows,list) else None
                        winner=official_winner(exact) if exact else None
                        if winner:
                            with self.lock:
                                self.resolutions.append((old['condition_id'],winner,time.time()))
                                self.tracked.pop(old['condition_id'],None)
                    except (requests.RequestException,ValueError,TypeError,KeyError) as exc:self.error_type=type(exc).__name__
                last_resolve=time.time()
            self.stop_event.wait(.5)


class PublicRecorder:
    """Compact book changes and all prints, in hourly gzip public journals."""
    def __init__(self,directory):
        self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.file=None;self.hour=None;self.previous={};self.last_flush=0.

    def write(self,event):
        now=float(event.get('received_ts') or event.get('ts') or time.time())
        hour=datetime_hour(now)
        if self.hour!=hour:
            if self.file:self.file.close()
            path=self.directory/f'public-{hour}.jsonl.gz'
            self.file=gzip.open(path,'ab',compresslevel=1);self.hour=hour
            path.chmod(0o600);self.previous={}
        row=event
        if event.get('type')=='book' and event.get('is_delta'):
            # Compact WS changes already carry exact zero-size deletions.
            # They are the raw public evidence; do not rebuild depth here.
            row={**event,'type':'book_delta'}
        elif event.get('type')=='book':
            token=event['token_id'];current={side:{str(x['price']):x['size'] for x in event[side]} for side in ('bids','asks')}
            previous=self.previous.get(token)
            if previous is not None:
                delta={side:[{'price':float(p),'size':current[side].get(p,0.)}
                    for p in set(previous[side])|set(current[side]) if previous[side].get(p,0.)!=current[side].get(p,0.)]
                    for side in ('bids','asks')}
                row={k:v for k,v in event.items() if k not in ('bids','asks')}
                row.update(type='book_delta',**delta)
                if not delta['bids'] and not delta['asks']:return
            self.previous[token]=current
        self.file.write((json.dumps(row,sort_keys=True,separators=(',',':'),allow_nan=False)+'\n').encode())
        if now-self.last_flush>=1.:
            self.file.flush();self.last_flush=now

    def close(self):
        if self.file:self.file.close()


class AsyncPublicRecorder:
    """Bounded asynchronous journal; backlog/error permanently fails closed."""
    def __init__(self,directory,*,max_events=8192,writer_factory=PublicRecorder):
        self.writer=writer_factory(directory);self.queue=queue.Queue(maxsize=64)
        self.max_events=max_events;self.pending_events=0;self.written_events=0
        self.error_type=None;self.overflow=False;self.stop_event=threading.Event();self.lock=threading.RLock()
        self.thread=threading.Thread(target=self._run,name='paper-public-journal',daemon=True);self.thread.start()

    def submit_batch(self,events):
        if not events:return True
        with self.lock:
            if self.error_type or self.overflow:return False
            if self.pending_events+len(events)>self.max_events or self.queue.full():
                self.overflow=True;return False
            self.pending_events+=len(events)
            self.queue.put_nowait(tuple(events))
        return True

    def write(self,event):return self.submit_batch((event,))

    def health(self):
        with self.lock:return {'thread_alive':self.thread.is_alive(),'queued_events':self.pending_events,
            'capacity_events':self.max_events,'written_events':self.written_events,
            'overflow':self.overflow,'error_type':self.error_type,
            'coverage_complete':not self.overflow and self.error_type is None}

    def _run(self):
        try:
            while not self.stop_event.is_set() or not self.queue.empty():
                try:batch=self.queue.get(timeout=.2)
                except queue.Empty:continue
                try:
                    for event in batch:self.writer.write(event)
                    with self.lock:self.written_events+=len(batch)
                finally:
                    with self.lock:self.pending_events-=len(batch)
                    self.queue.task_done()
        except Exception as exc:
            with self.lock:self.error_type=type(exc).__name__
        finally:self.writer.close()

    def close(self):
        self.stop_event.set();self.thread.join(timeout=10.)
        if self.thread.is_alive():
            with self.lock:self.error_type=self.error_type or 'JournalFlushTimeout'


def datetime_hour(now):
    from datetime import datetime,timezone
    return datetime.fromtimestamp(now,timezone.utc).strftime('%Y%m%dT%H')


def run(config_path,state_dir):
    cfg=PaperComparisonConfig.read(config_path)
    # Only public service endpoints; no arbitrary URL/config files accepted.
    for value,allowed in ((cfg.clob_host,{'clob.polymarket.com'}),(cfg.gamma_host,{'gamma-api.polymarket.com'}),
                          (cfg.rtds_ws_url,{'ws-live-data.polymarket.com'})):
        if urlsplit(value).hostname not in allowed:raise ValueError('Unapproved public endpoint')
    state_dir=Path(state_dir);state_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
    import fcntl
    lock=(state_dir/'runner.lock').open('a+')
    fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    experiment=PaperComparison(cfg,state_dir)
    streams=ClobStreams.from_cfg(cfg,authenticated=False,ring_size=4096,compact_events=True)
    feed=PublicTwapFeed(cfg);recorder=AsyncPublicRecorder(state_dir/'public-events')
    metadata_worker=PublicMetadataWorker(cfg,feed);metadata_worker.track(experiment.markets.values())
    stop_event=threading.Event();previous_handlers={}
    def request_stop(signum,frame):stop_event.set()
    if threading.current_thread() is threading.main_thread():
        for signum in (signals.SIGTERM,signals.SIGINT):
            previous_handlers[signum]=signals.signal(signum,request_stop)
    streams.start();feed.start();metadata_worker.start()
    experiment.runner_running=True
    market=None;cursor=0;last_wait_summary=0.;generation=None;journal_blocked=False
    if any(o.status not in {'FILLED','CANCELLED','REJECTED','EXPIRED','CLOSED_UNFILLED','SETTLED_CANCELLED'}
           for b in experiment.brokers.values() for o in b.orders.values()):
        experiment.data_gap('RUNNER_RESTART_WITH_RESTING_ORDERS',now=time.time())
    try:
        while not stop_event.is_set():
            now=time.time()
            if shutil.disk_usage(state_dir).free<1024**3:
                experiment.data_gap('PUBLIC_RECORDER_DISK_LOW',now=now)
            discoveries,resolutions=metadata_worker.drain()
            for found,metadata in discoveries:
                try:experiment.add_market(found,metadata,now=now)
                except (ValueError,TypeError,KeyError) as exc:
                    experiment.last_health={'status':'OFFICIAL_METADATA_REJECTED','mode':'paper','error_type':type(exc).__name__}
                    continue
                market=found;metadata_worker.track(experiment.markets.values())
                tokens={market.up_token,market.down_token};conditions={market.condition_id}
                for old in experiment.markets.values():
                    if old['end_ts']>now and not old.get('winner'):
                        tokens.update((old['up_token'],old['down_token']));conditions.add(old['condition_id'])
                streams.subscribe(tokens,conditions)
            for market_id,winner,resolved_at in resolutions:
                experiment.resolve(market_id,winner,now=resolved_at)
            if market is None:
                experiment.last_health={'status':'WAITING_OFFICIAL_MARKET','mode':'paper','error_type':metadata_worker.error_type}
                if now-last_wait_summary>=1.:experiment.persist(now);last_wait_summary=now
                stop_event.wait(.25);continue
            health=streams.health();oldest=health.get('market_oldest_sequence')
            if cursor and oldest is not None and cursor<int(oldest)-1:
                experiment.data_gap('MARKET_EVENT_CURSOR_GAP',now=now)
            current_generation=health.get('market',{}).get('generation')
            active_orders=any(
                o.status not in {'FILLED','CANCELLED','REJECTED','EXPIRED','CLOSED_UNFILLED','SETTLED_CANCELLED'}
                for b in experiment.brokers.values() for o in b.orders.values())
            if generation is not None and current_generation!=generation and active_orders:
                experiment.data_gap('MARKET_RECONNECT_WITH_RESTING_ORDERS',now=now)
            elif health.get('market',{}).get('connected') is False and active_orders:
                experiment.data_gap('MARKET_DISCONNECT_WITH_RESTING_ORDERS',now=now)
            generation=current_generation
            events,last_cursor=streams.market_events(cursor)
            if not recorder.submit_batch(events) and not journal_blocked:
                experiment.data_gap('PUBLIC_JOURNAL_BACKLOG_OR_FAILURE',now=now);journal_blocked=True
            cursor=last_cursor
            books={}
            for token in (market.up_token,market.down_token):
                book=streams.latest_book(token,max_age_sec=cfg.max_book_age_sec)
                if book is not None:books[token]=book
            signal=feed.signal(market,now=time.time())
            frame_time=time.time()
            experiment.process(market.condition_id,books,signal,events=events,now=frame_time,
                               stream_health={'clob':health,'settlement_signal':feed.health(),'journal':recorder.health()})
            if not recorder.write({'type':'decision_frame','ts':frame_time,'market_id':market.condition_id,'signal':signal,
                            'last_market_sequence':cursor}) and not journal_blocked:
                experiment.data_gap('PUBLIC_JOURNAL_BACKLOG_OR_FAILURE',now=time.time());journal_blocked=True
            stop_event.wait(max(.05,cfg.poll_interval_sec))
    except KeyboardInterrupt:
        log.info('Paper comparison stopped by operator')
    finally:
        experiment.runner_running=False
        experiment.last_health={**experiment.last_health,'runner_running':False,'stopped_at':time.time()}
        streams.stop();feed.stop();metadata_worker.stop();recorder.close()
        experiment.last_health['journal']=recorder.health()
        if not recorder.health()['coverage_complete']:
            experiment.data_gap('PUBLIC_JOURNAL_BACKLOG_OR_FAILURE',now=time.time())
        experiment.persist(time.time());experiment.close();lock.close()
        for signum,handler in previous_handlers.items():signals.signal(signum,handler)
