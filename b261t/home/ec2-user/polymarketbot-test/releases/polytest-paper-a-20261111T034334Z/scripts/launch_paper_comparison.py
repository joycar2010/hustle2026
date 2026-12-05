"""Select an immutable config experiment; exec the credential-free Paper runner."""
from pathlib import Path
import argparse
import json
import os
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bot.paper_comparison import PaperComparisonConfig,atomic_json

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',required=True)
    args=parser.parse_args();root=Path(args.root).resolve()
    cfg=PaperComparisonConfig.read(root/'public-config.json');digest=cfg.digest()
    previous={}
    try:previous=json.loads((root/'current.json').read_text())
    except (OSError,ValueError):pass
    if previous.get('config_sha256')==digest:
        directory=(root/previous['directory']).resolve()
        if directory.parent!=root/'runs':raise ValueError('Invalid experiment path')
    else:
        relative='runs/'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+digest[:12]
        directory=root/relative;directory.mkdir(parents=True,mode=0o700)
        atomic_json(directory/'config.json',json.loads((root/'public-config.json').read_text()))
        atomic_json(root/'current.json',{'directory':relative,'config_sha256':digest,'created_at':time.time()})
    # The child receives only public runtime paths, even if the launching
    # service accidentally inherited an AWS or wallet credential environment.
    release=Path(__file__).resolve().parents[1]
    (release/'bot_btc.pid').write_text(str(os.getpid()),encoding='ascii')
    (release/'bot.mode').write_text('paper',encoding='ascii')
    clean={'PATH':'/usr/local/bin:/usr/bin:/bin','PYTHONPATH':str(release),
           'PYTHONUNBUFFERED':'1','BTC_LIVE_ENABLED':'false','LANG':'C.UTF-8'}
    os.execve(sys.executable,[sys.executable,str(release/'scripts/run_paper_p3.py'),
        '--config',str(directory/'config.json'),'--state-dir',str(directory)],clean)
