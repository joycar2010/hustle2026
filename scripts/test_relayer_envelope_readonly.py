"""Read-only Relayer WALLET envelope validation.
No Relayer POST or CLOB order endpoint is called.
"""
import os
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bot.live_executor import WalletEnvelopeAdapter, RedemptionCandidate

def main():
    a=WalletEnvelopeAdapter()
    nonce=a.fetch_wallet_nonce()
    candidate=RedemptionCandidate(proxy_wallet=a.deposit_wallet, condition_id='0x'+'00'*32)
    envelope=a.build_wallet_redeem_envelope(candidate, nonce=nonce['nonce'])
    headers=a.builder_headers(envelope)
    print('nonce_ok=true')
    print('envelope_type='+str(envelope.get('type')=='WALLET').lower())
    print('signature_present='+str(bool(envelope.get('signature'))).lower())
    print('signature_length='+str(len(envelope.get('signature',''))))
    print('calls='+str(len(envelope.get('depositWalletParams',{}).get('calls',[]))))
    print('deadline_future='+str(int(envelope['depositWalletParams']['deadline']) > __import__('time').time()).lower())
    print('builder_hmac_present='+str(bool(headers.get('POLY_BUILDER_SIGNATURE'))).lower())
    print('submit_called=false')
if __name__=='__main__':
    main()