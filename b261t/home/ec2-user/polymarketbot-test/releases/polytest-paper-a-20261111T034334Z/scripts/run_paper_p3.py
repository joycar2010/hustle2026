"""Run an isolated public-data-only Paper baseline/filter comparison."""
from pathlib import Path
import argparse
import logging
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bot.paper_public_runner import run

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',required=True,help='Public allowlisted JSON; never .env')
    parser.add_argument('--state-dir',required=True,help='New isolated experiment directory')
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    run(args.config,args.state_dir)
