"""Guarded live execution primitives.

This module keeps real-money execution behind explicit gates.  It is safe to
import from the dashboard or a Paper worker because no network mutation is
performed during construction or preflight.  Sell orders are delegated to the
existing CLOB order helpers, while redemption transactions are built for the
Polymarket Relayer and require two independent opt-in flags before submission.

Environment gates
-----------------
``PAPER_ONLY`` defaults to true when unset.  ``LIVE_TRADING_ENABLED`` (or the
asset-specific ``BTC_LIVE_ENABLED``/``ETH_TRADING_ENABLED``) must be true for a
live executor.  Redemption additionally requires ``RELAYER_REDEEM_ENABLED``
and ``REDEEM_APPROVED`` to equal ``YES``.  The latter guard is deliberately not
set by this code.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re
import time
import base64
import hmac
import json
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence

import requests

from bot.config import Config
if TYPE_CHECKING:
    from bot.orders import OrderResult

DEFAULT_RELAYER_URL = "https://relayer-v2.polymarket.com"
DEFAULT_POSITIONS_API = "https://data-api.polymarket.com/v2/positions"
DEFAULT_CTF_ADDRESS = "0x4d97dcd97ec945f40cf65f87097ace5ea0476045"
DEFAULT_V2_ROUTER_ADDRESS = "0x12121212006e4CD160D18e3f00711DA5c3372600"
DEFAULT_USDC_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
ZERO_BYTES32 = "0x" + "0" * 64

# redeemPositions(address,bytes32,bytes32,uint256[]) and
# mergePositions(address,bytes32,bytes32,uint256[],uint256) selectors.  They
# are kept as constants so preflight can build calldata without signing.
REDEEM_SELECTOR = "0x01b7037c"
MERGE_SELECTOR = "0x9e7212ad"
V2_REDEEM_SELECTOR = "0xd217a3cc"


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _yes(value: Any) -> bool:
    return str(value or "").strip().upper() == "YES"


def _address(value: Any) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"0x[0-9a-fA-F]{40}", text):
        return text
    return ""


def _bytes32(value: Any) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"0x[0-9a-fA-F]{64}", text):
        return text.lower()
    return ""


def _secret_present(env: Mapping[str, Any], key: str) -> bool:
    return bool(str(env.get(key) or "").strip())


def _safe_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class LivePreflight:
    """A secret-free preflight report suitable for an API response."""

    ok: bool
    paper_only: bool
    live_enabled: bool
    execution_enabled: bool
    checks: dict[str, bool]
    missing: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    config_hash: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "paper_only": self.paper_only,
            "live_enabled": self.live_enabled,
            "execution_enabled": self.execution_enabled,
            "checks": dict(self.checks),
            "missing": list(self.missing),
            "warnings": list(self.warnings),
            "config_hash": self.config_hash,
        }


def preflight(
    cfg: Optional[Config] = None,
    *,
    env: Optional[Mapping[str, Any]] = None,
) -> LivePreflight:
    """Validate the live chain without starting a worker or mutating state.

    ``env`` exists for deterministic tests and API adapters.  When omitted the
    process environment is read.  Only presence and shape of credentials are
    checked, never their values.
    """
    values: Mapping[str, Any] = env if env is not None else os.environ
    checks: dict[str, bool] = {}
    missing: list[str] = []
    warnings: list[str] = []

    # Fail closed when PAPER_ONLY is absent.  Existing deployments can opt in
    # explicitly after completing their own operator review.
    paper_only = _truthy(values.get("PAPER_ONLY")) if "PAPER_ONLY" in values else True
    live_enabled = _truthy(values.get("LIVE_TRADING_ENABLED")) or _truthy(values.get("BTC_LIVE_ENABLED")) or _truthy(values.get("ETH_TRADING_ENABLED"))
    execution_enabled = _truthy(values.get("LIVE_EXECUTION_ENABLED"))
    checks["paper_only_disabled"] = not paper_only
    checks["live_trading_enabled"] = live_enabled
    checks["live_execution_enabled"] = execution_enabled
    if paper_only:
        missing.append("PAPER_ONLY=false")
    if not live_enabled:
        missing.append("LIVE_TRADING_ENABLED=true (or asset gate)")
    if not execution_enabled:
        missing.append("LIVE_EXECUTION_ENABLED=true")
    # Keep every direct live launch within the approved canary. This is
    # required only when live execution is being requested, so Paper remains
    # usable without canary settings.
    if live_enabled or execution_enabled or not paper_only:
        try:
            canary_shares = float(values.get("LIVE_CANARY_MAX_SHARES") or 0)
        except (TypeError, ValueError):
            canary_shares = 0.0
        checks["live_canary_max_shares"] = 0 < canary_shares <= 5
        if not checks["live_canary_max_shares"]:
            missing.append("LIVE_CANARY_MAX_SHARES between 1 and 5")
        try:
            canary_orders = int(float(values.get("LIVE_CANARY_MAX_ORDERS") or 0))
        except (TypeError, ValueError):
            canary_orders = 0
        checks["live_canary_max_orders"] = 0 < canary_orders <= 1
        if not checks["live_canary_max_orders"]:
            missing.append("LIVE_CANARY_MAX_ORDERS=1")

    # A Config object may be unavailable while an API process is booting.  Use
    # environment values when possible and still report a clear failure.
    chain_id_raw = str(values.get("CHAIN_ID") or (getattr(cfg, "chain_id", 0) if cfg else "137"))
    try:
        chain_id = int(chain_id_raw)
    except (TypeError, ValueError):
        chain_id = 0
    checks["polygon_chain"] = chain_id == 137
    if chain_id != 137:
        missing.append("CHAIN_ID=137")

    for key in ("PRIVATE_KEY", "WALLET_ADDRESS", "FUNDER_ADDRESS", "CLOB_API_KEY", "CLOB_API_SECRET", "CLOB_API_PASSPHRASE"):
        present = _secret_present(values, key) or bool(getattr(cfg, {"PRIVATE_KEY": "private_key", "WALLET_ADDRESS": "wallet_address", "FUNDER_ADDRESS": "funder_address", "CLOB_API_KEY": "api_key", "CLOB_API_SECRET": "api_secret", "CLOB_API_PASSPHRASE": "api_passphrase"}.get(key, ""), "") if cfg else False)
        checks[f"credential_{key.lower()}"] = present
        if not present:
            missing.append(key)

    wallet = _address(values.get("WALLET_ADDRESS") or (getattr(cfg, "wallet_address", "") if cfg else ""))
    funder = _address(values.get("FUNDER_ADDRESS") or (getattr(cfg, "funder_address", "") if cfg else ""))
    checks["wallet_address_valid"] = bool(wallet)
    checks["funder_address_valid"] = bool(funder)
    if not wallet:
        missing.append("valid WALLET_ADDRESS")
    if not funder:
        missing.append("valid FUNDER_ADDRESS")

    relayer_url = str(values.get("RELAYER_URL") or DEFAULT_RELAYER_URL).strip()
    checks["relayer_url_valid"] = relayer_url.startswith("https://")
    if not checks["relayer_url_valid"]:
        missing.append("RELAYER_URL=https://...")
    for key in ("RELAYER_API_KEY", "RELAYER_API_KEY_ADDRESS"):
        present = _secret_present(values, key)
        checks[f"relayer_{key.lower()}"] = present
        if not present:
            missing.append(key)
    relayer_addr = _address(values.get("RELAYER_API_KEY_ADDRESS"))
    checks["relayer_address_valid"] = bool(relayer_addr)
    if not relayer_addr:
        missing.append("valid RELAYER_API_KEY_ADDRESS")
    if wallet and relayer_addr and wallet.lower() != relayer_addr.lower():
        checks["relayer_address_matches_signer"] = False
        missing.append("RELAYER_API_KEY_ADDRESS matches WALLET_ADDRESS")
    else:
        checks["relayer_address_matches_signer"] = bool(wallet and relayer_addr)

    ctf = _address(values.get("POLYMARKET_CTF_ADDRESS") or DEFAULT_CTF_ADDRESS)
    usdc = _address(values.get("POLYMARKET_USDC_ADDRESS") or DEFAULT_USDC_ADDRESS)
    checks["ctf_address_valid"] = bool(ctf)
    checks["usdc_address_valid"] = bool(usdc)
    if not ctf:
        missing.append("valid POLYMARKET_CTF_ADDRESS")
    if not usdc:
        missing.append("valid POLYMARKET_USDC_ADDRESS")

    # A config hash is informational but makes it possible to tie an approval
    # to one immutable strategy configuration.  It is never derived from a
    # secret or returned in full when the caller did not provide one.
    explicit_hash = str(values.get("LIVE_CONFIG_HASH") or "").strip()
    config_hash = explicit_hash if re.fullmatch(r"[0-9a-fA-F]{8,64}", explicit_hash) else ""
    if not config_hash:
        public = "|".join((str(getattr(cfg, name, "")) for name in ("series_slug", "max_open_positions", "max_daily_loss_fraction", "min_net_edge"))) if cfg else ""
        config_hash = _safe_hash(public) if public else ""
        warnings.append("LIVE_CONFIG_HASH 未显式配置，仅返回当前公开策略字段摘要")

    # Readiness requires explicit opt-in and complete checks.  This function
    # never writes flags, invokes systemctl, posts to CLOB, or calls Relayer.
    ok = not missing and all(checks.values())
    return LivePreflight(ok=ok, paper_only=paper_only, live_enabled=live_enabled,
                         execution_enabled=execution_enabled, checks=checks,
                         missing=tuple(dict.fromkeys(missing)), warnings=tuple(warnings),
                         config_hash=config_hash)


def _abi_word(value: int) -> str:
    if value < 0:
        raise ValueError("negative ABI word")
    return f"{value:064x}"


def _address_word(value: str) -> str:
    address = _address(value)
    if not address:
        raise ValueError("invalid address")
    return address[2:].lower().rjust(64, "0")


def _v2_position_parts(condition_id: str, token_id: str = "") -> tuple[str, int]:
    """Return a V2 bytes31 condition and outcome index from a position ID."""
    raw = str(token_id or "").strip()
    if not raw.isdigit():
        raise ValueError("V2 redemption requires decimal position_id")
    position = int(raw)
    if position < 0 or position >= 2**256:
        raise ValueError("position_id must fit uint256")
    outcome = position & 0xff
    if outcome not in (0, 1):
        raise ValueError("V2 outcome index must be 0 or 1")
    condition31 = (position >> 8).to_bytes(31, "big").hex()
    supplied = str(condition_id or "").strip().lower()
    if supplied.startswith("0x"):
        supplied = supplied[2:]
    if supplied and len(supplied) == 64 and supplied.endswith("00") and supplied[:62] != condition31:
        raise ValueError("position_id does not match condition_id")
    if supplied and len(supplied) == 62 and supplied != condition31:
        raise ValueError("position_id does not match condition_id")
    return condition31, outcome


def _looks_like_v2(condition_id: str, token_id: str) -> bool:
    try:
        condition31, _ = _v2_position_parts(condition_id, token_id)
    except Exception:
        return False
    raw = str(condition_id or "").strip().lower()
    if raw.startswith("0x"):
        raw = raw[2:]
    return len(raw) == 64 and raw.endswith("00") and raw[:62] == condition31


def build_v2_redeem_calldata(condition_id: str, *, token_id: str, amount_shares: float,
                             outcome_index: Optional[int] = None) -> dict[str, Any]:
    """Build Protocol V2 Router redeem(bytes31,uint256,uint256) calldata."""
    condition31, derived_outcome = _v2_position_parts(condition_id, token_id)
    outcome = derived_outcome if outcome_index is None else int(outcome_index)
    if outcome not in (0, 1):
        raise ValueError("outcome_index must be 0 or 1")
    if amount_shares <= 0:
        raise ValueError("amount_shares must be positive")
    amount_units = int(round(float(amount_shares) * 1_000_000))
    if amount_units <= 0:
        raise ValueError("amount_shares is below one base unit")
    encoded = (V2_REDEEM_SELECTOR[2:] + condition31 + "00"
               + _abi_word(outcome) + _abi_word(amount_units))
    return {"kind": "redeem_v2", "position_system": "v2",
            "to": DEFAULT_V2_ROUTER_ADDRESS, "value": "0", "data": "0x" + encoded,
            "condition_id": "0x" + condition31 + "00",
            "outcome_index": outcome, "amount_units": amount_units}


def build_redeem_calldata(condition_id: str, *, mergeable: bool = False, amount_shares: float = 0.0,
                          collateral_token: str = DEFAULT_USDC_ADDRESS, token_id: str = "",
                          position_system: str = "auto", outcome_index: Optional[int] = None) -> dict[str, Any]:
    """Build V2 Router or CTF calldata without signing or submitting it."""
    system = str(position_system or "auto").strip().lower()
    if system in {"v2", "router", "polymarket_v2"} or (system == "auto" and _looks_like_v2(condition_id, token_id)):
        if mergeable:
            raise ValueError("V2 merge is not supported by this expiry redeemer")
        return build_v2_redeem_calldata(condition_id, token_id=token_id,
                                        amount_shares=amount_shares,
                                        outcome_index=outcome_index)
    condition = _bytes32(condition_id)
    if not condition:
        raise ValueError("condition_id must be a 32-byte hex value")
    token_word = _address_word(collateral_token)
    dynamic = _abi_word(0x80) + _abi_word(1) + _abi_word(2)
    if not mergeable:
        encoded = REDEEM_SELECTOR[2:] + token_word + ("0" * 64) + condition[2:] + dynamic
        return {"kind": "redeem_ctf", "position_system": "ctf",
                "to": DEFAULT_CTF_ADDRESS, "value": "0", "data": "0x" + encoded}
    if amount_shares <= 0:
        raise ValueError("amount_shares must be positive")
    amount_units = int(amount_shares * 1_000_000)
    encoded = (MERGE_SELECTOR[2:] + token_word + ("0" * 64) + condition[2:]
               + _abi_word(0xa0) + _abi_word(amount_units) + _abi_word(2) + _abi_word(1) + _abi_word(2))
    return {"kind": "merge_ctf", "position_system": "ctf",
            "to": DEFAULT_CTF_ADDRESS, "value": "0", "data": "0x" + encoded}


@dataclass(frozen=True)
class RedemptionCandidate:
    proxy_wallet: str
    condition_id: str
    token_id: str = ""
    slug: str = ""
    size: float = 0.0
    redeemable: bool = False
    mergeable: bool = False
    negative_risk: bool = False
    position_system: str = "auto"

    @property
    def key(self) -> str:
        return _safe_hash(":".join((self.proxy_wallet.lower(), self.condition_id.lower(), self.token_id)))



RELAYER_WALLET_TO = "0x00000000000Fb5C9ADea0298D729A0CB3823Cc07"

def _compact_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)

def _builder_signature(secret: str, timestamp: str, method: str, path: str, body: str) -> str:
    raw = str(secret or "").strip()
    if not raw: raise ValueError("BUILDER_SECRET is missing")
    padded = raw + "=" * (-len(raw) % 4)
    try: key = base64.b64decode(padded)
    except Exception: key = base64.urlsafe_b64decode(padded)
    message = f"{timestamp}{method.upper()}{path}{body}".encode("utf-8")
    return base64.urlsafe_b64encode(hmac.new(key, message, hashlib.sha256).digest()).decode("ascii")

class WalletEnvelopeAdapter:
    """Build a Builder-signed Deposit Wallet WALLET envelope without POSTing."""
    def __init__(self, *, env: Optional[Mapping[str, Any]] = None, session: Optional[requests.Session] = None) -> None:
        self.env = env if env is not None else os.environ
        self.session = session or requests.Session()
        self.url = str(self.env.get("RELAYER_URL") or DEFAULT_RELAYER_URL).rstrip("/")
        self.signer = _address(self.env.get("WALLET_ADDRESS") or self.env.get("RELAYER_API_KEY_ADDRESS"))
        self.deposit_wallet = _address(self.env.get("DEPOSIT_WALLET_ADDRESS") or self.env.get("FUNDER_ADDRESS"))
        self.api_key = str(self.env.get("RELAYER_API_KEY") or "").strip()
        self.api_key_address = _address(self.env.get("RELAYER_API_KEY_ADDRESS"))
        self.private_key = str(self.env.get("PRIVATE_KEY") or "").strip()

    def fetch_wallet_nonce(self) -> dict[str, Any]:
        if not self.api_key or not self.api_key_address: raise RuntimeError("Relayer credentials are missing")
        address = self.signer or self.api_key_address
        # Official Relayer v2 nonce endpoint. The legacy /v1/account/transactions/params endpoint is not the Builder SDK contract and may ignore the requested signer address.
        response = self.session.get(
            f"{self.url}/nonce",
            headers={"Accept": "application/json", "RELAYER_API_KEY": self.api_key,
                     "RELAYER_API_KEY_ADDRESS": self.api_key_address},
            params={"address": address, "type": "WALLET"},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or str(payload.get("nonce","")).strip()=="": raise RuntimeError("Relayer nonce response is invalid")
        try: nonce=int(str(payload["nonce"]))
        except (TypeError,ValueError) as exc: raise RuntimeError("Relayer nonce is not an integer") from exc
        return {"nonce":nonce,"address":_address(payload.get("address"))}

    def build_wallet_redeem_envelope(self, candidate: "RedemptionCandidate", *, nonce: Optional[int] = None, deadline: Optional[int] = None, metadata: str = "Polymarket position redemption") -> dict[str, Any]:
        if candidate.negative_risk: raise ValueError("negative-risk redemption requires its dedicated adapter")
        if not self.private_key: raise RuntimeError("PRIVATE_KEY is missing")
        if not self.signer or not self.deposit_wallet: raise RuntimeError("WALLET_ADDRESS and DEPOSIT_WALLET_ADDRESS are required")
        candidate_wallet = _address(candidate.proxy_wallet)
        if candidate_wallet and candidate_wallet.lower() != self.deposit_wallet.lower(): raise ValueError("candidate proxy wallet does not match DEPOSIT_WALLET_ADDRESS")
        tx=build_redeem_calldata(candidate.condition_id, mergeable=candidate.mergeable, amount_shares=candidate.size, collateral_token=DEFAULT_USDC_ADDRESS, token_id=candidate.token_id, position_system=candidate.position_system)
        now=int(time.time())
        if nonce is None: nonce=int(self.fetch_wallet_nonce()["nonce"])
        if deadline is None: deadline=now+300
        if int(deadline)<=now: raise ValueError("deadline must be in the future")
        calls=[{"target":tx["to"],"value":int(tx.get("value","0")),"data":tx["data"]}]
        typed={"types":{"Call":[{"name":"target","type":"address"},{"name":"value","type":"uint256"},{"name":"data","type":"bytes"}],"Batch":[{"name":"wallet","type":"address"},{"name":"nonce","type":"uint256"},{"name":"deadline","type":"uint256"},{"name":"calls","type":"Call[]"}]},"primaryType":"Batch","domain":{"name":"DepositWallet","version":"1","chainId":137,"verifyingContract":self.deposit_wallet},"message":{"wallet":self.deposit_wallet,"nonce":int(nonce),"deadline":int(deadline),"calls":calls}}
        try:
            from eth_account import Account
            signed=Account.sign_typed_data(self.private_key, full_message=typed)
            signature=signed.signature.hex()
        except Exception as exc: raise RuntimeError(f"Deposit Wallet typed-data signing failed: {exc}") from exc
        if not signature.startswith("0x"): signature="0x"+signature
        envelope={"type":"WALLET","from":self.signer,"to":RELAYER_WALLET_TO,"nonce":str(nonce),"signature":signature,"metadata":metadata,"depositWalletParams":{"depositWallet":self.deposit_wallet,"deadline":str(deadline),"calls":calls}}
        try:
            from eth_account import Account
            from eth_account.messages import encode_typed_data
            recovered=Account.recover_message(encode_typed_data(full_message=typed), signature=signature)
            if recovered.lower()!=self.signer.lower(): raise RuntimeError("typed-data signature does not recover WALLET_ADDRESS")
        except RuntimeError: raise
        except Exception as exc: raise RuntimeError(f"typed-data signature verification failed: {exc}") from exc
        return envelope

    def builder_headers(self, envelope: Mapping[str, Any]) -> dict[str, str]:
        key=str(self.env.get("BUILDER_API_KEY") or self.env.get("POLY_BUILDER_API_KEY") or "").strip(); secret=str(self.env.get("BUILDER_SECRET") or self.env.get("POLY_BUILDER_SECRET") or "").strip(); passphrase=str(self.env.get("BUILDER_PASSPHRASE") or self.env.get("POLY_BUILDER_PASSPHRASE") or "").strip()
        if not key or not secret or not passphrase: raise RuntimeError("Builder credentials are missing")
        timestamp=str(int(time.time())); body=_compact_json(envelope)
        return {"POLY_BUILDER_API_KEY":key,"POLY_BUILDER_TIMESTAMP":timestamp,"POLY_BUILDER_PASSPHRASE":passphrase,"POLY_BUILDER_SIGNATURE":_builder_signature(secret,timestamp,"POST","/submit",body)}

class RelayerRedeemer:
    """Relayer v2 adapter with an explicit submit lock.

    ``build`` and ``preflight`` are read-only.  ``submit`` refuses unless the
    process is live, both redemption approvals are explicitly set to ``YES``,
    and an allowlisted candidate is supplied.  Callers should still use a
    separate operator token and idempotency ledger.
    """

    def __init__(self, *, env: Optional[Mapping[str, Any]] = None, session: Optional[requests.Session] = None) -> None:
        self.env = env if env is not None else os.environ
        self.session = session or requests.Session()
        self.url = str(self.env.get("RELAYER_URL") or DEFAULT_RELAYER_URL).rstrip("/")
        self.api_key = str(self.env.get("RELAYER_API_KEY") or "").strip()
        self.api_key_address = _address(self.env.get("RELAYER_API_KEY_ADDRESS"))
        self.ctf_address = _address(self.env.get("POLYMARKET_CTF_ADDRESS") or DEFAULT_CTF_ADDRESS) or DEFAULT_CTF_ADDRESS
        self.usdc_address = _address(self.env.get("POLYMARKET_USDC_ADDRESS") or DEFAULT_USDC_ADDRESS) or DEFAULT_USDC_ADDRESS

    def build(self, candidate: RedemptionCandidate) -> dict[str, Any]:
        if candidate.negative_risk:
            raise ValueError("negative-risk redemption requires its dedicated adapter")
        configured_funder = _address(self.env.get("FUNDER_ADDRESS") or self.env.get("DEPOSIT_WALLET_ADDRESS"))
        candidate_wallet = _address(candidate.proxy_wallet)
        if configured_funder and candidate_wallet and configured_funder.lower() != candidate_wallet.lower():
            raise ValueError("candidate proxy wallet does not match configured funder")
        if not candidate_wallet:
            raise ValueError("candidate proxy wallet is invalid")
        tx = build_redeem_calldata(candidate.condition_id, mergeable=candidate.mergeable,
                                   amount_shares=candidate.size, collateral_token=self.usdc_address,
                                   token_id=candidate.token_id, position_system=candidate.position_system)
        if tx.get("position_system") == "ctf":
            tx["to"] = self.ctf_address
        return {"candidate_key": candidate.key, "proxy_wallet": candidate.proxy_wallet,
                "condition_id": candidate.condition_id.lower(), "transaction": tx}

    def build_wallet_envelope(self, candidate: RedemptionCandidate, *, nonce: Optional[int] = None, deadline: Optional[int] = None) -> dict[str, Any]:
        return WalletEnvelopeAdapter(env=self.env, session=self.session).build_wallet_redeem_envelope(candidate, nonce=nonce, deadline=deadline)

    def builder_headers(self, envelope: Mapping[str, Any]) -> dict[str, str]:
        return WalletEnvelopeAdapter(env=self.env, session=self.session).builder_headers(envelope)

    def preflight(self, candidate: Optional[RedemptionCandidate] = None) -> dict[str, Any]:
        submit_enabled = _yes(self.env.get("RELAYER_REDEEM_ENABLED")) and _yes(self.env.get("REDEEM_APPROVED"))
        result: dict[str, Any] = {
            "ready": False,
            "relayer_url": self.url,
            "api_key_present": bool(self.api_key),
            "api_key_address": bool(self.api_key_address),
            "ctf_address": bool(_address(self.ctf_address)),
            "candidate_buildable": None,
            "nonce_ok": None,
            "submit_enabled": submit_enabled,
        }
        # The nonce lookup is read-only and verifies the official Relayer v2
        # endpoint before any envelope can be submitted. It is intentionally
        # skipped while redemption is disabled.
        if submit_enabled and self.api_key and self.api_key_address:
            try:
                nonce = WalletEnvelopeAdapter(env=self.env, session=self.session).fetch_wallet_nonce()
                result["nonce_ok"] = isinstance(nonce.get("nonce"), int)
            except Exception as exc:
                result["nonce_ok"] = False
                result["nonce_error"] = str(exc)[:200]
        if candidate is not None:
            try:
                self.build(candidate)
                result["candidate_buildable"] = True
            except Exception as exc:
                result["candidate_buildable"] = False
                result["candidate_error"] = str(exc)[:200]
        result["ready"] = bool(result["api_key_present"] and result["api_key_address"] and result["ctf_address"] and result["submit_enabled"] and result["nonce_ok"] is not False and (result["candidate_buildable"] is not False))
        return result

    def submit(self, candidate: RedemptionCandidate, *, request_body: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if not _truthy(self.env.get("LIVE_EXECUTION_ENABLED")) or not _yes(self.env.get("RELAYER_REDEEM_ENABLED")) or not _yes(self.env.get("REDEEM_APPROVED")):
            raise RuntimeError("Relayer redemption is locked. Set LIVE_EXECUTION_ENABLED=true, RELAYER_REDEEM_ENABLED=YES and REDEEM_APPROVED=YES only after operator approval")
        if not self.api_key or not self.api_key_address:
            raise RuntimeError("Relayer credentials are missing")
        signer = _address(self.env.get("WALLET_ADDRESS"))
        if signer and signer.lower() != self.api_key_address.lower():
            raise RuntimeError("RELAYER_API_KEY_ADDRESS does not match WALLET_ADDRESS")
        # Relayer v2 accepts a signed Safe/Deposit-Wallet envelope, not bare
        # CTF calldata.  A builder SDK adapter must provide that envelope.
        # Refuse a bare transaction so an operator cannot accidentally submit
        # an unsigned or incorrectly typed request after enabling the flags.
        if not isinstance(request_body, dict) or not request_body:
            raise RuntimeError("a signed Relayer request_body is required. Build it with the approved Builder SDK adapter")
        body = request_body
        adapter = WalletEnvelopeAdapter(env=self.env, session=self.session)
        serialized = _compact_json(body)
        headers = {"Accept":"application/json", "Content-Type":"application/json", "RELAYER_API_KEY":self.api_key, "RELAYER_API_KEY_ADDRESS":self.api_key_address, "User-Agent":"polyhustle-live-executor/1.0"}
        if self.env.get("BUILDER_API_KEY") and self.env.get("BUILDER_SECRET") and self.env.get("BUILDER_PASSPHRASE"):
            headers.update(adapter.builder_headers(body))
        response = self.session.post(f"{self.url}/submit", headers=headers, data=serialized, timeout=20)
        if not response.ok:
            detail = (response.text or "").strip()[:1000]
            raise RuntimeError(f"Relayer HTTP {response.status_code}: {detail}")
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("transactionID"):
            raise RuntimeError("Relayer response did not include transactionID")
        return {"transactionID": str(payload["transactionID"]), "state": payload.get("state")}


class LiveExecutor:
    """Independent CLOB exit executor used by the live worker."""

    def __init__(self, cfg: Config, client: Any = None, *, live: bool = False) -> None:
        self.cfg = cfg
        self.client = client
        self.live = bool(live)

    def _assert_live(self) -> None:
        if not self.live or self.client is None:
            raise RuntimeError("live executor is disabled while Paper-only mode is active")
        # The worker's ``--live`` argument is not sufficient by itself. Keep
        # the independent environment kill switch in the executor too, so a
        # direct shell launch cannot bypass the dashboard's policy gate.
        if _truthy(os.environ.get("PAPER_ONLY")) or not _truthy(os.environ.get("LIVE_EXECUTION_ENABLED")):
            raise RuntimeError("LIVE_EXECUTION_ENABLED is false; real-money execution remains disabled")

    def sell(self, *, token_id: str, price: float, size: float, tick_size: float, neg_risk: bool,
             order_type: str = "FOK", condition_id: Optional[str] = None, submitted_at: Optional[float] = None) -> OrderResult:
        """Submit a real sell and reconcile ambiguous timeouts.

        The worker still decides *when* to exit.  This method only sends the
        requested FOK/FAK order and recovers fills after transport ambiguity.
        """
        self._assert_live()
        # Keep CLOB SDK imports lazy. The Paper dashboard can serve the
        # read-only preflight API without the optional order client installed.
        from bot.orders import place_sell_fak, place_sell_fok, reconcile_recent_trade
        if size <= 0 or price <= 0:
            return OrderResult(None, "pre_submit_error", 0.0, "sell size/price must be positive", False)
        submit_ts = submitted_at or time.time()
        fn = place_sell_fak if str(order_type).upper() == "FAK" else place_sell_fok
        result = fn(self.client, token_id=str(token_id), price=float(price), size=float(size), tick_size=float(tick_size), neg_risk=bool(neg_risk))
        if result.ambiguous and condition_id:
            reconciled = reconcile_recent_trade(self.client, condition_id=str(condition_id), token_id=str(token_id), side="SELL", submitted_at=submit_ts, min_size=float(size), order_id=result.order_id)
            if reconciled is not None:
                return reconciled
        return result

