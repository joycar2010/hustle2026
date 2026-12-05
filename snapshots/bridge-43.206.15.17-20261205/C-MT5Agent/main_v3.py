# -*- coding: utf-8 -*-
"""
Windows Agent V3 - MT5 å®žä¾‹ç®¡ç†ä¸Žå¥åº·ç›‘æŽ§æœåŠ¡
åŠŸèƒ½ï¼š
1. è¿œç¨‹æŽ§åˆ¶ MT5 å®žä¾‹ï¼ˆå¯åŠ¨/åœæ­¢/é‡å¯ï¼‰
2. MT5 å¡é¡¿æ£€æµ‹ä¸Žå‘Šè­¦
3. å¥åº·çŠ¶æ€ç›‘æŽ§
4. ä¸ŽåŽç«¯ API é›†æˆ
"""
import os
import sys
import json
import time
import re
import logging
from logging.handlers import RotatingFileHandler
import psutil
import subprocess
import asyncio
from pathlib import Path
from typing import Dict, List, Optional
from datetime import datetime, timedelta
from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, Body
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
import uvicorn
import httpx
from fastapi.responses import HTMLResponse
import psycopg2
from psycopg2.extras import RealDictCursor

# ====================== é…ç½®åŠ è½½ ======================
CONFIG_FILE = Path("C:/MT5Agent/config.json")
INSTANCES_FILE = Path("C:/MT5Agent/instances.json")
LOG_FILE = Path("C:/MT5Agent/logs/agent.log")

# ç¡®ä¿ç›®å½•å­˜åœ¨
CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

# æ—¥å¿—é…ç½®
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        RotatingFileHandler(
            LOG_FILE,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
            delay=True,
        ),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# ====================== é…ç½®ç®¡ç† ======================
APPROVED_SECRET_ROOT = Path("C:/ProgramData/Testgo/secrets").resolve()
SECRET_ROOT = Path(os.getenv("TESTGO_SECRET_ROOT", str(APPROVED_SECRET_ROOT))).resolve()
try:
    SECRET_ROOT.relative_to(APPROVED_SECRET_ROOT)
except ValueError as exc:
    raise RuntimeError("TESTGO_SECRET_ROOT outside approved root") from exc

_EXACT_ACL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($env:TESTGO_ACL_ROOT).TrimEnd('\')
$path = [IO.Path]::GetFullPath($env:TESTGO_ACL_PATH)
if (-not $path.Equals($root, [StringComparison]::OrdinalIgnoreCase) -and
    -not $path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'path outside secret root'
}
$targets = @($path)
if ($env:TESTGO_ACL_MODE -eq 'chain') {
    $targets = @($root)
    $cursor = $root
    $relative = $path.Substring($root.Length).TrimStart('\')
    if ($relative) {
        foreach ($part in $relative.Split('\')) {
            $cursor = Join-Path $cursor $part
            $targets += $cursor
        }
    }
}
$systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$adminsSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
foreach ($target in $targets) {
    $item = Get-Item -LiteralPath $target -Force -ErrorAction Stop
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'reparse point forbidden' }
    $isDirectory = [bool]$item.PSIsContainer
    $security = if ($isDirectory) {
        New-Object Security.AccessControl.DirectorySecurity
    } else {
        New-Object Security.AccessControl.FileSecurity
    }
    $security.SetAccessRuleProtection($true, $false)
    $inheritance = if ($isDirectory) {
        [Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
            [Security.AccessControl.InheritanceFlags]::ObjectInherit
    } else { [Security.AccessControl.InheritanceFlags]::None }
    foreach ($sid in @($systemSid,$adminsSid)) {
        $rule = [Security.AccessControl.FileSystemAccessRule]::new(
            $sid,[Security.AccessControl.FileSystemRights]::FullControl,$inheritance,
            [Security.AccessControl.PropagationFlags]::None,
            [Security.AccessControl.AccessControlType]::Allow)
        [void]$security.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $target -AclObject $security
    $acl = Get-Acl -LiteralPath $target
    $rules = @($acl.Access)
    $actual = @($rules | ForEach-Object {
        $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
    } | Sort-Object)
    if (-not $acl.AreAccessRulesProtected -or $rules.Count -ne 2 -or
        (Compare-Object @('S-1-5-18','S-1-5-32-544') $actual)) {
        throw 'exact ACL verification failed'
    }
    foreach ($entry in $rules) {
        if ($entry.IsInherited -or
            $entry.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow -or
            $entry.FileSystemRights -ne [Security.AccessControl.FileSystemRights]::FullControl -or
            $entry.InheritanceFlags -ne $inheritance -or
            $entry.PropagationFlags -ne [Security.AccessControl.PropagationFlags]::None) {
            throw 'exact ACL rule verification failed'
        }
    }
}
"""


def _set_exact_secret_acl(path: Path, label: str) -> None:
    """Rebuild and verify the secret path DACL using SID-based Windows APIs."""
    acl_env = os.environ.copy()
    acl_env.update(
        TESTGO_ACL_ROOT=str(SECRET_ROOT),
        TESTGO_ACL_PATH=str(path),
        TESTGO_ACL_MODE="chain",
    )
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _EXACT_ACL_SCRIPT,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=acl_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"secret ACL failed: {label}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"secret ACL failed: {label}")


def _set_exact_file_acl(path: Path, label: str) -> None:
    """Rebuild and verify one non-secret-root file DACL."""
    acl_env = os.environ.copy()
    acl_env.update(
        TESTGO_ACL_ROOT=str(path.parent),
        TESTGO_ACL_PATH=str(path),
        TESTGO_ACL_MODE="file",
    )
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _EXACT_ACL_SCRIPT,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=acl_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"file ACL failed: {label}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"file ACL failed: {label}")


def _validated_secret_path(path_value: str, label: str) -> Path:
    if not path_value:
        raise RuntimeError(f"missing secret reference: {label}")
    path = Path(path_value).resolve()
    try:
        path.relative_to(SECRET_ROOT)
    except ValueError as exc:
        raise RuntimeError(f"secret reference outside approved root: {label}") from exc
    return path


def _read_secret_file(path_value: str, label: str) -> str:
    """Read one protected one-line secret without logging its value."""
    path = _validated_secret_path(path_value, label)
    _set_exact_secret_acl(path, label)
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"secret unavailable: {label}") from exc
    if not value or "\n" in value or "\r" in value:
        raise RuntimeError(f"secret invalid: {label}")
    return value


def _write_protected_secret(path_value: str, value: str, label: str) -> None:
    """Write a runtime secret with restrictive ACLs; never report its value."""
    if not value or "\n" in value or "\r" in value:
        raise RuntimeError(f"secret invalid: {label}")
    path = _validated_secret_path(path_value, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(value.strip() + "\n", encoding="utf-8")
        _set_exact_secret_acl(tmp, label)
        os.replace(str(tmp), str(path))
        _set_exact_secret_acl(path, label)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _resolve_secret(section: Dict, value_key: str, file_key: str, env_file_key: str, label: str) -> str:
    """Resolve a target-side file reference; inline values require explicit opt-in."""
    reference = str(section.get(file_key) or os.getenv(env_file_key, "")).strip()
    if reference:
        return _read_secret_file(reference, label)
    allow_inline = os.getenv("TESTGO_ALLOW_INLINE_SECRETS", "").strip().lower() in {"1", "true", "yes"}
    if allow_inline:
        inline = str(section.get(value_key) or "").strip()
        if inline:
            return inline
    raise RuntimeError(f"missing secret reference: {label}")


def _validate_service_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", str(value or "")):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return value


DEFAULT_CONFIG = {
    "agent": {
        "host": "0.0.0.0",
        "port": 8765,
        "api_key": "",
        "api_key_file": "C:/ProgramData/Testgo/secrets/agent-api-key.txt"
    },
    "backend": {
        "url": "https://admin.hustle2026.xyz",
        "username": "",
        "password": "",
        "enabled": False
    },
    "database": {
        "host": "172.31.2.22",
        "port": 5432,
        "database": "postgres",
        "user": "postgres",
        "password": "",
        "password_file": "C:/ProgramData/Testgo/secrets/database-password.txt"
    },
    "monitoring": {
        "enabled": True,
        "check_interval": 30,
        "freeze_threshold": 10,
        "cpu_threshold": 95,
        "memory_threshold": 90
    }
}

def load_config() -> Dict:
    """åŠ è½½é…ç½®æ–‡ä»¶"""
    if not CONFIG_FILE.exists():
        raise RuntimeError(f"secure agent config missing: {CONFIG_FILE}")
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to load config: {e}")
        raise RuntimeError("secure agent config unreadable") from e

def save_config(config: Dict):
    """ä¿å­˜é…ç½®æ–‡ä»¶"""
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)

config = load_config()
config.setdefault("agent", {})
config.setdefault("database", {})
agent_config = dict(config["agent"])
database_config = dict(config["database"])
agent_config["api_key"] = _resolve_secret(
    agent_config, "api_key", "api_key_file", "TESTGO_AGENT_API_KEY_FILE", "agent_api_key"
)
if str(config.get("instance_source", "database")).strip().lower() == "file":
    database_config["password"] = ""
else:
    database_config["password"] = _resolve_secret(
        database_config, "password", "password_file", "TESTGO_DATABASE_PASSWORD_FILE", "database_password"
    )


def _assert_start_allowed(
    *names: str, port: Optional[int] = None, login: Optional[str] = None
) -> None:
    denied = {
        str(value).strip().lower()
        for value in config.get("start_denylist", [])
        if str(value).strip()
    }
    candidates = set()
    for name in names:
        value = str(name or "").strip().lower()
        if not value:
            continue
        candidates.add(value)
        candidates.add(value.removeprefix("hustle-mt5-mt5-"))
    if denied.intersection(candidates):
        raise HTTPException(status_code=409, detail="Instance is fenced by start policy")
    denied_ports = _RETIRED_BRIDGE_PORTS | {
        int(value) for value in config.get("start_deny_ports", [])
        if str(value).strip().isdigit()
    }
    denied_logins = _TOMBSTONE_LOGINS | {
        str(value).strip() for value in config.get("start_deny_logins", [])
        if str(value).strip()
    }
    if (port is not None and int(port) in denied_ports) or (
        login is not None and str(login).strip() in denied_logins
    ):
        raise HTTPException(status_code=409, detail="Instance is fenced by start policy")
backend_config = config["backend"]
monitoring_config = config["monitoring"]

# ====================== Pydantic æ¨¡åž‹ ======================
class BridgeDeployRequest(BaseModel):
    service_name: str
    mt5_login: str
    mt5_password: str
    mt5_server: str
    mt5_path: str
    service_port: int
    api_key: str
    symbols: list = []  # äº§å“åˆ—è¡¨ï¼Œç”¨äºŽé…ç½® Market Watch å’Œå›¾è¡¨
    mt5_template_path: str = ""  # å¹³å° MT5 æ¨¡æ¿ç›®å½•è·¯å¾„ï¼ˆå« terminal64.exeï¼‰ï¼Œç©ºåˆ™ä»Ž mt5_path æŽ¨æ–­

# ====================== æ•°æ®åº“è¿žæŽ¥ ======================
def get_db_connection():
    """èŽ·å–æ•°æ®åº“è¿žæŽ¥"""
    try:
        conn = psycopg2.connect(
            host=database_config.get("host", "172.31.2.22"),
            port=database_config.get("port", 5432),
            database=database_config.get("database", "postgres"),
            user=database_config.get("user", "postgres"),
            password=database_config.get("password")
        )
        return conn
    except Exception as e:
        logger.error(f"Failed to connect to database: {e}")
        return None

def load_instances_from_db() -> Dict:
    """ä»Žæ•°æ®åº“åŠ è½½MT5å®¢æˆ·ç«¯é…ç½®"""
    conn = get_db_connection()
    if not conn:
        logger.warning("Database connection failed, falling back to instances.json")
        return load_instances_from_file()

    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("""
            SELECT
                agent_instance_name,
                client_name,
                mt5_login,
                mt5_password,
                mt5_server,
                password_type,
                mt5_path,
                bridge_service_port
            FROM mt5_clients
            WHERE agent_instance_name IS NOT NULL
            AND is_active = true
        """)

        rows = cursor.fetchall()
        instances = {}

        for row in rows:
            instance_name = row['agent_instance_name']
            # ä¼˜å…ˆä½¿ç”¨ DB ä¸­çš„ mt5_path
            mt5_path = row.get('mt5_path')
            if not mt5_path:
                # å…œåº•ï¼šæ ¹æ® instance_name çŒœæµ‹è·¯å¾„
                if instance_name == 'bybit_system_service':
                    mt5_path = "C:\\Program Files\\MetaTrader 5\\terminal64.exe"
                elif instance_name == 'mt5-01':
                    mt5_path = "D:\\MetaTrader 5-01\\terminal64.exe"
                elif row.get('bridge_service_port'):
                    # æ–°éƒ¨ç½²çš„å®žä¾‹è·¯å¾„æ ¼å¼
                    mt5_path = f"D:\\MetaTrader 5-{row['bridge_service_port']}\\terminal64.exe"
                else:
                    mt5_path = "C:\\Program Files\\MetaTrader 5\\terminal64.exe"

            instances[instance_name] = {
                "name": row['client_name'],
                "path": mt5_path,
                "account": str(row['mt5_login']),
                "password_file": str(SECRET_ROOT / "instances" / str(instance_name) / "mt5-password.txt"),
                "server": row['mt5_server'],
                "portable": True
            }

        cursor.close()
        conn.close()

        logger.info(f"Loaded {len(instances)} instances from database")
        return instances

    except Exception as e:
        logger.error(f"Failed to load instances from database: {e}")
        if conn:
            conn.close()
        return load_instances_from_file()

def load_instances_from_file() -> Dict:
    """ä»Žæ–‡ä»¶åŠ è½½å®žä¾‹é…ç½®ï¼ˆå¤‡ç”¨æ–¹æ¡ˆï¼‰"""
    if not INSTANCES_FILE.exists():
        return {}
    try:
        with open(INSTANCES_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        # Legacy files may contain a password field. Ignore it and retain only
        # a target-side reference so a restart never puts a password on the
        # process command line.
        for item in data.values() if isinstance(data, dict) else []:
            if isinstance(item, dict) and item.get("password_file"):
                item.pop("password", None)
        _validate_exact_file_identities(data)
        return data
    except Exception as exc:
        logger.error(f"Exact file instance validation failed: {exc}")
        raise RuntimeError("secure instances file failed exact identity validation") from exc


_EXPECTED_FIXED_OWNERS = {
    "hustle-mt5-mt5-by03": ("3971962", "Bybit-Live-2", "trading", 8003, "by03"),
    "hustle-mt5-mt5-by02": ("6380983", "Bybit-Live-2", "trading", 8002, "by02"),
    "hustle-mt5-mt5-bysys": ("2325036", "Bybit-Live-2", "trading", 8886, "bysys"),
    "hustle-mt5-mt5-ic03": ("15022679", "ICMarketsSC-MT5-6", "trading", 8023, "ic03"),
    "hustle-mt5-mt5-ic02": ("15021108", "ICMarketsSC-MT5-6", "trading", 8022, "ic02"),
    "hustle-mt5-mt5-ic02-0": ("15047662", "ICMarketsSC-MT5-6", "trading", 8024, "ic02-0"),
    "hustle-mt5-mt5-ic03-0": ("15018228", "ICMarketsSC-MT5-6", "trading", 8025, "ic03-0"),
    "hustle-mt5-mt5-icsysnew": ("15018846", "ICMarketsSC-MT5-6", "trading", 8887, "icsysnew"),
}
_EXPECTED_FILE_IDENTITIES = {owner[:3] for owner in _EXPECTED_FIXED_OWNERS.values()}
_RETIRED_BRIDGE_PORTS = {
    8001, 8021, 8041, 8042, 8061, 8062, 8063, 8064,
    8065, 8066, 8067, 8068, 8101, 8600, 8888,
}
_QHMT5_ROOT = Path("D:/QHMT5").resolve()
_TOMBSTONE_LOGINS = {"2163899", "15016910", "15015331"}


def _validate_exact_file_identities(data: Dict) -> None:
    if not isinstance(data, dict) or len(data) != len(_EXPECTED_FILE_IDENTITIES):
        raise RuntimeError("instances.json must contain exactly eight owners")
    if set(data) != set(_EXPECTED_FIXED_OWNERS):
        raise RuntimeError("instances.json fixed service set mismatch")
    actual = set()
    terminal_paths = set()
    bridge_dirs = set()
    bridge_ports = set()
    configured_dirs = config.get("bridge_service_dirs", {})
    configured_ports = config.get("bridge_service_ports", {})
    if not isinstance(configured_dirs, dict) or set(configured_dirs) != set(_EXPECTED_FIXED_OWNERS):
        raise RuntimeError("bridge_service_dirs fixed service set mismatch")
    if not isinstance(configured_ports, dict) or set(configured_ports) != set(_EXPECTED_FIXED_OWNERS):
        raise RuntimeError("bridge_service_ports fixed service set mismatch")
    if str(config.get("instance_source", "")).strip().lower() != "file":
        raise RuntimeError("fixed-slot agent requires file instance source")
    if config.get("allow_bridge_deploy") is not False or config.get("auto_start_enabled") is not False:
        raise RuntimeError("fixed-slot agent mutation/autostart policy mismatch")
    if Path(str(config.get("supervisor_root", ""))).resolve() != _QHMT5_ROOT:
        raise RuntimeError("fixed-slot supervisor root must be D:/QHMT5")
    try:
        denied_ports = {int(value) for value in config.get("start_deny_ports", [])}
    except (TypeError, ValueError) as exc:
        raise RuntimeError("start_deny_ports contains a non-numeric value") from exc
    if denied_ports != _RETIRED_BRIDGE_PORTS:
        raise RuntimeError("retired bridge port fence mismatch")
    for service, item in data.items():
        if not isinstance(item, dict):
            raise RuntimeError(f"invalid instance row: {service}")
        login = str(item.get("account", "")).strip()
        server = str(item.get("server", "")).strip()
        role = str(item.get("business_role", "")).strip().lower()
        expected_login, expected_server, expected_role, expected_port, slot = _EXPECTED_FIXED_OWNERS[service]
        if login in _TOMBSTONE_LOGINS:
            raise RuntimeError(f"tombstoned login present: {login}")
        identity = (login, server, role)
        if identity != (expected_login, expected_server, expected_role):
            raise RuntimeError(f"fixed service identity mismatch: {service}")
        if identity in actual:
            raise RuntimeError(f"duplicate login/server/business-role identity: {identity}")
        actual.add(identity)
        terminal = os.path.normcase(os.path.normpath(str(item.get("path", ""))))
        bridge_dir = os.path.normcase(os.path.normpath(str(item.get("bridge_dir", ""))))
        try:
            bridge_port = int(item.get("bridge_port"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"invalid bridge port: {service}") from exc
        if not terminal or not bridge_dir or terminal in terminal_paths or bridge_dir in bridge_dirs or bridge_port in bridge_ports:
            raise RuntimeError(f"duplicate or empty runtime owner: {service}")
        expected_terminal = os.path.normcase(os.path.normpath(str(_QHMT5_ROOT / "terminals" / slot / "terminal64.exe")))
        expected_bridge_dir = os.path.normcase(os.path.normpath(str(_QHMT5_ROOT / "instances" / slot)))
        if terminal != expected_terminal or bridge_dir != expected_bridge_dir or bridge_port != expected_port:
            raise RuntimeError(f"fixed D:/QHMT5 slot mapping mismatch: {service}")
        if item.get("portable") is not True:
            raise RuntimeError(f"non-portable MT5 owner rejected: {service}")
        terminal_paths.add(terminal)
        bridge_dirs.add(bridge_dir)
        bridge_ports.add(bridge_port)
        if os.path.normcase(os.path.normpath(str(configured_dirs.get(service, "")))) != bridge_dir:
            raise RuntimeError(f"bridge directory is not canonical: {service}")
        if int(configured_ports.get(service, 0)) != bridge_port:
            raise RuntimeError(f"bridge port is not canonical: {service}")
    if actual != _EXPECTED_FILE_IDENTITIES:
        raise RuntimeError("instances.json exact identity set mismatch")

# ====================== å®žä¾‹é…ç½®ç®¡ç† ======================
def load_instances() -> Dict:
    """Load host-scoped instances from file or the legacy database source."""
    if config.get("instance_source", "database").lower() == "file":
        return load_instances_from_file()
    return load_instances_from_db()


if str(config.get("instance_source", "database")).strip().lower() == "file":
    # Fail closed during Agent import/startup. A malformed file must not leave
    # the control API alive with an empty or partially duplicated owner set.
    load_instances_from_file()

# ====================== MT5 æŽ§åˆ¶å™¨ ======================
class MT5Controller:
    """MT5 å®žä¾‹æŽ§åˆ¶å™¨"""

    @staticmethod
    def is_instance_running(mt5_path: str, account: str = None) -> bool:
        """
        æ£€æŸ¥æŒ‡å®šè·¯å¾„çš„ MT5 å®žä¾‹æ˜¯å¦æ­£åœ¨è¿è¡Œ

        æ³¨æ„ï¼šç”±äºŽ MT5 è¿›ç¨‹å¯åŠ¨åŽå‘½ä»¤è¡Œå‚æ•°å¯èƒ½ä¸ä¿ç•™ï¼Œ
        æˆ‘ä»¬ä¸»è¦ä¾èµ–è·¯å¾„åŒ¹é…ã€‚è´¦æˆ·å‚æ•°ä»…ç”¨äºŽæ—¥å¿—è®°å½•ã€‚
        """
        target_path = os.path.normpath(mt5_path).lower()
        logger.debug(f"Checking if instance is running: path={target_path}, account={account}")

        for proc in psutil.process_iter(['name', 'exe', 'cmdline']):
            try:
                if proc.info['name'] == 'terminal64.exe' and proc.info['exe']:
                    proc_path = os.path.normpath(proc.info['exe']).lower()

                    if proc_path == target_path:
                        command = [
                            str(value).strip().lower()
                            for value in (proc.info.get('cmdline') or [])
                        ]
                        if "/portable" not in command:
                            logger.error(
                                "Canonical MT5 path is running without /portable: path=%s account=%s",
                                target_path, account,
                            )
                            return False
                        # å‹¿è®° cmdline: ç»ˆç«¯ä»¥ /password: æ˜Žæ–‡å‚æ•°å¯åŠ¨, æ›¾æŠŠå¯†ç åˆ·è¿›æ—¥å¿—(1.3GB/90min)
                        logger.debug(f"Instance running: path={target_path}, account={account}")
                        return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        logger.info(f"Instance NOT running: path={target_path}, account={account}")
        return False

    @staticmethod
    def get_instance_process(mt5_path: str, account: str = None) -> Optional[psutil.Process]:
        """
        èŽ·å–æŒ‡å®šè·¯å¾„çš„ MT5 è¿›ç¨‹å¯¹è±¡

        æ³¨æ„ï¼šä¸»è¦ä¾èµ–è·¯å¾„åŒ¹é…ï¼Œè´¦æˆ·å‚æ•°ä»…ç”¨äºŽæ—¥å¿—è®°å½•
        """
        target_path = os.path.normpath(mt5_path).lower()
        for proc in psutil.process_iter(['name', 'exe', 'pid', 'cmdline']):
            try:
                if proc.info['name'] == 'terminal64.exe' and proc.info['exe']:
                    proc_path = os.path.normpath(proc.info['exe']).lower()
                    if proc_path == target_path:
                        logger.debug(f"Found process: PID={proc.info['pid']}, path={target_path}, account={account}")
                        return psutil.Process(proc.info['pid'])
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return None

    @staticmethod
    def start_instance(instance_config: Dict, wait_seconds: int = 5) -> bool:
        """å¯åŠ¨ MT5 å®žä¾‹"""
        mt5_path = instance_config["path"]
        account = instance_config.get("account")

        if instance_config.get("portable") is not True:
            logger.error("Refusing non-portable MT5 start: path=%s account=%s", mt5_path, account)
            return False

        # æ£€æŸ¥æ˜¯å¦å·²è¿è¡Œï¼ˆä½¿ç”¨è·¯å¾„+è´¦æˆ·åŒ¹é…ï¼‰
        if MT5Controller.is_instance_running(mt5_path, account):
            logger.info(f"Instance {instance_config['name']} (account: {account}) is already running")
            return True
        if MT5Controller.get_instance_process(mt5_path, account) is not None:
            logger.error("Refusing duplicate start beside a non-portable canonical process: path=%s", mt5_path)
            return False

        # æ£€æŸ¥è·¯å¾„
        if not os.path.exists(mt5_path):
            logger.error(f"MT5 path not found: {mt5_path}")
            return False

        # æž„é€ å¯åŠ¨å‘½ä»¤
        cmd = [mt5_path, "/portable"]

        # æ·»åŠ éžæ•æ„Ÿç™»å½•å‚æ•°ï¼ˆå¦‚æžœé…ç½®äº†ï¼‰
        if instance_config.get("account"):
            cmd.append(f"/login:{instance_config['account']}")
        # Do not put MT5 passwords in command-line arguments. The portable
        # terminal uses its protected accounts.dat; the bridge itself reads
        # MT5_PASSWORD_FILE only inside the process.
        if instance_config.get("server"):
            cmd.append(f"/server:{instance_config['server']}")
        if instance_config.get("is_investor", False):
            cmd.append("/investor")

        try:
            # ä½¿ç”¨ä»»åŠ¡è®¡åˆ’ç¨‹åºåœ¨ç”¨æˆ·ä¼šè¯ä¸­å¯åŠ¨è¿›ç¨‹
            # è¿™æ ·å¯ä»¥ç¡®ä¿ MT5 çª—å£æ˜¾ç¤ºåœ¨ç”¨æˆ·æ¡Œé¢ä¸Š
            task_name = f"MT5_Start_{instance_config['name']}_{int(time.time())}"
            cmd_str = ' '.join([f'"{c}"' if ' ' in c else c for c in cmd])

            # åˆ›å»ºä¸´æ—¶ä»»åŠ¡
            create_task_cmd = [
                'schtasks', '/create',
                '/tn', task_name,
                '/tr', cmd_str,
                '/sc', 'once',
                '/st', '00:00',
                '/rl', 'HIGHEST',
                '/f'
            ]

            result = subprocess.run(create_task_cmd, capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"Failed to create task: {result.stderr}")
                return False

            # ç«‹å³è¿è¡Œä»»åŠ¡
            run_task_cmd = ['schtasks', '/run', '/tn', task_name]
            result = subprocess.run(run_task_cmd, capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"Failed to run task: {result.stderr}")
                subprocess.run(['schtasks', '/delete', '/tn', task_name, '/f'], capture_output=True)
                return False

            logger.info(f"Started instance {instance_config['name']} via task scheduler, waiting {wait_seconds}s...")
            time.sleep(wait_seconds)

            # åˆ é™¤ä¸´æ—¶ä»»åŠ¡
            subprocess.run(['schtasks', '/delete', '/tn', task_name, '/f'], capture_output=True)

            if MT5Controller.is_instance_running(mt5_path, account):
                logger.info(f"Instance {instance_config['name']} (account: {account}) started successfully")
                return True
            else:
                logger.error(f"Instance {instance_config['name']} (account: {account}) failed to start")
                return False
        except Exception as e:
            logger.error(f"Failed to start instance {instance_config['name']}: {e}")
            return False

    @staticmethod
    def stop_instance(instance_config: Dict, force: bool = True) -> bool:
        """
        åœæ­¢ MT5 å®žä¾‹

        æ³¨æ„ï¼šä¸»è¦ä¾èµ–è·¯å¾„åŒ¹é…ï¼Œä¸å†æ£€æŸ¥è´¦æˆ·å‚æ•°
        """
        mt5_path = instance_config["path"]
        account = instance_config.get("account")

        logger.info(f"Attempting to stop instance: {instance_config['name']}, path={mt5_path}, account={account}")

        if not MT5Controller.is_instance_running(mt5_path, account):
            logger.info(f"Instance {instance_config['name']} (account: {account}) is not running")
            return True

        target_path = os.path.normpath(mt5_path).lower()
        stopped = False

        try:
            for proc in psutil.process_iter(['pid', 'name', 'exe', 'cmdline']):
                try:
                    if proc.info['name'] == 'terminal64.exe' and proc.info['exe']:
                        proc_path = os.path.normpath(proc.info['exe']).lower()
                        if proc_path == target_path:
                            logger.info(f"Found matching process: PID={proc.info['pid']}")

                            # åœæ­¢è¿›ç¨‹
                            logger.info(f"Stopping process: PID={proc.info['pid']}, force={force}")
                            if force:
                                proc.kill()
                            else:
                                proc.terminate()
                            logger.info(f"Stopped instance {instance_config['name']} (account: {account}, PID: {proc.info['pid']})")
                            stopped = True
                            time.sleep(2)

                            if not MT5Controller.is_instance_running(mt5_path, account):
                                logger.info(f"Verified: instance {instance_config['name']} is no longer running")
                                return True
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue

            if not stopped:
                logger.error(f"No matching process found to stop for {instance_config['name']} (account: {account})")
            else:
                logger.error(f"Process was stopped but still appears to be running: {instance_config['name']}")
            return False
        except Exception as e:
            logger.error(f"Error stopping instance {instance_config['name']} (account: {account}): {e}")
            return False

    @staticmethod
    def restart_instance(instance_config: Dict, wait_seconds: int = 5) -> bool:
        """é‡å¯ MT5 å®žä¾‹"""
        logger.info(f"Restarting instance: {instance_config['name']}")
        if not MT5Controller.stop_instance(instance_config):
            return False
        return MT5Controller.start_instance(instance_config, wait_seconds)

# ====================== MT5 å¥åº·ç›‘æŽ§ ======================
class MT5HealthMonitor:
    """MT5 å¥åº·çŠ¶æ€ç›‘æŽ§å™¨"""

    def __init__(self):
        self.last_check_time = {}
        self.freeze_count = {}
        self.last_cpu_percent = {}
        self.last_memory_percent = {}

    def check_instance_health(self, instance_name: str, instance_config: Dict) -> Dict:
        """æ£€æŸ¥å®žä¾‹å¥åº·çŠ¶æ€"""
        mt5_path = instance_config["path"]
        account = instance_config.get("account")
        proc = MT5Controller.get_instance_process(mt5_path, account)

        health_status = {
            "instance_name": instance_name,
            "is_running": proc is not None,
            "is_frozen": False,
            "cpu_high": False,
            "memory_high": False,
            "details": {}
        }

        if not proc:
            return health_status

        try:
            # CPU ä½¿ç”¨çŽ‡
            cpu_percent = proc.cpu_percent(interval=1)
            health_status["details"]["cpu_percent"] = cpu_percent
            if cpu_percent > monitoring_config["cpu_threshold"]:
                health_status["cpu_high"] = True

            # å†…å­˜ä½¿ç”¨çŽ‡
            memory_info = proc.memory_info()
            memory_percent = proc.memory_percent()
            health_status["details"]["memory_mb"] = memory_info.rss / 1024 / 1024
            health_status["details"]["memory_percent"] = memory_percent
            if memory_percent > monitoring_config["memory_threshold"]:
                health_status["memory_high"] = True

            # å¡é¡¿æ£€æµ‹ï¼ˆé€šè¿‡ CPU ä½¿ç”¨çŽ‡å˜åŒ–åˆ¤æ–­ï¼‰
            if instance_name in self.last_cpu_percent:
                cpu_change = abs(cpu_percent - self.last_cpu_percent[instance_name])
                if cpu_change < 0.1 and cpu_percent > 80:
                    # CPU é«˜ä½†æ²¡æœ‰å˜åŒ–ï¼Œå¯èƒ½å¡é¡¿
                    self.freeze_count[instance_name] = self.freeze_count.get(instance_name, 0) + 1
                    if self.freeze_count[instance_name] >= monitoring_config["freeze_threshold"]:
                        health_status["is_frozen"] = True
                else:
                    self.freeze_count[instance_name] = 0

            self.last_cpu_percent[instance_name] = cpu_percent
            self.last_memory_percent[instance_name] = memory_percent
            self.last_check_time[instance_name] = datetime.now()

            # è¿›ç¨‹ä¿¡æ¯
            health_status["details"]["pid"] = proc.pid
            health_status["details"]["status"] = proc.status()
            health_status["details"]["num_threads"] = proc.num_threads()

        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            logger.error(f"Error checking health for {instance_name}: {e}")

        return health_status

# ====================== åŽç«¯ API é›†æˆ ======================
class BackendAPIClient:
    """åŽç«¯ API å®¢æˆ·ç«¯"""

    def __init__(self):
        self.access_token = None
        self.token_expiry = None

    async def get_token(self) -> Optional[str]:
        """èŽ·å–è®¿é—®ä»¤ç‰Œ"""
        if not backend_config["enabled"]:
            return None

        if self.access_token and self.token_expiry and datetime.now() < self.token_expiry:
            return self.access_token

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{backend_config['url']}/api/v1/auth/login",
                    json={
                        "username": backend_config["username"],
                        "password": backend_config["password"]
                    },
                    timeout=10.0
                )
                if response.status_code == 200:
                    data = response.json()
                    self.access_token = data["access_token"]
                    self.token_expiry = datetime.now() + timedelta(hours=23)
                    logger.info("Backend API token obtained")
                    return self.access_token
        except Exception as e:
            logger.error(f"Failed to get backend token: {e}")
        return None

    async def send_alert(self, title: str, message: str, severity: str = "Warning"):
        """å‘é€å‘Šè­¦åˆ°åŽç«¯"""
        if not backend_config["enabled"]:
            return

        token = await self.get_token()
        if not token:
            return

        try:
            async with httpx.AsyncClient() as client:
                # èŽ·å–ç®¡ç†å‘˜ç”¨æˆ·åˆ—è¡¨
                users_response = await client.get(
                    f"{backend_config['url']}/api/v1/users",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=10.0
                )
                if users_response.status_code != 200:
                    return

                users_data = users_response.json()
                admin_user_ids = [
                    user["user_id"] for user in users_data.get("users", [])
                    if user.get("role") in ["admin", "super_admin"]
                ]

                if not admin_user_ids:
                    return

                # å‘é€é€šçŸ¥
                template_key = {
                    "Error": "mt5_client_error",
                    "Warning": "mt5_client_warning",
                    "Info": "mt5_client_info"
                }.get(severity, "mt5_client_warning")

                notify_response = await client.post(
                    f"{backend_config['url']}/api/v1/notifications/send",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "template_key": template_key,
                        "user_ids": admin_user_ids,
                        "variables": {
                            "title": title,
                            "content": message,
                            "hostname": os.environ.get("COMPUTERNAME", "Unknown"),
                            "severity": severity
                        }
                    },
                    timeout=10.0
                )
                if notify_response.status_code == 200:
                    logger.info(f"Alert sent to backend: {title}")
        except Exception as e:
            logger.error(f"Failed to send alert to backend: {e}")

# ====================== å…¨å±€å®žä¾‹ ======================
controller = MT5Controller()
health_monitor = MT5HealthMonitor()
backend_client = BackendAPIClient()

# ====================== FastAPI åº”ç”¨ ======================
app = FastAPI(title="MT5 Windows Agent V3", version="3.0.0")

# API è®¤è¯
API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)

def verify_api_key(api_key: Optional[str] = Depends(API_KEY_HEADER)):
    if api_key != agent_config["api_key"]:
        raise HTTPException(status_code=401, detail="Invalid API Key")
    return True

# ====================== æ•°æ®æ¨¡åž‹ ======================
class InstanceConfig(BaseModel):
    name: str
    path: str
    account: Optional[str] = None
    password: Optional[str] = None
    server: Optional[str] = None
    is_investor: bool = False
    portable: bool = True
    create_no_window: bool = False

class OperationResponse(BaseModel):
    instance_name: str
    operation: str
    success: bool
    message: str

class InstanceStatus(BaseModel):
    instance_name: str
    display_name: str
    is_running: bool
    health_status: Optional[Dict] = None

# ====================== API ç«¯ç‚¹ ======================
@app.get("/debug/processes", dependencies=[Depends(verify_api_key)])
def debug_processes():
    """è°ƒè¯•ç«¯ç‚¹ï¼šåˆ—å‡ºæ‰€æœ‰MT5è¿›ç¨‹"""
    processes = []
    for proc in psutil.process_iter(['pid', 'name', 'exe', 'cmdline']):
        try:
            if proc.info['name'] == 'terminal64.exe':
                processes.append({
                    "pid": proc.info['pid'],
                    "exe": proc.info.get('exe'),
                    "cmdline": proc.info.get('cmdline', [])
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return {"processes": processes, "count": len(processes)}


AGENT_START_TS = time.time()
# Service name â†’ uvicorn listen port. Authoritative source for /health checks.
# Built-in defaults; dynamically deployed bridges are merged in from
# C:\MT5Agent\bridge_ports.json on startup and on every /bridge/deploy call.
_DEFAULT_BRIDGE_SERVICE_PORTS = {
    "hustle-mt5-mt5-by02":  8002,
    "hustle-mt5-mt5-by03":  8003,
    "hustle-mt5-mt5-ic02":  8022,
    "hustle-mt5-mt5-ic03":  8023,
    "hustle-mt5-mt5-ic02-0": 8024,
    "hustle-mt5-mt5-ic03-0": 8025,
    "hustle-mt5-mt5-bysys": 8886,
    "hustle-mt5-mt5-icsysnew": 8887,
}
BRIDGE_PORTS_FILE = Path("C:/MT5Agent/bridge_ports.json")


def _load_persisted_bridge_ports() -> Dict[str, int]:
    """Merge built-in defaults with any persisted bridge â†’ port mapping.
    Never throws; returns at least the built-in defaults.
    """
    configured = config.get("bridge_service_ports")
    if isinstance(configured, dict):
        return {str(k): int(v) for k, v in configured.items()}
    merged = dict(_DEFAULT_BRIDGE_SERVICE_PORTS)
    try:
        if BRIDGE_PORTS_FILE.exists():
            with open(BRIDGE_PORTS_FILE, "r", encoding="utf-8") as f:
                extra = json.load(f) or {}
            # Only accept str â†’ int entries; ignore anything else
            for k, v in extra.items():
                try:
                    merged[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
    except Exception as e:
        logger.warning(f"bridge_ports.json load failed: {e}")
    return merged


def _persist_bridge_port(service_name: str, port: int):
    """Upsert {service_name: port} into BRIDGE_PORTS_FILE and refresh the
    module-level BRIDGE_SERVICE_PORTS so /health picks it up immediately."""
    global BRIDGE_SERVICE_PORTS, BRIDGE_SERVICES, BRIDGE_PORTS
    data = {}
    try:
        if BRIDGE_PORTS_FILE.exists():
            with open(BRIDGE_PORTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
    except Exception:
        data = {}
    data[service_name] = int(port)
    try:
        BRIDGE_PORTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(BRIDGE_PORTS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"bridge_ports.json write failed: {e}")
    BRIDGE_SERVICE_PORTS = _load_persisted_bridge_ports()
    BRIDGE_SERVICES = list(BRIDGE_SERVICE_PORTS.keys())
    BRIDGE_PORTS = list(BRIDGE_SERVICE_PORTS.values())


def _harden_bridge_service(service_name: str):
    """Apply the two Windows-level self-heal policies to a bridge service:
      1. sc failure: 30s/60s/120s exponential restart on crash (reset 24h).
      2. sc depend= MT5WindowsAgent: Agent starts first, bridges follow.
    Both are idempotent â€” safe to re-run on redeployment. Errors are logged
    but do not abort deployment; an unhardened service still runs, just
    without the automatic recovery net.
    """
    cmds = [
        ["sc.exe", "failure", service_name,
         "reset=", "86400",
         "actions=", "restart/30000/restart/60000/restart/120000"],
        ["sc.exe", "failureflag", service_name, "1"],
        ["sc.exe", "config", service_name, "depend=", "MT5WindowsAgent"],
    ]
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                logger.warning(f"hardening cmd failed: {' '.join(cmd)} â†’ {r.stderr.strip() or r.stdout.strip()}")
        except Exception as e:
            logger.warning(f"hardening cmd error: {' '.join(cmd)} â†’ {e}")


BRIDGE_SERVICE_PORTS = _load_persisted_bridge_ports()
BRIDGE_SERVICES = list(BRIDGE_SERVICE_PORTS.keys())
BRIDGE_PORTS = list(BRIDGE_SERVICE_PORTS.values())


def _query_bridge_services_status():
    """Detect bridge status via TCP port probe + PID lookup from netstat.
    Works regardless of whether bridges were started as Windows services
    (nssm/sc) or as plain processes (subprocess.Popen / Task Scheduler)."""
    import socket as _socket
    from concurrent.futures import ThreadPoolExecutor

    # One netstat call to build portâ†’PID mapping for all bridge ports
    port_to_pid = {}
    try:
        r = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in (r.stdout or "").splitlines():
            if "LISTENING" not in line:
                continue
            parts = line.split()
            if len(parts) < 5:
                continue
            try:
                addr_part = parts[1]
                port = int(addr_part.rsplit(":", 1)[1])
                if port in BRIDGE_SERVICE_PORTS.values():
                    port_to_pid[port] = int(parts[-1])
            except (ValueError, IndexError):
                continue
    except Exception as e:
        logger.debug(f"netstat failed: {e}")

    def _one(svc):
        port = BRIDGE_SERVICE_PORTS.get(svc)
        entry = {"service": svc, "state": "stopped", "pid": None}
        if not port:
            return entry

        # TCP probe â€” the definitive liveness check
        alive = False
        try:
            s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect(("127.0.0.1", port))
            alive = True
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass

        if alive:
            entry["state"] = "running"
            entry["pid"] = port_to_pid.get(port)
        else:
            # Fallback: check SCM in case it's a Windows service
            try:
                proc = subprocess.run(
                    ["sc.exe", "query", svc],
                    capture_output=True, text=True, timeout=1.5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                for line in (proc.stdout or "").splitlines():
                    line_s = line.strip()
                    if line_s.startswith("STATE"):
                        parts = line_s.split()
                        if len(parts) >= 4:
                            scm_state = parts[3].lower()
                            if scm_state in ("running", "paused"):
                                entry["state"] = scm_state
                    elif line_s.startswith("PID"):
                        parts = line_s.split()
                        if len(parts) >= 3:
                            try:
                                entry["pid"] = int(parts[2])
                            except ValueError:
                                pass
            except Exception:
                pass

        return entry

    with ThreadPoolExecutor(max_workers=len(BRIDGE_SERVICES)) as ex:
        return list(ex.map(_one, BRIDGE_SERVICES))


def _listening_bridge_ports():
    """Probe which bridge ports are actually reachable on localhost.
    Direct TCP connect is reliable across sessions/privileges; we run them
    in parallel so a single /health call stays well under 1 second."""
    import socket as _socket
    from concurrent.futures import ThreadPoolExecutor

    def _probe(port):
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        s.settimeout(0.3)
        try:
            s.connect(("127.0.0.1", port))
            return port
        except Exception:
            return None
        finally:
            try:
                s.close()
            except Exception:
                pass

    with ThreadPoolExecutor(max_workers=len(BRIDGE_PORTS)) as ex:
        results = list(ex.map(_probe, BRIDGE_PORTS))
    return sorted([p for p in results if p is not None])


@app.get("/health")
def health_check():
    """
    Health & infra snapshot â€” no API key required so external monitors
    (scheduled task, admin backend) can poll cheaply.
    Returns: agent status, uptime, managed MT5 instances summary,
    7 bridge service states, listening bridge ports.
    """
    now = time.time()
    uptime_s = int(now - AGENT_START_TS)

    # MT5 instance counts â€” cheap, read from loaded instances
    total_inst = 0
    running_inst = 0
    try:
        instances = load_instances()
        total_inst = len(instances)
        for _n, cfg in instances.items():
            if controller.is_instance_running(cfg.get("path", "")):
                running_inst += 1
    except Exception as e:
        logger.warning(f"/health instances probe failed: {e}")

    bridges = _query_bridge_services_status()
    # Treat both Running (4) and Paused (7) as "alive" â€” Paused is the standard
    # operating state under our nssm+Agent setup; uvicorn keeps serving requests.
    bridge_alive = sum(1 for b in bridges if b["state"] in ("running", "paused"))
    bridge_running = sum(1 for b in bridges if b["state"] == "running")
    bridge_paused = sum(1 for b in bridges if b["state"] == "paused")
    bridge_stopped = sum(1 for b in bridges if b["state"] == "stopped")
    # Local TCP probe is unreliable from this nssm-launched service context
    # (loopback connect blocked under some Windows session isolation), so we
    # rely on SCM state as the source of truth here. The external healthcheck
    # task (running as Administrator) does the real port probing.
    listening = []
    for b in bridges:
        port = BRIDGE_SERVICE_PORTS.get(b["service"])
        b["port"] = port
        if b["state"] == "running" and port:
            listening.append(port)

    agent_ok = True  # reached here â†’ process alive
    overall_ok = agent_ok and bridge_alive == len(BRIDGE_SERVICES)

    return {
        "status": "ok" if overall_ok else "degraded",
        "agent": "MT5 Windows Agent V3",
        "version": "3.0.0",
        "session": os.environ.get("SESSIONNAME", "Unknown"),
        "uptime_seconds": uptime_s,
        "timestamp": int(now),
        "instances": {
            "total": total_inst,
            "running": running_inst,
        },
        "bridges": {
            "total": len(BRIDGE_SERVICES),
            "alive": bridge_alive,
            "running": bridge_running,
            "paused": bridge_paused,
            "stopped": bridge_stopped,
            "listening_ports": listening,
            "detail": bridges,
        },
    }

@app.get("/instances", response_model=List[InstanceStatus], dependencies=[Depends(verify_api_key)])
def get_all_instances():
    """èŽ·å–æ‰€æœ‰å®žä¾‹çŠ¶æ€"""
    instances = load_instances()
    status_list = []
    for name, cfg in instances.items():
        is_running = controller.is_instance_running(cfg["path"])
        health_status = None
        if is_running and monitoring_config["enabled"]:
            health_status = health_monitor.check_instance_health(name, cfg)
        status_list.append(InstanceStatus(
            instance_name=name,
            display_name=cfg["name"],
            is_running=is_running,
            health_status=health_status
        ))
    return status_list

@app.get("/instances/{instance_name}", response_model=InstanceStatus, dependencies=[Depends(verify_api_key)])
def get_instance_status(instance_name: str):
    """èŽ·å–å•ä¸ªå®žä¾‹çŠ¶æ€"""
    instances = load_instances()
    if instance_name not in instances:
        raise HTTPException(status_code=404, detail="Instance not found")

    cfg = instances[instance_name]
    is_running = controller.is_instance_running(cfg["path"])
    health_status = None
    if is_running and monitoring_config["enabled"]:
        health_status = health_monitor.check_instance_health(instance_name, cfg)

    return InstanceStatus(
        instance_name=instance_name,
        display_name=cfg["name"],
        is_running=is_running,
        health_status=health_status
    )

@app.post("/instances", dependencies=[Depends(verify_api_key)])
def create_instance(instance: InstanceConfig):
    """åˆ›å»º/æ›´æ–°å®žä¾‹é…ç½® - å·²ç¦ç”¨ï¼Œè¯·åœ¨æ•°æ®åº“ä¸­ç®¡ç†MT5å®¢æˆ·ç«¯"""
    raise HTTPException(
        status_code=501,
        detail="Instance management via API is disabled. Please manage MT5 clients in the database."
    )

@app.delete("/instances/{instance_name}", dependencies=[Depends(verify_api_key)])
def delete_instance(instance_name: str):
    """åˆ é™¤å®žä¾‹é…ç½® - å·²ç¦ç”¨ï¼Œè¯·åœ¨æ•°æ®åº“ä¸­ç®¡ç†MT5å®¢æˆ·ç«¯"""
    raise HTTPException(
        status_code=501,
        detail="Instance management via API is disabled. Please manage MT5 clients in the database."
    )

@app.post("/instances/{instance_name}/start", response_model=OperationResponse, dependencies=[Depends(verify_api_key)])
def start_instance(instance_name: str, wait_seconds: int = 5):
    """å¯åŠ¨å®žä¾‹"""
    instances = load_instances()
    if instance_name not in instances:
        raise HTTPException(status_code=404, detail="Instance not found")

    cfg = instances[instance_name]
    _assert_start_allowed(
        instance_name, cfg.get("name"), cfg.get("bridge_service"),
        port=cfg.get("bridge_port"), login=cfg.get("account")
    )
    bridge_service = cfg.get("bridge_service")
    if bridge_service:
        try:
            bridge_result = start_bridge(bridge_service)
        except HTTPException as exc:
            if exc.status_code != 500:
                raise
            bridge_result = {"success": True, "message": "Bridge startup in progress"}
        success = bool(bridge_result.get("success"))
    else:
        success = controller.start_instance(cfg, wait_seconds)
    return OperationResponse(
        instance_name=instance_name,
        operation="start",
        success=success,
        message=f"Instance {cfg['name']} {'started successfully' if success else 'failed to start'}"
    )

@app.post("/instances/{instance_name}/stop", response_model=OperationResponse, dependencies=[Depends(verify_api_key)])
def stop_instance(instance_name: str, force: bool = True):
    """åœæ­¢å®žä¾‹"""
    instances = load_instances()
    if instance_name not in instances:
        raise HTTPException(status_code=404, detail="Instance not found")

    cfg = instances[instance_name]
    bridge_service = cfg.get("bridge_service")
    if bridge_service:
        stop_bridge(bridge_service)
    success = controller.stop_instance(cfg, force)
    return OperationResponse(
        instance_name=instance_name,
        operation="stop",
        success=success,
        message=f"Instance {cfg['name']} {'stopped successfully' if success else 'failed to stop'}"
    )

@app.post("/instances/{instance_name}/restart", response_model=OperationResponse, dependencies=[Depends(verify_api_key)])
def restart_instance(instance_name: str, wait_seconds: int = 5):
    """é‡å¯å®žä¾‹"""
    instances = load_instances()
    if instance_name not in instances:
        raise HTTPException(status_code=404, detail="Instance not found")

    cfg = instances[instance_name]
    _assert_start_allowed(
        instance_name, cfg.get("name"), cfg.get("bridge_service"),
        port=cfg.get("bridge_port"), login=cfg.get("account")
    )
    bridge_service = cfg.get("bridge_service")
    if bridge_service:
        stop_bridge(bridge_service)
        time.sleep(2)
        try:
            start_bridge(bridge_service)
        except HTTPException as exc:
            if exc.status_code != 500:
                raise
        success = True
    else:
        success = controller.restart_instance(cfg, wait_seconds)
    return OperationResponse(
        instance_name=instance_name,
        operation="restart",
        success=success,
        message=f"Instance {cfg['name']} {'restarted successfully' if success else 'failed to restart'}"
    )

@app.get("/logs", dependencies=[Depends(verify_api_key)])
def get_logs(lines: int = 100):
    """èŽ·å–æ—¥å¿—æ–‡ä»¶æœ€åŽNè¡Œ"""
    try:
        if not LOG_FILE.exists():
            return {"logs": [], "message": "Log file not found"}

        with open(LOG_FILE, 'r', encoding='utf-8') as f:
            all_lines = f.readlines()
            last_lines = all_lines[-lines:] if len(all_lines) > lines else all_lines
            return {
                "logs": [line.strip() for line in last_lines],
                "total_lines": len(all_lines),
                "returned_lines": len(last_lines)
            }
    except Exception as e:
        logger.error(f"Failed to read logs: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to read logs: {str(e)}")

# ====================== Bridge å®žä¾‹æŽ§åˆ¶ ======================
def _resolve_bridge_dir(service_name: str) -> Path:
    """Resolve a bridge only inside the canonical D:\\QHMT5 namespace."""
    service_name = _validate_service_name(service_name)
    configured = config.get("bridge_service_dirs")
    if isinstance(configured, dict):
        if service_name not in configured:
            raise HTTPException(status_code=404, detail="Unknown bridge service on fixed-slot host")
        candidate = Path(str(configured[service_name])).resolve()
        if candidate == _QHMT5_ROOT or _QHMT5_ROOT not in candidate.parents:
            raise HTTPException(status_code=409, detail="Bridge directory is outside D:/QHMT5")
        return candidate
    short_name = service_name.removeprefix("hustle-mt5-mt5-")
    return (_QHMT5_ROOT / "instances" / short_name).resolve()


def _supervisor_hold_file(service_name: str, deploy_dir: Path) -> Optional[Path]:
    root = config.get("supervisor_root")
    if not root and "qhmt5" in str(deploy_dir).lower():
        root = "D:/QHMT5"
    if not root:
        return None
    hold_dir = Path(root) / "holds"
    hold_dir.mkdir(parents=True, exist_ok=True)
    short_name = service_name.removeprefix("hustle-mt5-mt5-")
    return hold_dir / f"{short_name}.hold"


def _read_bridge_env(deploy_dir: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    with open(deploy_dir / ".env", encoding="utf-8-sig") as f:
        for raw_line in f:
            line = raw_line.strip()
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    if values.get("API_KEY_FILE"):
        values["API_KEY"] = _read_secret_file(values["API_KEY_FILE"], "bridge_api_key")
    if values.get("MT5_PASSWORD_FILE"):
        values["MT5_PASSWORD"] = _read_secret_file(
            values["MT5_PASSWORD_FILE"], f"mt5_password:{deploy_dir.name}"
        )
    return values


@app.get("/bridge/{service_name}/status", dependencies=[Depends(verify_api_key)])
def get_bridge_status(service_name: str):
    """èŽ·å– Bridge æœåŠ¡çŠ¶æ€ï¼ˆåŸºäºŽç«¯å£ç›‘å¬æ£€æµ‹ï¼Œä¸ä¾èµ– NSSMï¼‰"""
    try:
        import socket as _socket
        deploy_dir = _resolve_bridge_dir(service_name)
        env_file = deploy_dir / ".env"

        # ä»Ž .env è¯»å–ç«¯å£
        port = None
        if env_file.exists():
            with open(env_file, encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("SERVICE_PORT="):
                        try:
                            port = int(line.strip().split("=", 1)[1])
                        except Exception:
                            pass

        # æ£€æŸ¥ç«¯å£æ˜¯å¦ç›‘å¬
        is_running = False
        if port:
            try:
                with _socket.create_connection(("127.0.0.1", port), timeout=1):
                    is_running = True
            except Exception:
                is_running = False

        status = "SERVICE_RUNNING" if is_running else "SERVICE_STOPPED"
        return {
            "service_name": service_name,
            "status": status,
            "is_running": is_running,
            "port": port,
        }
    except Exception as e:
        logger.error(f"Failed to get bridge status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/bridge/{service_name}/start", dependencies=[Depends(verify_api_key)])
def start_bridge(service_name: str):
    """å¯åŠ¨ Bridge æœåŠ¡ï¼ˆç›´æŽ¥å¯åŠ¨è¿›ç¨‹ï¼Œæ”¯æŒ Session 2 æ¡Œé¢æ¨¡å¼ï¼‰"""
    import socket as _socket, time as _time

    _assert_start_allowed(service_name)
    deploy_dir = _resolve_bridge_dir(service_name)
    env_file = deploy_dir / ".env"

    if not deploy_dir.exists():
        raise HTTPException(status_code=404, detail=f"Bridge ç›®å½•ä¸å­˜åœ¨: {deploy_dir}")

    # è¯»å– .env
    env = dict(os.environ)
    port = None
    try:
        env_values = _read_bridge_env(deploy_dir)
        env.update(env_values)
        port = int(env_values.get("SERVICE_PORT", "0"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f".env è¯»å–å¤±è´¥: {e}")

    if not port:
        raise HTTPException(status_code=500, detail="æ— æ³•ä»Ž .env èŽ·å– SERVICE_PORT")

    # æ£€æŸ¥æ˜¯å¦å·²è¿è¡Œ
    _assert_start_allowed(
        service_name,
        env_values.get("INSTANCE_NAME"),
        port=port,
        login=env_values.get("MT5_LOGIN"),
    )

    try:
        with _socket.create_connection(("127.0.0.1", port), timeout=1):
            return {"service_name": service_name, "operation": "start",
                    "success": True, "message": f"Bridge å·²åœ¨ç«¯å£ {port} è¿è¡Œ"}
    except Exception:
        pass

    hold_file = _supervisor_hold_file(service_name, deploy_dir)
    was_held = bool(hold_file and hold_file.exists())
    if was_held:
        hold_file.unlink()

    configured_dirs = config.get("bridge_service_dirs")
    is_supervisor_managed = (
        isinstance(configured_dirs, dict)
        and service_name in configured_dirs
        and bool(config.get("supervisor_root"))
    )
    if is_supervisor_managed:
        try:
            subprocess.run(
                ["schtasks", "/run", "/tn", "Testgo-MT5-Supervisor"],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            logger.warning(f"Supervisor wake request failed: {exc}")
        return {"service_name": service_name, "operation": "start",
                "success": True, "message": "Supervisor start/resume requested"}
    is_qh_layout = "qhmt5" in str(deploy_dir).lower()
    if is_qh_layout:
        family = "bybit" if "bybit" in env.get("MT5_SERVER", "").lower() else "ic"
        python_exe = Path(f"D:/QHMT5/runtime/releases/v1/venv-{family}/Scripts/python.exe")
        app_dir = deploy_dir
        app_module = "app.main:app"
    else:
        python_exe = deploy_dir / "venv" / "Scripts" / "python.exe"
        app_dir = deploy_dir / "app"
        app_module = "main:app"

    if not python_exe.exists():
        raise HTTPException(status_code=404, detail=f"Python çŽ¯å¢ƒä¸å­˜åœ¨: {python_exe}")

    env["PYTHONUNBUFFERED"] = "1"

    try:
        (deploy_dir / "logs").mkdir(parents=True, exist_ok=True)
        log_out = open(deploy_dir / "logs" / "stdout.log", "w")
        log_err = open(deploy_dir / "logs" / "stderr.log", "w")
        proc = subprocess.Popen(
            [str(python_exe), "-m", "uvicorn", app_module,
             "--host", "0.0.0.0", "--port", str(port)],
            cwd=str(app_dir),
            env=env,
            stdout=log_out,
            stderr=log_err,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        log_out.close()
        log_err.close()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"å¯åŠ¨å¤±è´¥: {e}")

    # ç­‰å¾…ç«¯å£å°±ç»ªï¼ˆæœ€å¤š 15sï¼‰
    for _ in range(15):
        _time.sleep(1)
        if proc.poll() is not None:
            raise HTTPException(status_code=500,
                                detail=f"Bridge è¿›ç¨‹æ„å¤–é€€å‡ºï¼Œrc={proc.returncode}")
        try:
            with _socket.create_connection(("127.0.0.1", port), timeout=1):
                logger.info(f"Bridge {service_name} started, PID={proc.pid}, port={port}")
                return {"service_name": service_name, "operation": "start",
                        "success": True, "message": f"Bridge å¯åŠ¨æˆåŠŸ (PID={proc.pid}, port={port})"}
        except Exception:
            pass

    raise HTTPException(status_code=500, detail=f"Bridge å¯åŠ¨è¶…æ—¶ï¼Œç«¯å£ {port} æœªå°±ç»ª")


@app.post("/bridge/{service_name}/stop", dependencies=[Depends(verify_api_key)])
def stop_bridge(service_name: str):
    """åœæ­¢ Bridge æœåŠ¡ï¼ˆæŒ‰ç«¯å£æŸ¥æ‰¾è¿›ç¨‹å¹¶ç»ˆæ­¢ï¼‰"""
    import socket as _socket

    deploy_dir = _resolve_bridge_dir(service_name)
    env_file = deploy_dir / ".env"

    hold_file = _supervisor_hold_file(service_name, deploy_dir)
    if hold_file:
        hold_file.write_text(f"manual stop {datetime.utcnow().isoformat()}Z\n", encoding="ascii")

    # è¯»å–ç«¯å£
    port = None
    try:
        with open(env_file, encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith("SERVICE_PORT="):
                    try:
                        port = int(line.strip().split("=", 1)[1])
                    except Exception:
                        pass
    except Exception as e:
        raise HTTPException(status_code=500, detail=f".env è¯»å–å¤±è´¥: {e}")

    if not port:
        raise HTTPException(status_code=500, detail="æ— æ³•ä»Ž .env èŽ·å– SERVICE_PORT")

    # æ£€æŸ¥æ˜¯å¦åœ¨è¿è¡Œ
    try:
        with _socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
    except Exception:
        return {"service_name": service_name, "operation": "stop",
                "success": True, "message": "Bridge å·²åœæ­¢"}

    # ç”¨ psutil æ‰¾åˆ°ç›‘å¬è¯¥ç«¯å£çš„è¿›ç¨‹å¹¶ç»ˆæ­¢
    killed = []
    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.laddr.port == port and conn.status == "LISTEN":
                try:
                    proc = psutil.Process(conn.pid)
                    # ç»ˆæ­¢æ•´ä¸ªè¿›ç¨‹æ ‘
                    for child in proc.children(recursive=True):
                        child.kill()
                    proc.kill()
                    killed.append(conn.pid)
                    logger.info(f"Killed bridge process PID={conn.pid} on port {port}")
                except Exception as e:
                    logger.warning(f"Failed to kill PID={conn.pid}: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"è¿›ç¨‹æŸ¥æ‰¾å¤±è´¥: {e}")

    if not killed:
        # å…œåº•ï¼šæŒ‰ deploy_path æŸ¥æ‰¾ uvicorn è¿›ç¨‹
        deploy_str = str(deploy_dir).lower()
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmdline = " ".join(proc.info.get("cmdline") or []).lower()
                if service_name.lower() in cmdline and "uvicorn" in cmdline:
                    proc.kill()
                    killed.append(proc.pid)
            except Exception:
                pass

    return {"service_name": service_name, "operation": "stop",
            "success": True, "message": f"å·²ç»ˆæ­¢è¿›ç¨‹: {killed}" if killed else "è¿›ç¨‹å·²åœæ­¢"}


@app.post("/bridge/{service_name}/restart", dependencies=[Depends(verify_api_key)])
def restart_bridge(service_name: str):
    _assert_start_allowed(service_name)
    """é‡å¯ Bridge æœåŠ¡"""
    # å…ˆåœæ­¢
    try:
        stop_bridge(service_name)
    except Exception:
        pass

    import time as _time
    _time.sleep(2)

    # å†å¯åŠ¨
    return start_bridge(service_name)


@app.post("/bridge/deploy", dependencies=[Depends(verify_api_key)])
def deploy_bridge(request: BridgeDeployRequest):
    """
    éƒ¨ç½²æ–°çš„ Bridge å®žä¾‹å’Œ MT5 å®¢æˆ·ç«¯

    Args:
        request: éƒ¨ç½²è¯·æ±‚å‚æ•°

    Returns:
        éƒ¨ç½²ç»“æžœ
    """
    if not bool(config.get("allow_bridge_deploy", False)):
        raise HTTPException(status_code=409, detail="Dynamic bridge deployment is disabled on this host")
    _validate_service_name(request.service_name)
    _assert_start_allowed(
        request.service_name, port=request.service_port, login=request.mt5_login
    )
    import shutil
    import configparser

    try:
        # ==================== 0. ç«¯å£å†²çªæ£€æµ‹ ====================
        import socket as _socket
        try:
            with _socket.create_connection(("127.0.0.1", request.service_port), timeout=1):
                raise HTTPException(status_code=409, detail=f"ç«¯å£ {request.service_port} å·²è¢«å ç”¨ï¼ˆæ­£åœ¨ç›‘å¬ï¼‰")
        except (ConnectionRefusedError, OSError):
            pass

        if (request.service_port in BRIDGE_SERVICE_PORTS.values()
                and request.service_name not in BRIDGE_SERVICE_PORTS):
            raise HTTPException(status_code=409, detail=f"ç«¯å£ {request.service_port} å·²åˆ†é…ç»™å…¶ä»– Bridge å®žä¾‹")

        # ==================== 1. éƒ¨ç½² MT5 å®¢æˆ·ç«¯ ====================
        # ç”Ÿæˆæ–°çš„ MT5 å®¢æˆ·ç«¯ç›®å½•å
        mt5_client_dir = Path(f"D:/MetaTrader 5-{request.service_port}")

        if mt5_client_dir.exists():
            raise HTTPException(status_code=400, detail=f"MT5å®¢æˆ·ç«¯ç›®å½•å·²å­˜åœ¨: {mt5_client_dir}")

        # å¤åˆ¶æ•´ä¸ª MT5 å®¢æˆ·ç«¯ç›®å½•
        # ä¼˜å…ˆç”¨ mt5_template_pathï¼ˆå¹³å°é…ç½®ï¼‰ï¼Œå…¶æ¬¡å…œåº• D:/MetaTrader 5-template
        if request.mt5_template_path:
            source_mt5_dir = Path(request.mt5_template_path).parent
        else:
            source_mt5_dir = Path("D:/MetaTrader 5-template")  # å…œåº•é»˜è®¤
        if not source_mt5_dir.exists():
            raise HTTPException(status_code=404, detail=f"MT5æ¨¡æ¿æºç›®å½•ä¸å­˜åœ¨: {source_mt5_dir}")

        logger.info(f"Copying MT5 client from {source_mt5_dir} to {mt5_client_dir}")
        
        # ä½¿ç”¨ robocopy å¤åˆ¶ï¼Œå¯ä»¥è·³è¿‡è¢«é”å®šçš„æ–‡ä»¶
        robocopy_cmd = [
            'robocopy',
            str(source_mt5_dir),
            str(mt5_client_dir),
            '/E',      # å¤åˆ¶æ‰€æœ‰å­ç›®å½•ï¼ˆåŒ…æ‹¬ç©ºç›®å½•ï¼‰
            '/R:0',    # å¤±è´¥æ—¶ä¸é‡è¯•
            '/W:0',    # é‡è¯•é—´éš”0ç§’
            '/COPY:DAT',  # åªå¤åˆ¶æ•°æ®ã€å±žæ€§ã€æ—¶é—´æˆ³
            '/DCOPY:T',   # åªå¤åˆ¶ç›®å½•æ—¶é—´æˆ³
            '/NFL',    # ä¸è®°å½•æ–‡ä»¶åˆ—è¡¨
            '/NDL',    # ä¸è®°å½•ç›®å½•åˆ—è¡¨
            '/NJH',    # ä¸æ˜¾ç¤ºä½œä¸šå¤´
            '/NJS',    # ä¸æ˜¾ç¤ºä½œä¸šæ‘˜è¦
            '/NP',     # ä¸æ˜¾ç¤ºè¿›åº¦ç™¾åˆ†æ¯”
        ]
        
        result = subprocess.run(robocopy_cmd, capture_output=True, text=True, timeout=300)
        
        # robocopy è¿”å›žç ï¼š0-15 è¡¨ç¤ºæˆåŠŸï¼ˆå¯èƒ½æœ‰éƒ¨åˆ†æ–‡ä»¶è¢«è·³è¿‡ï¼‰ï¼Œ16+ è¡¨ç¤ºè‡´å‘½é”™è¯¯
        if result.returncode >= 16:
            logger.error(f"Robocopy failed with code {result.returncode}: {result.stderr}")
            raise HTTPException(status_code=500, detail=f"MT5ç›®å½•å¤åˆ¶å¤±è´¥: {result.stderr}")
        
        logger.info(f"MT5 client copied successfully (robocopy exit code: {result.returncode})")

        # ä¿®æ”¹ MT5 é…ç½®æ–‡ä»¶ - common.iniï¼ˆUTF-16-LE with BOMï¼Œä¿æŒ MT5 åŽŸç”Ÿæ ¼å¼ï¼‰
        common_ini_path = mt5_client_dir / "Config" / "common.ini"
        try:
            # ç¡®ä¿ Config ç›®å½•å­˜åœ¨
            (mt5_client_dir / "Config").mkdir(parents=True, exist_ok=True)

            if common_ini_path.exists():
                # è¯»å–å·²æœ‰æ–‡ä»¶ï¼ˆUTF-16-LE with BOMï¼‰
                with open(common_ini_path, 'rb') as f:
                    raw = f.read()
                text = raw.decode('utf-16-le')
                if text.startswith('\ufeff'):
                    text = text[1:]
                lines = text.splitlines()
                new_lines = []
                for line in lines:
                    if line.strip().startswith('Login='):
                        new_lines.append(f'Login={request.mt5_login}')
                    elif line.strip().startswith('Server='):
                        new_lines.append(f'Server={request.mt5_server}')
                    else:
                        new_lines.append(line)
                output = '\r\n'.join(new_lines) + '\r\n'
            else:
                # æ—  common.iniï¼ˆIC Markets ç­‰æ–°æ¨¡æ¿ï¼‰ï¼Œä»Žå¤´åˆ›å»º
                output = f'[Common]\r\nLogin={request.mt5_login}\r\nServer={request.mt5_server}\r\nProxyEnable=0\r\nProxyType=0\r\nProxyAddress=\r\nCertInstall=0\r\nNewsEnable=1\r\n[Charts]\r\nProfileLast=Default\r\nMaxBars=100000\r\nPrintColor=0\r\nSaveDeleted=0\r\nTradeHistory=1\r\nTradeLevels=1\r\n[Experts]\r\nAllowDllImport=0\r\nEnabled=1\r\nAccount=1\r\nProfile=1\r\n'

            # å†™å›ž UTF-16-LE with BOM
            with open(common_ini_path, 'wb') as f:
                f.write(b'\xff\xfe')  # BOM
                f.write(output.encode('utf-16-le'))

            logger.info(f"Updated MT5 common.ini (UTF-16-LE): Login={request.mt5_login}, Server={request.mt5_server}")
        except Exception as e:
            logger.warning(f"Failed to update common.ini: {e}, continuing anyway")

        # æ¸…ç†æ—§çš„è´¦æˆ·æ•°æ®ï¼ˆè®© MT5 é‡æ–°ç™»å½•ï¼‰
        accounts_dat = mt5_client_dir / "Config" / "accounts.dat"
        if accounts_dat.exists():
            accounts_dat.unlink()
            logger.info("Cleared old accounts.dat")

        # æ¸…ç†æ—§çš„æœåŠ¡å™¨æ•°æ®ï¼ˆä¸åˆ ï¼ä¿ç•™æ¨¡æ¿ä¸­å·²é…ç½®çš„æœåŠ¡å™¨åˆ—è¡¨ï¼‰
        # servers_dat åŒ…å«è¯¥å¹³å°çš„æœåŠ¡å™¨ä¿¡æ¯ï¼Œåˆ é™¤åŽ MT5 éœ€è¦é‡æ–°å‘çŽ°ï¼Œä¼šå¯¼è‡´æ— æ³•è‡ªåŠ¨è¿žæŽ¥
        # servers_dat = mt5_client_dir / "Config" / "servers.dat"

        # æ–°çš„ MT5 å®¢æˆ·ç«¯è·¯å¾„
        new_mt5_path = str(mt5_client_dir / "terminal64.exe")

        # ==================== 1.5 é…ç½®äº§å“/ç¬¦å·ï¼ˆChart Profilesï¼‰ ====================
        if request.symbols:
            try:
                # é…ç½® Default chart profile â€” æ¯ä¸ªäº§å“ä¸€ä¸ªå›¾è¡¨çª—å£
                charts_dir = mt5_client_dir / "Profiles" / "Charts" / "Default"
                charts_dir.mkdir(parents=True, exist_ok=True)

                # åˆ é™¤æ—§çš„ chart æ–‡ä»¶
                for old_chr in charts_dir.glob("chart*.chr"):
                    old_chr.unlink()

                # ä¸ºæ¯ä¸ªäº§å“åˆ›å»ºå›¾è¡¨æ–‡ä»¶ï¼ˆUTF-16-LE with BOMï¼‰
                for idx, symbol in enumerate(request.symbols):
                    chr_content = (
                        f'<chart>\r\n'
                        f'id={128968168864101562 + idx}\r\n'
                        f'symbol={symbol}\r\n'
                        f'period_type=0\r\n'
                        f'period_size=1\r\n'
                        f'digits=2\r\n'
                        f'tick_size=0.000000\r\n'
                        f'scale_fix=0\r\n'
                        f'</chart>\r\n'
                    )
                    chr_path = charts_dir / f"chart{idx+1:02d}.chr"
                    with open(chr_path, 'wb') as f:
                        f.write(b'\xff\xfe')
                        f.write(chr_content.encode('utf-16-le'))

                # æ›´æ–° terminal.ini çš„ MarketWatch ç¬¦å·åˆ—è¡¨ï¼ˆç¡®ä¿ Market Watch çª—å£æ˜¾ç¤ºè¿™äº›äº§å“ï¼‰
                terminal_ini_path = mt5_client_dir / "Config" / "terminal.ini"
                if terminal_ini_path.exists():
                    with open(terminal_ini_path, 'rb') as f:
                        raw = f.read()
                    text = raw.decode('utf-16-le') if raw[:2] == b'\xff\xfe' else raw.decode('utf-8', errors='replace')
                    if text.startswith('\ufeff'):
                        text = text[1:]

                    # åœ¨æ–‡ä»¶æœ«å°¾æ·»åŠ /æ›´æ–° Symbols é…ç½®
                    lines = text.splitlines()
                    # ç§»é™¤æ—§çš„ [SymbolsSelected] éƒ¨åˆ†
                    new_lines = []
                    skip = False
                    for line in lines:
                        if line.strip() == '[SymbolsSelected]':
                            skip = True
                            continue
                        if skip and line.startswith('['):
                            skip = False
                        if not skip:
                            new_lines.append(line)

                    # æ·»åŠ æ–°çš„ [SymbolsSelected] éƒ¨åˆ†
                    new_lines.append('[SymbolsSelected]')
                    for symbol in request.symbols:
                        new_lines.append(f'{symbol}=1')

                    output = '\r\n'.join(new_lines) + '\r\n'
                    with open(terminal_ini_path, 'wb') as f:
                        f.write(b'\xff\xfe')
                        f.write(output.encode('utf-16-le'))

                logger.info(f"Configured {len(request.symbols)} symbols in chart profiles: {request.symbols}")
            except Exception as e:
                logger.warning(f"Failed to configure symbols: {e}, continuing anyway")

        # ==================== 2. éƒ¨ç½² Bridge æœåŠ¡ ====================
        deploy_dir = Path(f"D:/{request.service_name}")
        if deploy_dir.exists():
            raise HTTPException(status_code=400, detail=f"Bridgeéƒ¨ç½²ç›®å½•å·²å­˜åœ¨: {deploy_dir}")

        deploy_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Created Bridge deployment directory: {deploy_dir}")

        # åˆ›å»ºå­ç›®å½•
        (deploy_dir / "app").mkdir(exist_ok=True)
        (deploy_dir / "logs").mkdir(exist_ok=True)
        (deploy_dir / "venv").mkdir(exist_ok=True)

        # Persist references only. The values are placed in the ACL-protected
        # target secret store and are never written to .env or a command line.
        bridge_key_path = SECRET_ROOT / "bridge-api-key.txt"
        password_path = SECRET_ROOT / "instances" / request.service_name / "mt5-password.txt"
        _write_protected_secret(str(bridge_key_path), request.api_key, "bridge_api_key")
        _write_protected_secret(str(password_path), request.mt5_password, "mt5_password")
        env_content = f"""# Bridge instance references (secrets are out-of-band)
API_KEY_FILE={bridge_key_path}
MT5_LOGIN={request.mt5_login}
MT5_PASSWORD_FILE={password_path}
MT5_SERVER={request.mt5_server}
MT5_PATH={new_mt5_path}
MT5_PORTABLE=1
SERVICE_PORT={request.service_port}
INSTANCE_NAME={request.service_name}
"""
        with open(deploy_dir / ".env", "w", encoding="utf-8") as f:
            f.write(env_content)
        logger.info(f"Created .env file with MT5 path: {new_mt5_path}")

        # å¤åˆ¶ Bridge åº”ç”¨ä»£ç ï¼ˆä»Žæ¨¡æ¿ç›®å½•ï¼‰
        template_dir = Path("D:/hustle-mt5-template")
        if template_dir.exists():
            shutil.copytree(template_dir / "app", deploy_dir / "app", dirs_exist_ok=True)
            shutil.copytree(template_dir / "venv", deploy_dir / "venv", dirs_exist_ok=True)
            if (template_dir / "requirements.txt").exists():
                shutil.copy(template_dir / "requirements.txt", deploy_dir / "requirements.txt")
            logger.info(f"Copied Bridge application from template")
        else:
            logger.warning(f"Template directory not found: {template_dir}")

        # ==================== 3. é…ç½® Windows æœåŠ¡ ====================
        uvicorn_path = str(deploy_dir / "venv" / "Scripts" / "uvicorn.exe")
        app_dir = str(deploy_dir / "app")

        nssm_commands = [
            ['C:/nssm/nssm.exe', 'install', request.service_name, uvicorn_path],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppParameters', f'main:app --host 0.0.0.0 --port {request.service_port}'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppDirectory', app_dir],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppExit', 'Default', 'Restart'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppEnvironmentExtra', ':PYTHONUNBUFFERED=1'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppStdout', str(deploy_dir / 'logs' / 'stdout.log')],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppStderr', str(deploy_dir / 'logs' / 'stderr.log')],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppRotateFiles', '1'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppRotateOnline', '1'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppRotateSeconds', '86400'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'AppRotateBytes', '10485760'],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'DisplayName', request.service_name],
            ['C:/nssm/nssm.exe', 'set', request.service_name, 'Start', 'SERVICE_AUTO_START'],
        ]

        for cmd in nssm_commands:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if result.returncode != 0:
                logger.error(f"NSSM command failed: {' '.join(cmd)}, error: {result.stderr}")
                raise HTTPException(status_code=500, detail=f"æœåŠ¡é…ç½®å¤±è´¥: {result.stderr}")

        logger.info(f"Bridge service {request.service_name} configured successfully")

        # ==================== 3.1 åŠ å›ºï¼šsc failure + depend= MT5WindowsAgent ====================
        # Ensures newly-deployed bridges inherit the same self-heal + start-order
        # policies as the built-in seven. Harmless if re-run on redeploy.
        _harden_bridge_service(request.service_name)
        _persist_bridge_port(request.service_name, request.service_port)
        logger.info(f"Bridge service {request.service_name} hardened (sc failure + depend=MT5WindowsAgent), port persisted")

        # å¯åŠ¨æœåŠ¡
        result = subprocess.run(['C:/nssm/nssm.exe', 'start', request.service_name], capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            logger.warning(f"Failed to start service: {result.stderr}")

        # ==================== 3.5 é¦–æ¬¡å¯åŠ¨ MT5 å†™å…¥ç™»å½•å‡­è¯ï¼ˆæ–¹æ¡ˆ1Â·è½®è¯¢åŠ å›º 20260621ï¼‰====================
        # MT5 ä¸åœ¨ common.ini å­˜å¯†ç ï¼Œéœ€å¯åŠ¨ä¸€æ¬¡è®©å®ƒè‡ªåŠ¨ç™»å½•å¹¶ä¿å­˜ accounts.datã€‚
        # æ—§å®žçŽ°ç”¨ /login:/password:/server: CLI å‚æ•° + å›ºå®š sleep(15) â†’ IC Markets å®žæµ‹æŽˆæƒçº¦éœ€ ~58sï¼Œ
        # 15s å†…è¢« killï¼Œaccounts.dat ä»Žæœªå†™æˆ â†’ GUI é¦–ç™»è¦äººå·¥å¡«ï¼ˆæœ¬æ¬¡æ ¹å› ï¼‰ã€‚
        # æ”¹ï¼šâ‘  ç”¨ MT5 å®˜æ–¹ /config:ini è‡ªå¯ç™»å½•ï¼ˆ[Common] æ®µï¼Œæ¯” CLI å‚æ•°å¯é ï¼Œå—æŽ§æµ‹è¯• 2s å†™ datã€58s æŽˆæƒæˆåŠŸï¼‰ï¼›
        #     â‘¡ è½®è¯¢ã€ç»ˆç«¯æ—¥å¿—å‡ºçŽ° "authorized"ã€‘æˆ– accounts.dat ç¨³å®šï¼Œæœ€é•¿ 90sï¼Œåˆ°ç‚¹æ‰ killï¼›
        #     â‘¢ ç»“æŸåŽç«‹å³åˆ é™¤å«æ˜Žæ–‡å¯†ç çš„ iniï¼ˆä¸åœ¨ç£ç›˜ä¹…ç•™ï¼‰ï¼›â‘£ å¤±è´¥ä¸å†é™é»˜è°ŽæŠ¥ï¼Œå†™æ˜Žç¡® WARNING ä¾›æŽ’æŸ¥ã€‚
        # ä»…ä½œç”¨äºŽæœ¬æ¬¡æ–°éƒ¨ç½²çš„ç›®å½• mt5_client_dirï¼Œç»ä¸è§¦ç¢°ä»»ä½•å·²éƒ¨ç½²å®žä¾‹/æ¡¥ã€‚
        login_ok = False
        cfg_ini = None
        mt5_proc = None
        try:
            mt5_exe = mt5_client_dir / "terminal64.exe"
            if mt5_exe.exists():
                cfg_ini = mt5_client_dir / "_autologin.ini"
                # UTF-16-LEï¼ˆMT5 config åŽŸç”Ÿç¼–ç ï¼‰ï¼›KeepPrivate=1 é¿å…æŠŠå¯†ç å›žå†™è¿› common.ini
                mt5_password = _read_secret_file(str(password_path), "mt5_password")
                _cfg = (f"[Common]\r\nLogin={request.mt5_login}\r\n"
                        f"Password={mt5_password}\r\nServer={request.mt5_server}\r\n"
                        f"KeepPrivate=1\r\nNewsEnable=0\r\n")
                cfg_ini.write_text(_cfg, encoding="utf-16-le")
                _set_exact_file_acl(cfg_ini, "temporary MT5 login config")

                accounts_dat_path = mt5_client_dir / "Config" / "accounts.dat"
                logger.info(f"Starting MT5 for initial login via /config: {request.mt5_login}@{request.mt5_server}")
                mt5_proc = subprocess.Popen(
                    [str(mt5_exe), '/portable', f'/config:{cfg_ini}'],
                    cwd=str(mt5_client_dir),
                )

                # è½®è¯¢æŽˆæƒæˆåŠŸï¼ˆæœ€é•¿ 90sï¼‰ï¼šç»ˆç«¯æ—¥å¿— logs/YYYYMMDD.log å‡ºçŽ° "'{login}': authorized"
                # å³çœŸæ­£ç™»å½•æˆåŠŸã€accounts.dat å·²å†™å…¥ï¼›æ¯”å•çº¯ç­‰ accounts.dat å‡ºçŽ°æ›´å‡†ï¼ˆdat ä¼šå…ˆå‡ºç©ºå£³ï¼‰ã€‚
                import glob as _glob, re as _re
                deadline = time.time() + 90.0
                while time.time() < deadline:
                    time.sleep(3)
                    try:
                        log_dir = mt5_client_dir / "logs"
                        latest = None
                        if log_dir.exists():
                            cands = sorted(log_dir.glob("20*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
                            latest = cands[0] if cands else None
                        if latest:
                            txt = latest.read_text(encoding="utf-16-le", errors="ignore")
                            if (f"'{request.mt5_login}': authorized" in txt) or ("authorized on" in txt and str(request.mt5_login) in txt):
                                login_ok = True
                                break
                    except Exception:
                        pass
                    # å…œåº•ï¼šaccounts.dat å·²å­˜åœ¨ä¸”éžç©ºä¹Ÿç®—ï¼ˆæžå°‘æ•°æ—¥å¿—æ ¼å¼å¼‚å¸¸æ—¶ï¼‰
                    try:
                        if accounts_dat_path.exists() and accounts_dat_path.stat().st_size > 256 and (time.time() > deadline - 60):
                            login_ok = True
                            break
                    except Exception:
                        pass

                # å…³é—­ MT5
                try:
                    mt5_proc.terminate()
                    mt5_proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    mt5_proc.kill()
                # åˆ é™¤å«æ˜Žæ–‡å¯†ç çš„ä¸´æ—¶ iniï¼ˆå®‰å…¨ï¼šä¸åœ¨ç£ç›˜ä¹…ç•™ï¼‰
                try:
                    cfg_ini.unlink()
                except Exception:
                    pass

                dat_ok = accounts_dat_path.exists() and accounts_dat_path.stat().st_size > 0
                if login_ok and dat_ok:
                    logger.info(f"MT5 initial login OK: authorized & accounts.dat saved ({accounts_dat_path.stat().st_size} bytes)")
                else:
                    # æ˜Žç¡®å‘Šè­¦ï¼ˆä¸å†è°ŽæŠ¥æˆåŠŸï¼‰ï¼šGUI é¦–ç™»å¯èƒ½ä»éœ€äººå·¥ï¼Œä¾¿äºŽæŽ’æŸ¥/é‡è¯•
                    logger.warning(
                        f"MT5 initial login NOT confirmed within 90s "
                        f"(login_ok={login_ok}, dat_exists={accounts_dat_path.exists()}). "
                        f"GUI ç»ˆç«¯é¦–ç™»å¯èƒ½ä»éœ€äººå·¥ï¼ŒBridge ä¸å—å½±å“ã€‚account={request.mt5_login}@{request.mt5_server}"
                    )
            else:
                logger.warning(f"terminal64.exe not found in {mt5_client_dir}, skip initial login")
        except Exception as e:
            logger.warning(f"Failed to perform MT5 initial login: {e}")
        finally:
            if mt5_proc is not None and mt5_proc.poll() is None:
                try:
                    mt5_proc.terminate()
                    mt5_proc.wait(timeout=5)
                except Exception:
                    try:
                        mt5_proc.kill()
                        mt5_proc.wait(timeout=5)
                    except Exception:
                        pass
            if cfg_ini is not None and cfg_ini.exists():
                try:
                    cfg_ini.unlink()
                except OSError as exc:
                    raise RuntimeError("temporary MT5 login config cleanup failed") from exc
            mt5_password = None
            _cfg = None

        # ==================== 4. åˆ›å»ºæ¡Œé¢å¿«æ·æ–¹å¼ ====================
        try:
            desktop_path = Path("C:/Users/Administrator/Desktop")
            if not desktop_path.exists():
                logger.warning(f"Desktop path not found: {desktop_path}")
            else:
                # å¿«æ·æ–¹å¼åç§°ï¼šMT5 ç™»å½•è´¦å·+æœåŠ¡ç«¯å£
                shortcut_name = f"MT5 {request.mt5_login}+{request.service_port}.lnk"
                shortcut_path = desktop_path / shortcut_name

                # è½¬æ¢è·¯å¾„ä¸º Windows æ ¼å¼
                win_shortcut_path = str(shortcut_path).replace('/', '\\')
                win_target_path = new_mt5_path.replace('/', '\\')
                win_working_dir = str(mt5_client_dir).replace('/', '\\')

                # å¿«æ·æ–¹å¼ä»…ç”¨ /portableï¼šaccounts.dat å·²åœ¨ç¬¬3.5æ­¥å†™å…¥ï¼Œç»ˆç«¯æ®æ­¤è‡ªåŠ¨ç™»å½•ï¼Œ
                # æ— éœ€æŠŠæ˜Žæ–‡å¯†ç  baked è¿›å¿«æ·æ–¹å¼ Argumentsï¼ˆå®‰å…¨ + ä¸Ž GUI è‡ªåŠ¨ç™»å½•ä¸€è‡´ï¼‰ã€‚
                ps_script = f"""
$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut("{win_shortcut_path}")
$Shortcut.TargetPath = "{win_target_path}"
$Shortcut.Arguments = "/portable"
$Shortcut.WorkingDirectory = "{win_working_dir}"
$Shortcut.IconLocation = "{win_target_path}"
$Shortcut.Description = "MT5 Client - {request.mt5_login} on port {request.service_port}"
$Shortcut.Save()
"""
                result = subprocess.run(
                    ['powershell', '-Command', ps_script],
                    capture_output=True,
                    text=True,
                    timeout=10
                )
                
                if result.returncode == 0:
                    logger.info(f"Created desktop shortcut: {shortcut_path}")
                else:
                    logger.warning(f"Failed to create shortcut: {result.stderr}")
        except Exception as e:
            logger.warning(f"Failed to create desktop shortcut: {e}")

        # ==================== 5. æ·»åŠ  Windows é˜²ç«å¢™å…¥ç«™è§„åˆ™ ====================
        try:
            fw_rule_name = f"MT5Bridge-{request.service_port}"
            # å…ˆåˆ é™¤åŒåæ—§è§„åˆ™ï¼ˆé¿å…é‡å¤ï¼‰
            subprocess.run(
                ['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name={fw_rule_name}'],
                capture_output=True, text=True, timeout=10
            )
            result = subprocess.run(
                ['netsh', 'advfirewall', 'firewall', 'add', 'rule',
                 f'name={fw_rule_name}', 'dir=in', 'action=allow', 'protocol=TCP',
                 f'localport={request.service_port}'],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                logger.info(f"Firewall rule added: {fw_rule_name} (TCP {request.service_port} inbound)")
            else:
                logger.warning(f"Failed to add firewall rule: {result.stderr}")
        except Exception as e:
            logger.warning(f"Failed to add firewall rule: {e}")

        # ==================== 6. åˆ›å»º BootTrigger è®¡åˆ’ä»»åŠ¡ï¼ˆå¼€æœºè‡ªå¯ï¼‰ ====================
        try:
            task_name = f"Bridge-{request.service_name}"
            task_exe = str(deploy_dir / "venv" / "Scripts" / "python.exe")
            task_args = f"-m uvicorn main:app --host 0.0.0.0 --port {request.service_port}"
            task_dir = str(deploy_dir / "app")

            subprocess.run(['schtasks', '/delete', '/tn', task_name, '/f'],
                           capture_output=True, text=True, timeout=5)

            schtasks_cmd = [
                'schtasks', '/create',
                '/tn', task_name,
                '/tr', f'"{task_exe}" {task_args}',
                '/sc', 'onstart',
                '/ru', 'SYSTEM',
                '/rl', 'HIGHEST',
                '/f',
            ]
            result = subprocess.run(schtasks_cmd, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                logger.info(f"Created BootTrigger scheduled task: {task_name}")
            else:
                logger.warning(f"Failed to create scheduled task: {result.stderr}")
        except Exception as e:
            logger.warning(f"Failed to create scheduled task: {e}")

        return {
            "success": True,
            "service_name": request.service_name,
            "deploy_dir": str(deploy_dir),
            "mt5_client_dir": str(mt5_client_dir),
            "mt5_path": new_mt5_path,
            "service_port": request.service_port,
            "message": "MT5å®¢æˆ·ç«¯å’ŒBridgeå®žä¾‹éƒ¨ç½²æˆåŠŸ"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to deploy: {e}")
        # æ¸…ç†å¤±è´¥çš„éƒ¨ç½²
        try:
            if 'deploy_dir' in locals() and deploy_dir.exists():
                shutil.rmtree(deploy_dir)
            if 'mt5_client_dir' in locals() and mt5_client_dir.exists():
                shutil.rmtree(mt5_client_dir)
            # æ¸…ç†é˜²ç«å¢™è§„åˆ™
            subprocess.run(
                ['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name=MT5Bridge-{request.service_port}'],
                capture_output=True, text=True, timeout=10
            )
        except:
            pass
        raise HTTPException(status_code=500, detail=f"éƒ¨ç½²å¤±è´¥: {str(e)}")


@app.delete("/bridge/{service_name}", dependencies=[Depends(verify_api_key)])
def delete_bridge(service_name: str, mt5_client_port: int = None, mt5_login: str = None):
    """
    åˆ é™¤ Bridge å®žä¾‹å’Œ MT5 å®¢æˆ·ç«¯

    Args:
        service_name: æœåŠ¡åç§°
        mt5_client_port: MT5å®¢æˆ·ç«¯ç«¯å£å·ï¼ˆç”¨äºŽå®šä½å®¢æˆ·ç«¯ç›®å½•ï¼‰
        mt5_login: MT5ç™»å½•è´¦å·ï¼ˆç”¨äºŽåˆ é™¤æ¡Œé¢å¿«æ·æ–¹å¼ï¼‰

    Returns:
        åˆ é™¤ç»“æžœ
    """
    if not bool(config.get("allow_bridge_deploy", False)):
        raise HTTPException(status_code=409, detail="Dynamic bridge deletion is disabled on this host")
    import shutil

    service_name = _validate_service_name(service_name)
    try:
        deploy_dir = Path(f"D:/{service_name}")

        # 1. åœæ­¢ NSSM æœåŠ¡
        try:
            subprocess.run(['C:/nssm/nssm.exe', 'stop', service_name], capture_output=True, text=True, timeout=15)
            logger.info(f"Stopped service: {service_name}")
            time.sleep(2)
        except Exception as e:
            logger.warning(f"Failed to stop service: {e}")

        # 1.5 å¼ºåˆ¶æ€æŽ‰æ‰€æœ‰ä½¿ç”¨è¯¥éƒ¨ç½²ç›®å½•çš„è¿›ç¨‹ï¼ˆPython/uvicorn/nssmå­è¿›ç¨‹ï¼‰
        try:
            deploy_str = str(deploy_dir).replace('/', '\\')
            # æ–¹æ³•1: ç”¨ psutil æ‰«ææ‰€æœ‰è¿›ç¨‹
            for proc in psutil.process_iter(['pid', 'name', 'exe', 'cmdline', 'cwd']):
                try:
                    info = proc.info
                    cmdline = ' '.join(info.get('cmdline') or [])
                    exe = info.get('exe') or ''
                    cwd = info.get('cwd') or ''
                    if (service_name in cmdline or deploy_str.lower() in cmdline.lower()
                        or deploy_str.lower() in exe.lower()
                        or deploy_str.lower() in cwd.lower()):
                        proc.kill()
                        logger.info(f"Killed process: PID={proc.pid}, name={info.get('name')}")
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            # æ–¹æ³•2: ç”¨ taskkill æŒ‰æœåŠ¡ç«¯å£å·æ€ï¼ˆbridge æœåŠ¡çš„ uvicorn è¿›ç¨‹ï¼‰
            if mt5_client_port:
                try:
                    subprocess.run(
                        ['powershell', '-Command',
                         f'$p = Get-NetTCPConnection -LocalPort {mt5_client_port} -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess; if ($p) {{ Stop-Process -Id $p -Force }}'],
                        capture_output=True, text=True, timeout=10)
                except Exception:
                    pass
            time.sleep(3)
        except Exception as e:
            logger.warning(f"Failed to kill processes: {e}")

        # 2. åˆ é™¤æœåŠ¡
        try:
            result = subprocess.run(['C:/nssm/nssm.exe', 'remove', service_name, 'confirm'],
                                  capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                logger.info(f"Removed service: {service_name}")
            else:
                logger.warning(f"Failed to remove service: {result.stderr}")
        except Exception as e:
            logger.warning(f"Failed to remove service: {e}")

        # 3. åˆ é™¤ Bridge éƒ¨ç½²ç›®å½•ï¼ˆå¸¦é‡è¯• + å¼ºåˆ¶è¿›ç¨‹æ¸…ç†ï¼‰
        if deploy_dir.exists():
            for attempt in range(5):
                try:
                    shutil.rmtree(deploy_dir)
                    logger.info(f"Removed Bridge deployment directory: {deploy_dir}")
                    break
                except Exception as e:
                    logger.warning(f"rmtree attempt {attempt+1} failed: {e}")
                    # ç”¨ taskkill å¼ºåˆ¶æ€æŽ‰æ‰€æœ‰å¯èƒ½é”æ–‡ä»¶çš„è¿›ç¨‹
                    try:
                        # æŸ¥æ‰¾ä½¿ç”¨è¯¥ç›®å½•çš„å¥æŸ„
                        handle_result = subprocess.run(
                            ['powershell', '-Command',
                             f'Get-Process python* | Where-Object {{ $_.Path -and $_.Path -like "*{service_name}*" }} | Stop-Process -Force'],
                            capture_output=True, text=True, timeout=10)
                        # ä¹Ÿæ€ uvicorn
                        subprocess.run(
                            ['powershell', '-Command',
                             f'Get-Process | Where-Object {{ $_.MainWindowTitle -match "{service_name}" -or ($_.Path -and $_.Path -like "*{service_name}*") }} | Stop-Process -Force'],
                            capture_output=True, text=True, timeout=10)
                    except Exception:
                        pass
                    time.sleep(3 + attempt * 2)  # é€’å¢žç­‰å¾…

        # 4. åˆ é™¤ MT5 å®¢æˆ·ç«¯ç›®å½•ï¼ˆå¦‚æžœæä¾›äº†ç«¯å£å·ï¼‰
        if mt5_client_port:
            mt5_client_dir = Path(f"D:/MetaTrader 5-{mt5_client_port}")
            if mt5_client_dir.exists():
                # å…ˆæ€æŽ‰è¯¥ç›®å½•ä¸‹çš„æ‰€æœ‰è¿›ç¨‹ï¼ˆterminal64.exe + å­è¿›ç¨‹ï¼‰
                mt5_dir_str = str(mt5_client_dir).replace('/', '\\').lower()
                for proc in psutil.process_iter(['pid', 'name', 'exe', 'cmdline']):
                    try:
                        exe = (proc.info.get('exe') or '').lower()
                        cmdline = ' '.join(proc.info.get('cmdline') or []).lower()
                        if mt5_dir_str in exe or mt5_dir_str in cmdline:
                            proc.kill()
                            logger.info(f"Killed MT5 process: PID={proc.pid}, exe={exe}")
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue

            # ä¹Ÿæ€æŽ‰ä½¿ç”¨è¯¥ mt5_login çš„ terminal64.exeï¼ˆå¯èƒ½ä»Žå…¶ä»–è·¯å¾„å¯åŠ¨ï¼‰
            if mt5_login:
                for proc in psutil.process_iter(['pid', 'name', 'exe', 'cmdline']):
                    try:
                        if (proc.info.get('name') or '').lower() != 'terminal64.exe':
                            continue
                        cmdline = ' '.join(proc.info.get('cmdline') or [])
                        exe_path = proc.info.get('exe') or ''
                        # æ£€æŸ¥è¿›ç¨‹çš„ common.ini æ˜¯å¦åŒ…å«è¯¥ login
                        proc_dir = Path(exe_path).parent if exe_path else None
                        if proc_dir:
                            common_ini = proc_dir / "Config" / "common.ini"
                            if common_ini.exists():
                                try:
                                    raw = common_ini.read_bytes()
                                    text = raw.decode('utf-16-le', errors='ignore')
                                    if f'Login={mt5_login}' in text:
                                        proc.kill()
                                        logger.info(f"Killed MT5 terminal (login={mt5_login}): PID={proc.pid}, exe={exe_path}")
                                except Exception:
                                    pass
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
            time.sleep(3)  # ç­‰è¿›ç¨‹å®Œå…¨é€€å‡º

            if mt5_client_dir.exists():
                # åˆ é™¤ MT5 å®¢æˆ·ç«¯ç›®å½•
                import shutil as _shutil
                _shutil.rmtree(mt5_client_dir, ignore_errors=True)
                if mt5_client_dir.exists():
                    # äºŒæ¬¡å°è¯•
                    time.sleep(2)
                    _shutil.rmtree(mt5_client_dir, ignore_errors=True)
                logger.info(f"Removed MT5 client directory: {mt5_client_dir}")

        # 5. åˆ é™¤æ¡Œé¢å¿«æ·æ–¹å¼ï¼ˆå¦‚æžœæä¾›äº†ç™»å½•è´¦å·å’Œç«¯å£å·ï¼‰
        if mt5_login and mt5_client_port:
            try:
                desktop_path = Path("C:/Users/Administrator/Desktop")
                shortcut_name = f"MT5 {mt5_login}+{mt5_client_port}.lnk"
                shortcut_path = desktop_path / shortcut_name

                if shortcut_path.exists():
                    shortcut_path.unlink()
                    logger.info(f"Removed desktop shortcut: {shortcut_path}")
            except Exception as e:
                logger.warning(f"Failed to remove desktop shortcut: {e}")

        # 6. åˆ é™¤ Windows é˜²ç«å¢™å…¥ç«™è§„åˆ™
        if mt5_client_port:
            try:
                fw_rule_name = f"MT5Bridge-{mt5_client_port}"
                result = subprocess.run(
                    ['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name={fw_rule_name}'],
                    capture_output=True, text=True, timeout=10
                )
                if result.returncode == 0:
                    logger.info(f"Firewall rule removed: {fw_rule_name}")
                else:
                    logger.warning(f"Failed to remove firewall rule: {result.stderr}")
            except Exception as e:
                logger.warning(f"Failed to remove firewall rule: {e}")

        # 7. åˆ é™¤ BootTrigger è®¡åˆ’ä»»åŠ¡
        try:
            task_name = f"Bridge-{service_name}"
            result = subprocess.run(['schtasks', '/delete', '/tn', task_name, '/f'],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                logger.info(f"Removed scheduled task: {task_name}")
        except Exception as e:
            logger.warning(f"Failed to remove scheduled task: {e}")

        return {
            "success": True,
            "service_name": service_name,
            "message": "Bridgeå®žä¾‹å’ŒMT5å®¢æˆ·ç«¯åˆ é™¤æˆåŠŸ"
        }

    except Exception as e:
        logger.error(f"Failed to delete: {e}")
        raise HTTPException(status_code=500, detail=f"åˆ é™¤å¤±è´¥: {str(e)}")


# ====================== åŽå°ç›‘æŽ§ä»»åŠ¡ ======================
async def monitoring_task():
    """åŽå°å¥åº·ç›‘æŽ§ä»»åŠ¡"""
    logger.info("Health monitoring task started")
    while True:
        try:
            if not monitoring_config["enabled"]:
                await asyncio.sleep(60)
                continue

            instances = load_instances()
            # Run in thread pool â€” check_instance_health calls psutil.Process.cpu_percent(interval=1)
            # which is a SYNC BLOCKING call that sleeps for 1s. With N instances this used to block
            # the asyncio event loop for N seconds per cycle, freezing /health and other HTTP endpoints.
            # run_in_executor offloads to the default ThreadPoolExecutor so the loop stays responsive.
            _loop = asyncio.get_event_loop()
            for name, cfg in instances.items():
                if not controller.is_instance_running(cfg["path"]):
                    continue

                health_status = await _loop.run_in_executor(
                    None, health_monitor.check_instance_health, name, cfg
                )

                # æ£€æµ‹å¡é¡¿
                if health_status["is_frozen"]:
                    logger.warning(f"Instance {name} is frozen!")
                    await backend_client.send_alert(
                        title=f"MT5 Instance Frozen: {cfg['name']}",
                        message=f"Instance {cfg['name']} appears to be frozen.\n"
                                f"CPU: {health_status['details'].get('cpu_percent', 0):.1f}%\n"
                                f"Memory: {health_status['details'].get('memory_percent', 0):.1f}%",
                        severity="Error"
                    )

                # æ£€æµ‹é«˜ CPU
                if health_status["cpu_high"]:
                    logger.warning(f"Instance {name} has high CPU usage!")
                    await backend_client.send_alert(
                        title=f"MT5 High CPU: {cfg['name']}",
                        message=f"Instance {cfg['name']} CPU usage is {health_status['details']['cpu_percent']:.1f}%",
                        severity="Warning"
                    )

                # æ£€æµ‹é«˜å†…å­˜
                if health_status["memory_high"]:
                    logger.warning(f"Instance {name} has high memory usage!")
                    await backend_client.send_alert(
                        title=f"MT5 High Memory: {cfg['name']}",
                        message=f"Instance {cfg['name']} memory usage is {health_status['details']['memory_percent']:.1f}%",
                        severity="Warning"
                    )

            await asyncio.sleep(monitoring_config["check_interval"])
        except Exception as e:
            logger.error(f"Error in monitoring task: {e}")
            await asyncio.sleep(60)

# ====================== å¯åŠ¨è¿›åº¦çŠ¶æ€æœº (2026-07-09) ======================
# è§‚æµ‹æ¯ä¸ªæ¡¥çš„å¼€æœºç›¸ä½, è¡¥è¶³ /health åªæœ‰ç»ˆæ€(mt5:true/false)ã€çœ‹ä¸åˆ°å¯åŠ¨è¿‡ç¨‹çš„ç¼ºå£ã€‚
# ç›¸ä½: stopped(ç«¯å£æœªèµ·) â†’ starting(ç«¯å£èµ·ä½†/healthæœªç­”) â†’ attaching(æ¡¥èµ·ä½†MT5æœªæŒ‚è½½)
#      â†’ healthy(mt5:true)ã€‚attaching è¶…æ—¶=å¡ä½(æŽˆæƒå¤±è´¥/IPCåƒµæ­»/ç™»å½•æœªå®Œæˆ), æ˜¾å¼äº®çº¢ã€‚
_BOOT_TRACK = {}
_BOOT_STUCK_S = 120  # attaching è¶…è¿‡æ­¤ç§’æ•°åˆ¤å®šå¡ä½
_BOOT_LAST_REFRESH = 0.0
_BOOT_TASK = None  # å¼ºå¼•ç”¨å¿…é¡»ç•™ç€: asyncio åªå¼±å¼•ç”¨ task, è¢« GC å³æ— å£°æ­»äº¡(0709 å®žæµ‹å†»ç»“30minåŽ)


async def _probe_bridge_health(port):
    if not port:
        return False, False
    try:
        async with httpx.AsyncClient(timeout=2.0) as c:
            r = await c.get(f"http://127.0.0.1:{port}/health")
            if r.status_code == 200:
                return True, bool((r.json() or {}).get("mt5"))
    except Exception:
        pass
    return False, False


async def _refresh_boot_track():
    global _BOOT_LAST_REFRESH
    now = time.time()
    try:
        bridges = _query_bridge_services_status()
    except Exception:
        bridges = []
    for b in bridges:
        svc = b["service"]
        port = BRIDGE_SERVICE_PORTS.get(svc)
        tcp_alive = b["state"] in ("running", "paused")
        reachable, mt5_attached = (False, False)
        if tcp_alive:
            reachable, mt5_attached = await _probe_bridge_health(port)
        if not tcp_alive:
            phase = "stopped"
        elif not reachable:
            phase = "starting"
        elif not mt5_attached:
            phase = "attaching"
        else:
            phase = "healthy"
        prev = _BOOT_TRACK.get(svc)
        since = prev["since"] if (prev and prev.get("phase") == phase) else now
        elapsed = int(now - since)
        _BOOT_TRACK[svc] = {
            "service": svc, "port": port, "pid": b.get("pid"),
            "phase": phase, "since": since, "elapsed": elapsed,
            "mt5": mt5_attached, "reachable": reachable,
            "stuck": (phase == "attaching" and elapsed >= _BOOT_STUCK_S),
        }
    _BOOT_LAST_REFRESH = time.time()


async def _boot_track_loop():
    await asyncio.sleep(3)
    while True:
        try:
            await _refresh_boot_track()
        except Exception as e:
            logger.debug(f"[BootTrack] refresh failed: {e}")
        await asyncio.sleep(5)


def _boot_summary():
    items = list(_BOOT_TRACK.values())
    total = len(items) or len(BRIDGE_SERVICES)
    healthy = sum(1 for i in items if i["phase"] == "healthy")
    return {
        "timestamp": int(time.time()),
        "uptime_seconds": int(time.time() - AGENT_START_TS),
        "progress_pct": round(100.0 * healthy / total, 1) if total else 0,
        "summary": {
            "total": total, "healthy": healthy,
            "attaching": sum(1 for i in items if i["phase"] == "attaching"),
            "starting": sum(1 for i in items if i["phase"] == "starting"),
            "stopped": sum(1 for i in items if i["phase"] == "stopped"),
            "stuck": sum(1 for i in items if i.get("stuck")),
        },
        "stuck_services": [i["service"] for i in items if i.get("stuck")],
        "bridges": sorted(items, key=lambda x: x.get("port") or 0),
    }


def _ensure_boot_task():
    """(é‡)æ‹‰èµ· boot è½¨è¿¹å¾ªçŽ¯: è¦†ç›–æ²¡èµ·è¿‡/æ­»äº¡(å¼‚å¸¸/GC/å–æ¶ˆ)/å¡æ­»(>60sæ²¡åˆ·)ä¸‰ç§æƒ…å†µã€‚"""
    global _BOOT_TASK
    if _BOOT_TASK is not None and not _BOOT_TASK.done():
        if _BOOT_LAST_REFRESH and (time.time() - _BOOT_LAST_REFRESH) > 60:
            _BOOT_TASK.cancel()
            logger.warning("[BootTrack] loop wedged (no refresh >60s) â€” recycling")
        else:
            return
    elif _BOOT_TASK is not None:
        try:
            exc = _BOOT_TASK.exception()
            logger.error(f"[BootTrack] loop task died: {exc!r} â€” restarting")
        except asyncio.CancelledError:
            logger.error("[BootTrack] loop task was cancelled â€” restarting")
    _BOOT_TASK = asyncio.get_event_loop().create_task(_boot_track_loop())


@app.get("/boot-status")
async def boot_status():
    """å¼€æœºè¿›åº¦å¿«ç…§(æ— éœ€API key, ä¾› admin é¢æ¿/æœ¬åœ°dashboard/å¥åº·æ£€æŸ¥è½®è¯¢)ã€‚"""
    _ensure_boot_task()
    out = _boot_summary()
    out["refresh_age_s"] = int(time.time() - _BOOT_LAST_REFRESH) if _BOOT_LAST_REFRESH else None
    return out


_DASH_HTML = """<!doctype html><html><head><meta charset=utf-8>
<title>MT5 Agent å¯åŠ¨è¿›åº¦</title><meta name=viewport content="width=device-width,initial-scale=1">
<style>body{background:#0b0e14;color:#e5e7eb;font:13px/1.5 -apple-system,Segoe UI,sans-serif;margin:0;padding:16px}
h1{font-size:15px;margin:0 0 4px}.sub{color:#6b7280;font-size:11px;margin-bottom:12px}
.bar{height:8px;background:#1f2733;border-radius:4px;overflow:hidden;margin:8px 0 16px}
.bar>i{display:block;height:100%;background:#22c55e;transition:width .4s}
table{width:100%;border-collapse:collapse}td,th{padding:6px 8px;text-align:left;border-bottom:1px solid #1a2029}
th{color:#6b7280;font-weight:500;font-size:11px}.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.b{padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600}
.healthy{background:#0d2b1a;color:#22c55e}.attaching{background:#2b230d;color:#f0b90b}
.starting{background:#0d1f2b;color:#38bdf8}.stopped{background:#2b0d0d;color:#ef4444}.stuck{background:#3b0d0d;color:#fca5a5;animation:pulse 1s infinite}
@keyframes pulse{50%{opacity:.5}}.mono{font-family:ui-monospace,monospace;color:#9ca3af}</style></head>
<body><h1>MT5 Agent å¯åŠ¨è¿›åº¦</h1><div class=sub id=sub>åŠ è½½ä¸­...</div>
<div class=bar><i id=barfill style=width:0%></i></div>
<table><thead><tr><th>æ¡¥</th><th>ç«¯å£</th><th>ç›¸ä½</th><th>MT5</th><th>åœç•™</th><th>PID</th></tr></thead><tbody id=rows></tbody></table>
<script>
const C={healthy:'#22c55e',attaching:'#f0b90b',starting:'#38bdf8',stopped:'#ef4444'};
const L={healthy:'å¥åº·',attaching:'æŒ‚è½½ä¸­',starting:'å¯åŠ¨ä¸­',stopped:'å·²åœæ­¢'};
async function tick(){try{const d=await(await fetch('/boot-status')).json();
document.getElementById('barfill').style.width=d.progress_pct+'%';
const S=d.summary;document.getElementById('sub').textContent=
`è¿›åº¦ ${d.progress_pct}% Â· å¥åº· ${S.healthy}/${S.total}`+(S.stuck?` Â· âš å¡ä½ ${S.stuck}`:'')+` Â· Agentè¿è¡Œ ${Math.floor(d.uptime_seconds/60)}åˆ†`;
document.getElementById('rows').innerHTML=d.bridges.map(b=>{const cls=b.stuck?'stuck':b.phase;
const lab=b.stuck?'å¡ä½!':L[b.phase];const col=C[b.phase]||'#6b7280';
return `<tr><td><span class=dot style=background:${col}></span>${b.service.replace('hustle-mt5-','')}</td>
<td class=mono>:${b.port||'-'}</td><td><span class="b ${cls}">${lab}</span></td>
<td>${b.mt5?'<span style=color:#22c55e>âœ“å·²æŒ‚è½½</span>':'<span style=color:#6b7280>â€”</span>'}</td>
<td class=mono>${b.elapsed}s</td><td class=mono>${b.pid||'-'}</td></tr>`}).join('')}
catch(e){document.getElementById('sub').textContent='è¿žæŽ¥ä»£ç†å¤±è´¥: '+e}}
tick();setInterval(tick,3000);
</script></body></html>"""


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    """æœ¬åœ°å¼€æœºè¿›åº¦çœ‹æ¿(RDPåˆ°æœåŠ¡å™¨æ—¶æµè§ˆå™¨ç›´å¼€ http://localhost:8765/dashboard)ã€‚"""
    return HTMLResponse(_DASH_HTML)


@app.on_event("startup")
async def startup_event():
    """å¯åŠ¨æ—¶æ‰§è¡Œ"""
    logger.info("=" * 60)
    logger.info("MT5 Windows Agent V3 Starting...")
    logger.info(f"Listen: http://{agent_config['host']}:{agent_config['port']}")
    logger.info(f"API Docs: http://{agent_config['host']}:{agent_config['port']}/docs")
    logger.info(f"Monitoring: {'Enabled' if monitoring_config['enabled'] else 'Disabled'}")
    logger.info(f"Backend Integration: {'Enabled' if backend_config['enabled'] else 'Disabled'}")
    logger.info("=" * 60)

    # å¯åŠ¨åŽå°ç›‘æŽ§ä»»åŠ¡
    asyncio.create_task(monitoring_task())
    # å¯åŠ¨è¿›åº¦çŠ¶æ€æœºåˆ·æ–°(2026-07-09); _ensure_boot_task æŒå¼ºå¼•ç”¨+è‡ªæ„ˆ
    _ensure_boot_task()

    # å…ˆè‡ªåŠ¨å¯åŠ¨æ‰€æœ‰ MT5 å®¢æˆ·ç«¯ï¼Œå†å¯åŠ¨ Bridge æœåŠ¡
    if config.get("auto_start_enabled", True):
        asyncio.create_task(_auto_start_mt5_then_bridges())
    else:
        logger.info("[AutoStartMT5] Disabled; supervisor owns process recovery")


async def _auto_start_mt5_then_bridges():
    """å¼€æœºåŽè‡ªåŠ¨å¯åŠ¨æ‰€æœ‰ MT5 å®¢æˆ·ç«¯ï¼ˆä»Žæ•°æ®åº“åŠ è½½é…ç½®ï¼‰ï¼Œç„¶åŽå¯åŠ¨ Bridge æœåŠ¡"""
    await asyncio.sleep(5)

    logger.info("[AutoStartMT5] Loading instances from database...")
    instances = load_instances()
    if not instances:
        logger.warning("[AutoStartMT5] No instances found, skipping MT5 auto-start")
        await _auto_start_bridges()
        return

    started = 0
    skipped = 0
    failed = 0

    for name, cfg in instances.items():
        mt5_path = cfg.get("path", "")
        account = cfg.get("account", "")

        try:
            _assert_start_allowed(
                name, cfg.get("name"), cfg.get("bridge_service"), login=account
            )
        except HTTPException:
            skipped += 1
            logger.info(f"[AutoStartMT5] {name} fenced by start policy")
            continue

        if MT5Controller.is_instance_running(mt5_path, account):
            logger.info(f"[AutoStartMT5] {cfg.get('name', name)} (account: {account}) already running, skip")
            skipped += 1
            continue

        logger.info(f"[AutoStartMT5] Starting {cfg.get('name', name)} (account: {account})...")
        try:
            success = MT5Controller.start_instance(cfg, wait_seconds=8)
            if success:
                started += 1
                logger.info(f"[AutoStartMT5] {cfg.get('name', name)} started successfully")
            else:
                failed += 1
                logger.error(f"[AutoStartMT5] {cfg.get('name', name)} failed to start")
        except Exception as e:
            failed += 1
            logger.error(f"[AutoStartMT5] {cfg.get('name', name)} error: {e}")

        await asyncio.sleep(3)

    logger.info(f"[AutoStartMT5] Done: started={started}, skipped={skipped}, failed={failed}")

    # MT5 å®¢æˆ·ç«¯å¯åŠ¨å®ŒæˆåŽï¼Œç­‰å¾…ä¸€æ®µæ—¶é—´è®©å®ƒä»¬å®Œæˆç™»å½•ï¼Œå†å¯åŠ¨ Bridge
    if started > 0:
        logger.info("[AutoStartMT5] Waiting 20s for MT5 clients to finish login before starting bridges...")
        await asyncio.sleep(20)

    await _auto_start_bridges()


async def _auto_start_bridges():
    """å¼€æœºåŽè‡ªåŠ¨å¯åŠ¨æ‰€æœ‰å·²éƒ¨ç½²çš„ Bridge æœåŠ¡ï¼ˆåœ¨ç”¨æˆ·ä¼šè¯ä¸­ï¼‰"""
    import asyncio, socket

    # ç­‰å¾… 30sï¼Œè®© MT5 ç»ˆç«¯è¿›ç¨‹æœ‰æ—¶é—´å…ˆå¯åŠ¨
    await asyncio.sleep(30)

    bridge_base = Path("D:/")
    started = []

    for svc_dir in sorted(bridge_base.glob("hustle-mt5-*")):
        svc = svc_dir.name
        env_file = svc_dir / ".env"
        python_exe = svc_dir / "venv" / "Scripts" / "python.exe"
        app_dir = svc_dir / "app"

        if not env_file.exists() or not python_exe.exists() or not app_dir.exists():
            continue

        # è¯»å–ç«¯å£
        port = None
        try:
            with open(env_file, encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("SERVICE_PORT="):
                        port = int(line.strip().split("=", 1)[1])
                        break
        except Exception:
            continue

        if not port:
            continue

        # æ£€æŸ¥ç«¯å£æ˜¯å¦å·²ç›‘å¬
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                logger.info(f"[AutoStart] {svc}:{port} already running")
                continue
        except Exception:
            pass  # æœªç›‘å¬ï¼Œéœ€è¦å¯åŠ¨

        # åŠ è½½ .env
        env = dict(os.environ)
        try:
            with open(env_file, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        k, v = line.split("=", 1)
                        env[k.strip()] = v.strip()
        except Exception as e:
            logger.warning(f"[AutoStart] {svc}: .env read error: {e}")
            continue

        try:
            _assert_start_allowed(
                svc, env.get("INSTANCE_NAME"), port=port, login=env.get("MT5_LOGIN")
            )
        except HTTPException:
            logger.info(f"[AutoStart] {svc}:{port} fenced by start policy")
            continue

        env["PYTHONUNBUFFERED"] = "1"

        # å¯åŠ¨ Bridge è¿›ç¨‹
        try:
            log_out = open(svc_dir / "logs" / "stdout.log", "w")
            log_err = open(svc_dir / "logs" / "stderr.log", "w")
            proc = subprocess.Popen(
                [str(python_exe), "-m", "uvicorn", "main:app",
                 "--host", "0.0.0.0", "--port", str(port)],
                cwd=str(app_dir),
                env=env,
                stdout=log_out,
                stderr=log_err,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            log_out.close()
            log_err.close()
            started.append(f"{svc}:{port} (PID={proc.pid})")
            logger.info(f"[AutoStart] Started {svc} on port {port}, PID={proc.pid}")
        except Exception as e:
            logger.error(f"[AutoStart] Failed to start {svc}: {e}")

        await asyncio.sleep(2)  # é—´éš”å¯åŠ¨ï¼Œé¿å…åŒæ—¶äº‰ç”¨ MT5 API

    if started:
        logger.info(f"[AutoStart] Started {len(started)} bridge(s): {', '.join(started)}")
    else:
        logger.info("[AutoStart] No bridges needed starting")

# ====================== ä¸»ç¨‹åºå…¥å£ ======================
if __name__ == "__main__":
    uvicorn.run(
        app,
        host=agent_config["host"],
        port=agent_config["port"],
        log_level="info"
    )
