# D:\QHCELL\cell.py — QH 区域自治 Cell v2(暖池秒供: MT5 + MT4 | 实测路由指标 | 本地看门狗)
# MT5 槽位: 写 .env → 起桥(桥进程合并式 initialize 自登录) → 等 /health mt5:true。
# MT4 槽位: 写 MT4 原生启动配置 start.ini(裸键值, 作命令行参数; ⚠不是 MT5 的 /config 格式)
#           → 起终端(/portable, 自登录) + 起文件桥 Agent(D:\MT4LAB\agent) → 等 agent /health
#           → 核验 /mt5/account/info login 匹配(EA 状态文件按槽位清洗, 防陈旧状态假阳性)。
# 释放 = 杀进程 + 抹凭证(.env / start.ini)+ 清 EA 状态 → 槽位回暖。
# 自治: 看门狗 30s 巡检, 3 连挂+180s 冷却本地自愈; 启动收养(活着 adopt / 死了按留存凭证 revive)。
# 会话: 必须跑在交互会话(MT4/MT5 终端 GUI 隔离铁律), 由 QHCELL-Agent 交互计划任务拉起。
# MT5 uses one child process as the sole native read/write IPC owner.
import hashlib, json, os, shutil, subprocess, threading, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel

CELL_NAME = "tokyo-bridge-1"
# Keep the Cell health gate aligned with the bridge release being supervised.
# Cell is launched by the independent QHCELL-Agent scheduled task and does
# not inherit each bridge instance's .env, so the release gate is explicit.
# The deployment rollback restores this file together with the bridge code.
MT5_BRIDGE_BUILD_ID = "mt5-admission-snapshot-capability-20260831.88"
BASE = r"D:\QHCELL"
EXECUTION_ROOT = os.path.join(BASE, "execution")
VENV_PY = r"D:\QHMT5\runtime\releases\v1\venv-ic\Scripts\python.exe"
MT4_AGENT_DIR = r"D:\MT4LAB\agent"
MT4_AGENT_PY = r"D:\MT4LAB\agent\venv\Scripts\python.exe"
SLOTS_FILE = os.path.join(BASE, "slots.json")
LOG_FILE = os.path.join(BASE, "logs", "cell.log")
API_KEY = ""
BRIDGE_HOST = os.getenv('BRIDGE_HOST', '172.31.36.241').strip() or '172.31.36.241'
try:
    for _ln in open(os.path.join(BASE, "cell.env"), encoding="utf-8"):
        if _ln.startswith("API_KEY="): API_KEY = _ln.split("=", 1)[1].strip()
except Exception: pass

DEFAULT_SLOTS = [
    {"slot": "s1", "family": "ic",         "platform": "MT5", "port": 8061, "state": "warm", "alloc": None, "pid": None},
    {"slot": "s2", "family": "ic",         "platform": "MT5", "port": 8062, "state": "warm", "alloc": None, "pid": None},
    {"slot": "s3", "family": "exness",     "platform": "MT5", "port": 8063, "state": "warm", "alloc": None, "pid": None},
    {"slot": "s4", "family": "exness",     "platform": "MT5", "port": 8064, "state": "warm", "alloc": None, "pid": None},
    {"slot": "m1", "family": "mt4-ic",     "platform": "MT4", "port": 8065, "state": "warm", "alloc": None, "pid": None},
    {"slot": "m2", "family": "mt4-exness", "platform": "MT4", "port": 8066, "state": "warm", "alloc": None, "pid": None},
    {"slot": "m3", "family": "mt4-ic",     "platform": "MT4", "port": 8067, "state": "warm", "alloc": None, "pid": None},
    {"slot": "m4", "family": "mt4-exness", "platform": "MT4", "port": 8068, "state": "warm", "alloc": None, "pid": None},
]

# Authoritative QH topology: eight active accounts in total.  The two MT4LAB
# accounts on 8041/8042 are supervised outside this Cell; this controller owns
# the remaining six active accounts and two unallocated MT5 warm templates.
FORMAL_CELL_ALLOCATIONS = {
    "s1": {"port": 8061, "family": "ic", "platform": "MT5", "login": "52940784",
           "server": "ICMarketsSC-Demo", "user": "hedge_pro", "role": "main"},
    "s3": {"port": 8063, "family": "exness", "platform": "MT5", "login": "277809090",
           "server": "Exness-MT5Trial5", "user": "hedge_pro", "role": "hedge"},
    "m1": {"port": 8065, "family": "mt4-ic", "platform": "MT4", "login": "31387661",
           "server": "ICMarketsSC-Demo03", "user": "jj456", "role": "main"},
    "m2": {"port": 8066, "family": "mt4-exness", "platform": "MT4", "login": "95301641",
           "server": "Exness-Trial", "user": "jj456", "role": "hedge"},
    "m3": {"port": 8067, "family": "mt4-ic", "platform": "MT4", "login": "31387662",
           "server": "ICMarketsSC-Demo03", "user": "lei789", "role": "main"},
    "m4": {"port": 8068, "family": "mt4-exness", "platform": "MT4", "login": "95301642",
           "server": "Exness-Trial", "user": "lei789", "role": "hedge"},
}
EXTERNAL_FORMAL_ALLOCATIONS = (
    {"slot": "lab-ic", "port": 8041, "platform": "MT4", "login": "31387608",
     "server": "ICMarketsSC-Demo03", "user": "no123", "role": "main"},
    {"slot": "lab-exness", "port": 8042, "platform": "MT4", "login": "95297401",
     "server": "Exness-Trial", "user": "no123", "role": "hedge"},
)
WARM_SPARE_SLOTS = {"s2": 8062, "s4": 8064}
PERMANENTLY_REJECTED_LOGINS = {"15016910": 8021, "2325036": 8886}
PERMANENTLY_ISOLATED_PORTS = frozenset(PERMANENTLY_REJECTED_LOGINS.values())
PROTECTED_OUT_OF_SCOPE_PORTS = frozenset((8001, 8888))
NO_LISTENER_PORTS = frozenset(WARM_SPARE_SLOTS.values()) | PERMANENTLY_ISOLATED_PORTS
ISOLATION_STATUS_CACHE_TTL_SECONDS = 5
ISOLATION_STATUS_CACHE = {"at": 0.0, "listeners": set(), "error": None}
ISOLATION_STATUS_LOCK = threading.Lock()
LOCK = threading.Lock()

def log(m):
    line = "%s %s" % (time.strftime("%m-%d %H:%M:%S"), m)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f: f.write(line + "\n")
    except Exception: pass

def load_slots():
    try:
        with open(SLOTS_FILE, encoding="utf-8") as f: slots = json.load(f)
    except Exception:
        return [dict(s) for s in DEFAULT_SLOTS]
    if not isinstance(slots, list) or any(not isinstance(s, dict) for s in slots):
        return []
    # 迁移: 补默认字段/新增槽位(MT4 槽位在 v2 加入)
    have = {s["slot"] for s in slots}
    for d in DEFAULT_SLOTS:
        if d["slot"] not in have: slots.append(dict(d))
    for s in slots:
        s.setdefault("platform", "MT5"); s.setdefault("pid", None)
    return slots

def save_slots(slots):
    tmp = SLOTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(slots, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SLOTS_FILE)

SLOTS = load_slots()


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def topology_errors(slots=None):
    """Return non-secret fail-closed reasons for any fixed-topology drift."""
    slots = SLOTS if slots is None else slots
    errors = []
    expected_shapes = {entry["slot"]: entry for entry in DEFAULT_SLOTS}
    by_slot = {}
    for slot in slots:
        name = str(slot.get("slot") or "")
        if not name or name in by_slot:
            errors.append("slot_name_missing_or_duplicated")
            continue
        by_slot[name] = slot
    if len(slots) != len(DEFAULT_SLOTS) or set(by_slot) != set(expected_shapes):
        errors.append("physical_slot_set_mismatch")

    for name, expected in expected_shapes.items():
        actual = by_slot.get(name)
        if actual is None:
            continue
        if (str(actual.get("family")) != expected["family"] or
                str(actual.get("platform")) != expected["platform"] or
                _safe_int(actual.get("port")) != expected["port"]):
            errors.append("physical_slot_mismatch:%s" % name)

    for name, expected in FORMAL_CELL_ALLOCATIONS.items():
        actual = by_slot.get(name)
        if actual is None:
            continue
        alloc = actual.get("alloc") or {}
        if actual.get("state") != "allocated":
            errors.append("formal_slot_not_allocated:%s" % name)
            continue
        if (str(alloc.get("login")) != expected["login"] or
                str(alloc.get("server") or "").lower() != expected["server"].lower() or
                str(alloc.get("user")) != expected["user"] or
                str(alloc.get("role")) != expected["role"]):
            errors.append("formal_identity_mismatch:%s" % name)

    for name, port in WARM_SPARE_SLOTS.items():
        actual = by_slot.get(name)
        if actual is None:
            continue
        if (_safe_int(actual.get("port")) != port or actual.get("state") != "warm" or
                actual.get("alloc") is not None or actual.get("pid") is not None):
            errors.append("warm_spare_not_empty:%s" % name)

    managed_ports = {_safe_int(slot.get("port")) for slot in slots}
    if managed_ports & (PERMANENTLY_ISOLATED_PORTS | PROTECTED_OUT_OF_SCOPE_PORTS):
        errors.append("out_of_scope_port_managed")
    managed_logins = {
        str((slot.get("alloc") or {}).get("login") or "") for slot in slots
    }
    if managed_logins & set(PERMANENTLY_REJECTED_LOGINS):
        errors.append("permanently_rejected_login_managed")
    return sorted(set(errors))


def local_isolation_status(force=False):
    """Read the Windows listen table without opening a connection to a bridge."""
    with ISOLATION_STATUS_LOCK:
        now = time.monotonic()
        if (not force and now - ISOLATION_STATUS_CACHE["at"] <
                ISOLATION_STATUS_CACHE_TTL_SECONDS):
            return set(ISOLATION_STATUS_CACHE["listeners"]), ISOLATION_STATUS_CACHE["error"]
        ports_csv = ",".join(str(port) for port in sorted(NO_LISTENER_PORTS))
        script = (
            "$ErrorActionPreference='Stop';$wanted=@(%s);"
            "$found=@(Get-NetTCPConnection -State Listen -ErrorAction Stop | "
            "Where-Object { $wanted -contains [int]$_.LocalPort } | "
            "ForEach-Object { [int]$_.LocalPort } | Sort-Object -Unique);"
            "[Console]::Write(($found -join ','))"
        ) % ports_csv
        listeners, error = set(), None
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=10)
            if result.returncode != 0:
                error = "listener_inspection_failed"
            else:
                output = (result.stdout or "").strip()
                if output:
                    listeners = {int(value) for value in output.split(",") if value.strip()}
                    if not listeners <= NO_LISTENER_PORTS:
                        listeners, error = set(), "listener_inspection_invalid"
        except Exception:
            listeners, error = set(), "listener_inspection_failed"
        ISOLATION_STATUS_CACHE.update(
            {"at": now, "listeners": set(listeners), "error": error})
        return listeners, error


def supervision_gate_errors():
    errors = list(topology_errors(SLOTS))
    listeners, inspection_error = local_isolation_status(force=True)
    if listeners:
        errors.append("unexpected_isolated_listener:%s" % ",".join(
            str(port) for port in sorted(listeners)))
    if inspection_error:
        errors.append(inspection_error)
    return errors


def assert_start_authorized(s):
    """Allow starts only for the six pinned Cell accounts."""
    name = str(s.get("slot") or "")
    expected = FORMAL_CELL_ALLOCATIONS.get(name)
    alloc = s.get("alloc") or {}
    if expected is None:
        raise RuntimeError("slot is not authorized to start")
    if (s.get("state") != "allocated" or
            _safe_int(s.get("port")) != expected["port"] or
            str(s.get("platform")) != expected["platform"] or
            str(alloc.get("login")) != expected["login"] or
            str(alloc.get("server") or "").lower() != expected["server"].lower() or
            str(alloc.get("user")) != expected["user"] or
            str(alloc.get("role")) != expected["role"]):
        raise RuntimeError("slot identity is not authorized to start")


def assert_managed_process_scope(s):
    expected = next(
        (entry for entry in DEFAULT_SLOTS if entry["slot"] == s.get("slot")), None)
    if expected is None:
        raise RuntimeError("unknown slot process scope")
    port = _safe_int(s.get("port"))
    if (port != expected["port"] or str(s.get("platform")) != expected["platform"] or
            port in PERMANENTLY_ISOLATED_PORTS or port in PROTECTED_OUT_OF_SCOPE_PORTS):
        raise RuntimeError("slot process scope mismatch")

def slot_base(s): return os.path.join(BASE, "pool", s["slot"])
def slot_dirs(s):
    base = slot_base(s)
    return os.path.join(base, "inst"), os.path.join(base, "terminal", "terminal64.exe")

def pick_family(server, platform):
    sv = (server or "").lower()
    pre = "mt4-" if platform == "MT4" else ""
    if sv.startswith("icmarkets"): return pre + "ic"
    if sv.startswith("exness"): return pre + "exness"
    return ""

def http_get(port, path, timeout=5):
    t0 = time.time()
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                 headers={"X-Api-Key": API_KEY})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode()), int((time.time() - t0) * 1000)

def http_health(port, timeout=5):
    """返回 (mt5_connected, rtt_ms, trade_allowed)。trade_allowed: True/False/None
       (None=桥/agent 未报该字段, 如旧 MT4 agent)。用于部署时校验 AutoTrading 是否开启。"""
    try:
        j, rtt = http_get(port, "/health", timeout)
        if j.get("service") == "mt5-bridge":
            execution = j.get("execution_queue") or {}
            isolated_ready = bool(
                j.get("build_id") == MT5_BRIDGE_BUILD_ID and
                j.get("execution_process_isolation") is True and
                j.get("execution_healthy") is True and
                execution.get("process_isolated") is True and
                execution.get("execution_process_ready") is True and
                execution.get("coordinator_healthy") is True
            )
            if not isolated_ready:
                return False, rtt, j.get("trade_allowed")
        return bool(j.get("mt5")), rtt, j.get("trade_allowed")
    except Exception:
        return False, None, None

# ── MT5 槽位: .env + 桥进程 ──
def mt5_execution_settings(login, server):
    identity = str(server).strip().lower() + "|" + str(login).strip()
    fence_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return {
        "MT5_EXECUTION_FENCE_KEY": fence_key,
        "MT5_EXECUTION_LOCK_DIR": os.path.join(EXECUTION_ROOT, "locks"),
        "IDEMPOTENCY_DB": os.path.join(EXECUTION_ROOT, fence_key + ".db"),
    }


# Keep latency-sensitive read policy explicit in the Cell template.  These
# values are consumed by ``app.main`` and are intentionally shared by both
# fresh allocations and adopted/restarted slots; otherwise a slot revived by
# the watchdog silently falls back to the older, slower defaults.
MT5_LATENCY_ENV_DEFAULTS = {
    "POSITIONS_CACHE_TTL_MS": "1000",
    "POSITIONS_STALE_MAX_MS": "3000",
    "POSITION_ADMISSION_WARMER_SEC": "1.0",
    "MT5_PUBLIC_TICK_CACHE_TTL_MS": "500",
    "ACCOUNT_SNAPSHOT_TTL_MS": "5000",
    "ACCOUNT_SNAPSHOT_STALE_MAX_MS": "30000",
    "MT5_HISTORY_CACHE_TTL_SEC": "300",
    "ACCOUNT_HISTORY_REFRESH_SEC": "300",
    "MT5_CLOSE_SNAPSHOT_MAX_AGE_MS": "1000",
}
MT5_STARTUP_ENV_DEFAULTS = {
    "MT5_NATIVE_CONNECT_TIMEOUT_MS": "75000",
    "MT5_EXECUTION_CONNECT_SEC": "90",
    "MT5_EXECUTION_READY_SEC": "105",
    "MT5_BRIDGE_BUILD_ID": MT5_BRIDGE_BUILD_ID,
}


def ensure_mt5_execution_env(s):
    alloc = s.get("alloc") or {}
    if s.get("platform") != "MT5" or not alloc.get("login") or not alloc.get("server"):
        return
    inst, _ = slot_dirs(s)
    path = os.path.join(inst, ".env")
    if not os.path.exists(path):
        return
    values = dict(mt5_execution_settings(alloc["login"], alloc["server"]))
    # Existing slots may have been created by an older Cell release.  Merge
    # the same latency policy used by ``write_env`` so adopt/watchdog paths do
    # not reintroduce stale read defaults.
    values.update(MT5_LATENCY_ENV_DEFAULTS)
    values.update(MT5_STARTUP_ENV_DEFAULTS)
    os.makedirs(EXECUTION_ROOT, exist_ok=True)
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    output = []
    for line in lines:
        name = line.split("=", 1)[0] if "=" in line else ""
        if name in values:
            output.append(name + "=" + values.pop(name))
        else:
            output.append(line)
    output.extend(name + "=" + value for name, value in values.items())
    temporary = path + ".execution.tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(output) + "\n")
    os.replace(temporary, path)


def write_env(s, login, password, server):
    inst, term = slot_dirs(s)
    settings = mt5_execution_settings(login, server)
    fence_key = settings["MT5_EXECUTION_FENCE_KEY"]
    os.makedirs(EXECUTION_ROOT, exist_ok=True)
    env = ("API_KEY=%s\nMT5_LOGIN=%s\nMT5_PASSWORD='%s'\nMT5_SERVER=%s\n"
           "MT5_PATH=%s\nSERVICE_PORT=%d\nINSTANCE_NAME=qhcell-%s\n"
           "MT5_EXECUTION_PROCESS_ISOLATION=1\nMAX_PENDING_EXECUTIONS=32\n"
           "MT5_PARENT_READ_GATE_WAIT_MS=5000\n"
           "MT5_NATIVE_CONNECT_TIMEOUT_MS=%s\n"
           "MT5_EXECUTION_READY_SEC=%s\nMT5_EXECUTION_CONNECT_SEC=%s\n"
           "MT5_EXECUTION_CONNECT_RETRY_MS=750\n"
           "MT5_NATIVE_RPC_TIMEOUT_SEC=30\n"
           "POSITIONS_CACHE_TTL_MS=%s\n"
           "POSITIONS_STALE_MAX_MS=%s\n"
           "POSITION_ADMISSION_WARMER_SEC=%s\n"
           "MT5_PUBLIC_TICK_CACHE_TTL_MS=%s\n"
           "ACCOUNT_SNAPSHOT_TTL_MS=%s\n"
           "ACCOUNT_SNAPSHOT_STALE_MAX_MS=%s\n"
           "MT5_HISTORY_CACHE_TTL_SEC=%s\n"
           "ACCOUNT_HISTORY_REFRESH_SEC=%s\n"
           "MT5_CLOSE_SNAPSHOT_MAX_AGE_MS=%s\n"
           "MT5_WAL_FALLBACK_POLL_MS=50\nACCOUNT_IDLE_REFRESH_SEC=5\n"
           "MT5_BRIDGE_BUILD_ID=%s\n"
           "MT5_EXECUTION_FENCE_KEY=%s\nMT5_EXECUTION_LOCK_DIR=%s\n"
           "IDEMPOTENCY_DB=%s\n"
           % (API_KEY, login, password, server, term, s["port"], s["slot"],
              MT5_STARTUP_ENV_DEFAULTS["MT5_NATIVE_CONNECT_TIMEOUT_MS"],
              MT5_STARTUP_ENV_DEFAULTS["MT5_EXECUTION_READY_SEC"],
              MT5_STARTUP_ENV_DEFAULTS["MT5_EXECUTION_CONNECT_SEC"],
              MT5_LATENCY_ENV_DEFAULTS["POSITIONS_CACHE_TTL_MS"],
              MT5_LATENCY_ENV_DEFAULTS["POSITIONS_STALE_MAX_MS"],
              MT5_LATENCY_ENV_DEFAULTS["POSITION_ADMISSION_WARMER_SEC"],
              MT5_LATENCY_ENV_DEFAULTS["MT5_PUBLIC_TICK_CACHE_TTL_MS"],
              MT5_LATENCY_ENV_DEFAULTS["ACCOUNT_SNAPSHOT_TTL_MS"],
              MT5_LATENCY_ENV_DEFAULTS["ACCOUNT_SNAPSHOT_STALE_MAX_MS"],
              MT5_LATENCY_ENV_DEFAULTS["MT5_HISTORY_CACHE_TTL_SEC"],
              MT5_LATENCY_ENV_DEFAULTS["ACCOUNT_HISTORY_REFRESH_SEC"],
              MT5_LATENCY_ENV_DEFAULTS["MT5_CLOSE_SNAPSHOT_MAX_AGE_MS"],
              MT5_BRIDGE_BUILD_ID, fence_key,
              settings["MT5_EXECUTION_LOCK_DIR"], settings["IDEMPOTENCY_DB"]))
    with open(os.path.join(inst, ".env"), "w", encoding="utf-8") as f: f.write(env)

def spawn_mt5(s):
    inst, _ = slot_dirs(s)
    out = open(os.path.join(inst, "logs", "bridge.out.log"), "ab")
    err = open(os.path.join(inst, "logs", "bridge.err.log"), "ab")
    p = subprocess.Popen([VENV_PY, "-m", "uvicorn", "app.main:app",
                          "--host", "0.0.0.0", "--port", str(s["port"])],
                         cwd=inst, stdout=out, stderr=err,
                         # MT5 IPC is latency-sensitive, but must remain at
                         # Normal rather than High/Realtime for host safety.
                         # The native owner and terminal inherit this class.
                         creationflags=(subprocess.CREATE_NO_WINDOW |
                                        subprocess.NORMAL_PRIORITY_CLASS))
    return p.pid

# ── MT4 槽位: start.ini(原生启动配置) + 终端 + 文件桥 Agent ──
def mt4_paths(s):
    base = slot_base(s)
    term_dir = os.path.join(base, "terminal")
    return (os.path.join(base, "start.ini"), os.path.join(term_dir, "terminal.exe"),
            os.path.join(term_dir, "MQL4", "Files", "qhbridge"))

def ensure_mt4_profile(s):
    """Ensure a headless MT4 bridge slot keeps QHBridge attached after restart."""
    _, term_exe, _ = mt4_paths(s)
    profile_dir = os.path.join(os.path.dirname(term_exe), "profiles", "default")
    os.makedirs(profile_dir, exist_ok=True)
    try:
        charts = [os.path.join(profile_dir, name) for name in os.listdir(profile_dir)
                  if name.lower().endswith(".chr")]
    except OSError:
        charts = []
    for path in charts:
        try:
            with open(path, "r", encoding="ascii", errors="ignore") as handle:
                text = handle.read()
            if "<expert>" in text and "name=QHBridge" in text:
                return False
        except OSError:
            continue
    target = os.path.join(profile_dir, "chart01.CHR")
    if os.path.exists(target):
        try:
            shutil.copy2(target, target + ".before_qhbridge_%s" % int(time.time()))
        except OSError:
            pass
    chart = (
        "<chart>\r\n"
        "id=134002549915405992\r\n"
        "symbol=XAUUSD\r\nperiod=60\r\nleftpos=0\r\ndigits=3\r\n"
        "scale=2\r\ngraph=0\r\nfore=0\r\ngrid=1\r\nvolume=0\r\n"
        "scroll=1\r\nshift=0\r\nohlc=1\r\none_click=0\r\n"
        "one_click_btn=1\r\naskline=0\r\ndays=0\r\ndescriptions=0\r\n"
        "shift_size=20\r\nfixed_pos=0\r\nwindow_left=0\r\nwindow_top=0\r\n"
        "window_right=1036\r\nwindow_bottom=732\r\nwindow_type=1\r\n"
        "background_color=0\r\nforeground_color=16777215\r\n"
        "barup_color=65280\r\nbardown_color=65280\r\n"
        "bullcandle_color=0\r\nbearcandle_color=16777215\r\n"
        "chartline_color=65280\r\nvolumes_color=3329330\r\n"
        "grid_color=10061943\r\naskline_color=255\r\nstops_color=255\r\n\r\n"
        "<window>\r\nheight=100\r\nfixed_height=0\r\n<indicator>\r\n"
        "name=main\r\n</indicator>\r\n</window>\r\n\r\n"
        "<expert>\r\nname=QHBridge\r\nflags=343\r\nwindow_num=0\r\n"
        "<inputs>\r\nTimerMs=100\r\nCommandBurstMax=8\r\n"
        "CommandHandoffGraceMs=50\r\nCommandHandoffPollMs=2\r\n"
        "BridgeSubdir=qhbridge\r\nTickEveryMs=100\r\nPositionEveryMs=250\r\n"
        "AccountEveryMs=1000\r\nWatchEveryMs=1000\r\nHistoryEveryMs=10000\r\n"
        "HistoryLookbackDays=30\r\nHistoryMaxOrders=3000\r\nHistoryBatchOrders=20\r\n"
        "RequoteRetries=1\r\nRequoteRetryMs=25\r\n</inputs>\r\n</expert>\r\n"
        "</chart>\r\n"
    )
    try:
        with open(target, "w", encoding="ascii", newline="") as handle:
            handle.write(chart)
        log("profile repaired slot=%s" % s.get("slot"))
        return True
    except OSError as exc:
        log("profile repair failed slot=%s error=%s" % (s.get("slot"), exc))
        return False

def write_mt4_ini(s, login, password, server):
    ini, _, _ = mt4_paths(s)
    body = ("Login=%s\r\nPassword=%s\r\nServer=%s\r\nProfile=default\r\nEnableNews=false\r\n"
            % (login, password, server))
    # ⚠newline="" 必须: Windows 文本模式会把 \n→\r\n, 叠加 body 里的 \r\n 变成 \r\r\n(双回车)
    # → MT4 解析 Login 值带尾随 \r → 账号无效认证失败(443 建但不登录)。禁 Python 换行转换。
    with open(ini, "w", encoding="ascii", errors="replace", newline="") as f: f.write(body)

def ensure_mt4_autotrading(s):
    """MT4 全局 AutoTrading headless 开启(修 4109 / trade_allowed=false 漏洞)。
       实测: config\\experts.ini **offset 36** 单字节 = 0x01(允许自动交易)/0x00(禁止)。
       起终端前强制置 1; 终端读取 → IsTradeAllowed()=true → 可下单。
       (start.ini 的 [Expert]AllowLiveTrading 段对 MT4 无效; EA 级允许在 profile.chr 用户已勾。)"""
    ei = os.path.join(slot_base(s), "terminal", "config", "experts.ini")
    try:
        with open(ei, "rb") as f: b = bytearray(f.read())
        if len(b) > 36 and b[36] != 1:
            b[36] = 1
            with open(ei, "wb") as f: f.write(b)
    except Exception: pass

def wipe_mt4_state(s):
    """清陈旧 EA 状态(防上个账户残留致 login 核验假阳性), 但**保留 qhbridge\\state 目录结构** ——
       ⚠MQL4 FileWrite 不自建目录, rmtree 整个 qhbridge 会导致 EA 写 state\\*.json 失败(state 恒 0)。"""
    _, _, files_dir = mt4_paths(s)
    state_dir = os.path.join(files_dir, "state")
    try:
        os.makedirs(state_dir, exist_ok=True)
        for f in os.listdir(state_dir):
            try: os.remove(os.path.join(state_dir, f))
            except Exception: pass
    except Exception: pass

def mt4_task_name(s): return "QHCELL-t-%s" % s["slot"]

MT4_TASK_START_ATTEMPTS = 3
MT4_TASK_START_VERIFY_SECONDS = 12
MT4_TASK_STOP_SETTLE_SECONDS = 5
MT4_TASK_RETRY_BACKOFF_SECONDS = (1, 2, 4)

# MT4 can leave the terminal process alive while the EA scheduler has stopped
# delivering timer callbacks.  In that state the Agent process may still
# answer HTTP requests, but its state files no longer represent the account.
# Recovery is deliberately conservative: the watchdog must observe several
# bad cycles, never recycle a slot while an execution is in flight, and may
# consume only a small restart budget in a rolling window.
MT4_HEARTBEAT_MAX_AGE_SECONDS = 20.0
MT4_HEARTBEAT_RECOVERY_COOLDOWN_SECONDS = 300.0
MT4_HEARTBEAT_RECOVERY_WINDOW_SECONDS = 1800.0
MT4_HEARTBEAT_MAX_RECOVERIES = 2
MT4_HEARTBEAT_RECOVERY_STATE = {}
MT4_HEARTBEAT_RECOVERY_LOCK = threading.Lock()
# Give a newly launched terminal time to attach the EA before treating a
# missing heartbeat as a failed runtime. Once a heartbeat has been observed,
# the shorter max-age above is the authoritative liveness bound.
MT4_STARTUP_HEARTBEAT_GRACE_SECONDS = 30.0
MT4_STARTUP_RECOVERY_COOLDOWN_SECONDS = 40.0
MT4_RECOVERY_ATTEMPTS = 2
MT4_RECOVERY_BACKOFF_SECONDS = (1.0, 3.0)
# Admit MT4 terminals serially after reboot so EA timer/OLE initialization
# cannot race across slots. This is a supervision-only timeout.
MT4_ADOPT_HEALTH_BUDGET_SECONDS = 120.0


def _powershell_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _task_result_detail(result):
    text = (result.stderr or result.stdout or "").strip().replace("\r", " ").replace("\n", " ")
    return text[:240] or "no output"


def _mt4_task_observation(s):
    """Return the scheduler LastRun ticks and exact-path terminal PIDs."""
    task = _powershell_literal(mt4_task_name(s))
    terminal = _powershell_literal(mt4_paths(s)[1])
    script = (
        "$ErrorActionPreference='Stop';"
        "$i=Get-ScheduledTaskInfo -TaskName %s -ErrorAction Stop;"
        "$wanted=[IO.Path]::GetFullPath(%s);"
        "$pids=@(Get-CimInstance Win32_Process -Filter \"Name='terminal.exe'\" -ErrorAction Stop | "
        "Where-Object { $null -ne $_.ExecutablePath -and "
        "[string]::Equals([IO.Path]::GetFullPath([string]$_.ExecutablePath),$wanted,"
        "[StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { [int]$_.ProcessId });"
        "[Console]::Write(('{0}|{1}' -f $i.LastRunTime.ToUniversalTime().Ticks,($pids -join ',')))"
    ) % (task, terminal)
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        raise RuntimeError("MT4 task observation rc=%d: %s" % (
            result.returncode, _task_result_detail(result)))
    line = (result.stdout or "").strip().splitlines()
    if not line or "|" not in line[-1]:
        raise RuntimeError("MT4 task observation returned an invalid payload")
    ticks_text, pid_text = line[-1].split("|", 1)
    try:
        ticks = int(ticks_text)
        pids = [int(value) for value in pid_text.split(",") if value.strip()]
    except ValueError as exc:
        raise RuntimeError("MT4 task observation returned non-numeric data") from exc
    return ticks, sorted(set(pids))


def _mt4_expected_identity(s):
    """Return the pinned login/server for an MT4 slot without secrets."""
    name = str(s.get("slot") or "")
    expected = FORMAL_CELL_ALLOCATIONS.get(name)
    if expected is None:
        expected = next((entry for entry in EXTERNAL_FORMAL_ALLOCATIONS
                         if entry.get("slot") == name), None)
    if expected is None:
        return "", ""
    return str(expected.get("login") or ""), str(expected.get("server") or "")


def _mt4_heartbeat_status(s, now=None):
    """Read the EA heartbeat file and return a non-secret freshness verdict.

    File mtime is authoritative because the EA timestamp can use broker/local
    clock semantics.  The read is intentionally one bounded local read and is
    used only by supervision/status paths, never by an order request.
    """
    if s.get("platform") != "MT4":
        return {"ok": True, "reason": "not_mt4", "age_sec": None,
                "account": None, "connected": None, "ea_alive": None}
    _, _, files_dir = mt4_paths(s)
    path = os.path.join(files_dir, "state", "heartbeat.json")
    now = time.time() if now is None else float(now)
    try:
        stat = os.stat(path)
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (FileNotFoundError, OSError, ValueError, TypeError,
            json.JSONDecodeError):
        return {"ok": False, "reason": "missing_or_invalid", "age_sec": None,
                "account": None, "connected": None, "ea_alive": None}

    age = max(0.0, now - float(stat.st_mtime))
    expected_login, _ = _mt4_expected_identity(s)
    account = str(payload.get("account") or "") if isinstance(payload, dict) else ""
    ea_alive = isinstance(payload, dict) and payload.get("ea_alive") is True
    connected = isinstance(payload, dict) and payload.get("connected") is True
    reason = "ok"
    if expected_login and account != expected_login:
        reason = "identity_mismatch"
    elif not ea_alive:
        reason = "ea_not_alive"
    elif not connected:
        reason = "terminal_disconnected"
    elif age > MT4_HEARTBEAT_MAX_AGE_SECONDS:
        reason = "stale"
    return {
        "ok": reason == "ok",
        "reason": reason,
        "age_sec": round(age, 3),
        "account": account or None,
        "connected": bool(connected),
        "ea_alive": bool(ea_alive),
    }


def _mt4_execution_busy(s):
    """Return whether an MT4 Agent reports work that must not be interrupted."""
    if s.get("platform") != "MT4":
        return False
    try:
        payload, _ = http_get(int(s["port"]), "/health", timeout=1.5)
    except Exception:
        # An unreachable Agent has no observable in-flight request.  Let the
        # normal health threshold decide whether to recycle it; this function
        # is only a positive safety fence for known active work.
        return False
    queue = payload.get("execution_queue") or {}
    active = queue.get("active_request_id") or queue.get("publication_frozen_request_id")
    try:
        pending = int(queue.get("pending_executions") or 0)
        queued = int(queue.get("queued_executions") or 0)
    except (TypeError, ValueError):
        pending, queued = 0, 0
    return bool(active or pending > 0 or queued > 0)


def _mt4_recovery_gate(s, now=None):
    """Reserve one bounded stale-heartbeat recovery, or return a fence reason."""
    now = time.time() if now is None else float(now)
    if _mt4_execution_busy(s):
        return False, "execution_busy"
    name = str(s.get("slot") or "")
    with MT4_HEARTBEAT_RECOVERY_LOCK:
        state = MT4_HEARTBEAT_RECOVERY_STATE.setdefault(
            name, {"attempts": [], "last": 0.0})
        attempts = [stamp for stamp in state.get("attempts", [])
                    if now - float(stamp) < MT4_HEARTBEAT_RECOVERY_WINDOW_SECONDS]
        state["attempts"] = attempts
        last = float(state.get("last") or 0.0)
        if now - last < MT4_HEARTBEAT_RECOVERY_COOLDOWN_SECONDS:
            return False, "cooldown"
        if len(attempts) >= MT4_HEARTBEAT_MAX_RECOVERIES:
            return False, "budget_exhausted"
        attempts.append(now)
        state["last"] = now
    return True, "allowed"


def _slot_health_probe(s, timeout=1.5):
    """Combine bridge reachability with the MT4 EA heartbeat verdict."""
    connected, rtt, trade_allowed = http_health(int(s["port"]), timeout=timeout)
    heartbeat = _mt4_heartbeat_status(s)
    healthy = bool(connected and trade_allowed is not False)
    reason = "ok" if healthy else (
        "trade_disabled" if connected and trade_allowed is False
        else "bridge_unreachable_or_unhealthy")
    if s.get("platform") == "MT4" and not heartbeat["ok"]:
        healthy = False
        reason = "ea_heartbeat_%s" % heartbeat["reason"]
    return healthy, rtt, trade_allowed, heartbeat, reason


def _end_mt4_task(s):
    return subprocess.run(
        ["schtasks", "/end", "/tn", mt4_task_name(s)],
        capture_output=True, text=True, timeout=10)


def _stop_mt4_task_verified(s):
    """End an MT4 task and prove its exact terminal process is absent."""
    result = _end_mt4_task(s)
    deadline = time.monotonic() + MT4_TASK_STOP_SETTLE_SECONDS
    while True:
        _, terminal_pids = _mt4_task_observation(s)
        if not terminal_pids:
            return result
        if time.monotonic() >= deadline:
            raise RuntimeError("exact terminal remained after task end rc=%d" % result.returncode)
        time.sleep(0.5)


def _start_mt4_task(s):
    """Start one MT4 task or fail before the file-bridge Agent is launched."""
    task_name = mt4_task_name(s)
    last_error = "not attempted"
    for attempt in range(1, MT4_TASK_START_ATTEMPTS + 1):
        try:
            before_ticks, _ = _mt4_task_observation(s)
            _stop_mt4_task_verified(s)

            # schtasks returns rc=1 when /end finds no running instance.  That
            # is safe only after the exact-path process check above proves the
            # slot is stopped; every /run result is required to be rc=0.
            run_result = subprocess.run(
                ["schtasks", "/run", "/tn", task_name],
                capture_output=True, text=True, timeout=10)
            if run_result.returncode != 0:
                raise RuntimeError("task run rc=%d: %s" % (
                    run_result.returncode, _task_result_detail(run_result)))

            verify_deadline = time.monotonic() + MT4_TASK_START_VERIFY_SECONDS
            last_ticks = before_ticks
            terminal_pids = []
            while time.monotonic() < verify_deadline:
                last_ticks, terminal_pids = _mt4_task_observation(s)
                if last_ticks > before_ticks and terminal_pids:
                    log("MT4 task started slot=%s attempt=%d pid=%d" % (
                        s["slot"], attempt, terminal_pids[0]))
                    return terminal_pids[0]
                time.sleep(0.5)
            raise RuntimeError(
                "task launch was not proven last_run_advanced=%s exact_terminal=%s" % (
                    last_ticks > before_ticks, bool(terminal_pids)))
        except Exception as exc:
            last_error = "%s: %s" % (exc.__class__.__name__, exc)
            log("MT4 task start failed slot=%s attempt=%d/%d %s" % (
                s["slot"], attempt, MT4_TASK_START_ATTEMPTS, last_error))
            try:
                _stop_mt4_task_verified(s)
            except Exception as stop_exc:
                last_error += "; stop_verify=%s" % stop_exc.__class__.__name__
            if attempt < MT4_TASK_START_ATTEMPTS:
                time.sleep(MT4_TASK_RETRY_BACKOFF_SECONDS[attempt - 1])
    raise RuntimeError("MT4 task failed after %d attempts: %s" % (
        MT4_TASK_START_ATTEMPTS, last_error))


def spawn_mt4(s):
    """起 MT4 终端(自登录) + Agent(文件桥)。返回 agent pid(terminal 经任务/按路径管理)。
       ⚠⚠会话拓扑铁律(实测): MT4 GUI 终端在 session 2(RDP 交互)登录失败, 必须落 session 0。
       (与 MT5 相反 —— MT5 python 桥在 session 0 IPC 超时, 需交互会话。二者会话需求相反。)
       cell 自身跑 session 2(供 MT5), 故 MT4 终端经**预建持久 SYSTEM 计划任务**(部署时建, tr 固定)
       在 session 0 起 —— 只 schtasks /run(避开 python→schtasks argv 引号地狱)。
       ⚠先 /end 强制结束旧任务实例: kill_slot 杀终端 pid 后任务状态有延迟仍显 Running,
       直接 /run 会被"任务已运行"忽略致终端不起 → 必须 /end→sleep→/run。"""
    ini, term_exe, files_dir = mt4_paths(s)
    ensure_mt4_profile(s)
    ensure_mt4_autotrading(s)   # 起终端前强制开全局 AutoTrading(experts.ini offset36=1)
    # Do not let a previous process make the new login look healthy. The EA
    # recreates these bounded snapshots after initialization.
    wipe_mt4_state(s)
    _start_mt4_task(s)
    env = dict(os.environ)
    env.update({"API_KEY": API_KEY, "INSTANCE_NAME": "qhcell-%s" % s["slot"],
                "TERMINAL_FILES_DIR": files_dir, "SERVICE_PORT": str(s["port"])})
    logdir = os.path.join(slot_base(s), "logs"); os.makedirs(logdir, exist_ok=True)
    out = open(os.path.join(logdir, "agent.out.log"), "ab")
    p = subprocess.Popen([MT4_AGENT_PY, "-m", "uvicorn", "main:app",
                          "--host", "0.0.0.0", "--port", str(s["port"]),
                          "--no-use-colors"],
                         cwd=MT4_AGENT_DIR, stdout=out, stderr=subprocess.STDOUT,
                         env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    return p.pid

def spawn_bridge(s):
    assert_start_authorized(s)
    return spawn_mt4(s) if s.get("platform") == "MT4" else spawn_mt5(s)


def _kill_slot_managed_processes(s):
    """Kill only processes whose live identity still belongs to this slot."""
    recorded_pid = int(s.get("pid") or 0)
    terminal_path = mt4_paths(s)[1] if s.get("platform") == "MT4" else slot_dirs(s)[1]
    terminal = _powershell_literal(terminal_path)
    script = (
        "$ErrorActionPreference='Stop';"
        "$recordedPid=%d;"
        "$portPattern='(?i)(?:^|\\s)--port\\s+%d(?:\\s|$)';"
        "$all=@(Get-CimInstance Win32_Process -ErrorAction Stop);"
        "$python=@($all | Where-Object { "
        "$_.Name -in @('python.exe','pythonw.exe') -and "
        "$null -ne $_.CommandLine -and [string]$_.CommandLine -match $portPattern });"
        "$wanted=[IO.Path]::GetFullPath(%s);"
        "$terminals=@($all | Where-Object { "
        "$_.Name -in @('terminal.exe','terminal64.exe') -and $null -ne $_.ExecutablePath -and "
        "[string]::Equals([IO.Path]::GetFullPath([string]$_.ExecutablePath),$wanted,"
        "[StringComparison]::OrdinalIgnoreCase) });"
        "$managed=@{};foreach($process in $python){$managed[[int]$process.ProcessId]=$process};"
        "$changed=$true;while($changed){$changed=$false;foreach($process in $all){"
        "$processId=[int]$process.ProcessId;if($managed.ContainsKey($processId)){continue};"
        "$parentManaged=$managed.ContainsKey([int]$process.ParentProcessId);"
        "$ownsTerminal=($process.Name -in @('python.exe','pythonw.exe') -and "
        "$null -ne $process.CommandLine -and [string]$process.CommandLine -match "
        "'(?i)multiprocessing\\.(?:spawn|forkserver)|--multiprocessing-fork' -and "
        "@($terminals | Where-Object {[int]$_.ParentProcessId -eq $processId}).Count -gt 0);"
        "if($parentManaged -or $ownsTerminal){$managed[$processId]=$process;$changed=$true}}};"
        "$python=@($managed.Values);"
        "$recordedOwned=(@($python | Where-Object { [int]$_.ProcessId -eq $recordedPid }).Count -eq 1);"
        "$pythonPids=@($python | ForEach-Object { [int]$_.ProcessId });"
        "$terminalPids=@($terminals | ForEach-Object { [int]$_.ProcessId });"
        "foreach($process in $python){ & taskkill.exe /PID ([string]$process.ProcessId) /T /F *> $null };"
        "foreach($process in $terminals){ Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue };"
        "Start-Sleep -Milliseconds 250;"
        "$remainingAll=@(Get-CimInstance Win32_Process -ErrorAction Stop);"
        "$remainingPython=@($remainingAll | Where-Object { "
        "$_.Name -in @('python.exe','pythonw.exe') -and $null -ne $_.CommandLine -and "
        "[string]$_.CommandLine -match $portPattern });"
        "$remainingTerminals=@($remainingAll | Where-Object { "
        "$_.Name -in @('terminal.exe','terminal64.exe') -and $null -ne $_.ExecutablePath -and "
        "[string]::Equals([IO.Path]::GetFullPath([string]$_.ExecutablePath),$wanted,"
        "[StringComparison]::OrdinalIgnoreCase) });"
        "$remainingOwners=@($remainingAll | Where-Object {"
        "$ownerId=[int]$_.ProcessId;$_.Name -in @('python.exe','pythonw.exe') -and "
        "$null -ne $_.CommandLine -and [string]$_.CommandLine -match "
        "'(?i)multiprocessing\\.(?:spawn|forkserver)|--multiprocessing-fork' -and "
        "@($remainingTerminals | Where-Object {[int]$_.ParentProcessId -eq $ownerId}).Count -gt 0});"
        "if($remainingPython.Count -ne 0 -or $remainingTerminals.Count -ne 0 -or "
        "$remainingOwners.Count -ne 0){ "
        "throw 'managed slot process cleanup incomplete' };"
        "[Console]::Write(('{0}|{1}|{2}' -f [int]$recordedOwned,($pythonPids -join ','),"
        "($terminalPids -join ',')))"
    ) % (recorded_pid, int(s["port"]), terminal)
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=20)
        if result.returncode != 0:
            raise RuntimeError("slot process cleanup rc=%d: %s" % (
                result.returncode, _task_result_detail(result)))
        fields = (result.stdout or "").strip().splitlines()
        if not fields or fields[-1].count("|") != 2:
            raise RuntimeError("slot process cleanup returned an invalid payload")
        recorded_owned, python_pids, terminal_pids = fields[-1].split("|", 2)
        if recorded_pid and recorded_owned != "1":
            log("stale slot pid ignored slot=%s pid=%d" % (s["slot"], recorded_pid))
        if python_pids or terminal_pids:
            log("slot processes stopped slot=%s python=%s terminal=%s" % (
                s["slot"], python_pids or "none", terminal_pids or "none"))
    finally:
        # Once cleanup starts, a persisted PID can no longer be trusted even
        # if CIM inspection itself fails.  Never carry it into another revive.
        s["pid"] = None


def kill_slot(s):
    """杀本槽位全部进程: 桥/Agent python(记录 pid+按端口兜底)+ 终端(terminal64/terminal, 按槽位路径)。
       MT4 终端在 session 0(SYSTEM 任务起), CIM 跨会话可查, Stop-Process(cell 提权)可杀; 任务持久保留复用。"""
    assert_managed_process_scope(s)
    if s.get("platform") == "MT4":
        try:
            _end_mt4_task(s)
        except Exception:
            pass
    _kill_slot_managed_processes(s)

def wipe_creds(s):
    if s.get("platform") == "MT4":
        ini, _, _ = mt4_paths(s)
        try: os.remove(ini)
        except Exception: pass
        wipe_mt4_state(s)
    else:
        inst, _ = slot_dirs(s)
        try: os.remove(os.path.join(inst, ".env"))
        except Exception: pass


def _cleanup_slot_runtime(s):
    """Stop a slot and always remove credentials that could revive it."""
    cleanup_error = None
    try:
        kill_slot(s)
    except Exception as exc:
        cleanup_error = exc
        log("slot cleanup failed %s %s" % (s["slot"], exc.__class__.__name__))
    finally:
        wipe_creds(s)
        s["pid"] = None
    return cleanup_error is None


def _mt4_term_alive(s):
    """MT4 终端进程是否存活(按 pool\\slot 路径, 跨会话 CIM 查)。查失败保守返 True(不误重启)。"""
    try:
        _, pids = _mt4_task_observation(s)
        return bool(pids)
    except Exception:
        return True


def _recover_mt4_slot(s, reason="heartbeat"):
    """Restart one MT4 terminal/Agent pair with a bounded fail-closed loop.

    This helper is used only by startup/watchdog supervision. It keeps the
    existing credential file, never calls an order endpoint, and will not
    launch a replacement until exact-slot cleanup has succeeded.
    """
    if s.get("platform") != "MT4":
        raise RuntimeError("MT4 recovery called for non-MT4 slot")
    # Recovery is an implicit start path; apply the same fixed-topology guard
    # as an explicit bridge start before touching any process.
    assert_start_authorized(s)
    if _mt4_execution_busy(s):
        raise RuntimeError("execution_busy")
    last_error = "not attempted"
    for attempt in range(1, MT4_RECOVERY_ATTEMPTS + 1):
        try:
            kill_slot(s)
            time.sleep(1.0)
            ensure_mt4_profile(s)
            ensure_mt4_autotrading(s)
            pid = spawn_mt4(s)
            s["pid"] = pid
            log("MT4 recovery started slot=%s attempt=%d reason=%s" % (
                s["slot"], attempt, reason))
            return pid
        except Exception as exc:
            last_error = "%s: %s" % (exc.__class__.__name__, exc)
            log("MT4 recovery failed slot=%s attempt=%d/%d %s" % (
                s["slot"], attempt, MT4_RECOVERY_ATTEMPTS, last_error))
            s["pid"] = None
            if attempt < MT4_RECOVERY_ATTEMPTS:
                time.sleep(MT4_RECOVERY_BACKOFF_SECONDS[attempt - 1])
    raise RuntimeError("MT4 recovery failed after %d attempts: %s" % (
        MT4_RECOVERY_ATTEMPTS, last_error))

def wait_healthy(s, want_login="", budget_s=150):
    """等 /health 真 + AutoTrading 开(trade_allowed) + (可选)账户 login 匹配。
       ⚠AutoTrading 校验(修 10027 漏洞): trade_allowed 明确 False → 终端算法交易被关,
       视为未就绪(不会被当成功发出), 逼 allocate 失败→kill_slot 清终端→下次干净重起。
       ⚠MT4 OLE 崩溃自愈(修 10011): 并发起多个 MT4 终端会 OLE initialization failed[10011]
       首次崩溃退出, SYSTEM 任务只 /run 一次不重试 → 起后 >25s 仍无 health 且终端进程不在
       → /end→ensure_autotrading→/run 重起(冷却 40s)。"""
    t0 = time.time()
    last_respawn = t0
    while time.time() - t0 < budget_s:
        now = time.time()
        heartbeat = None
        if s.get("platform") == "MT4":
            heartbeat = _mt4_heartbeat_status(s, now=now)
        ok, rtt, ta = http_health(s["port"])
        heartbeat_ok = heartbeat is None or heartbeat.get("ok")
        if ok and ta is not False and heartbeat_ok:   # AutoTrading 关(False)不算就绪; None/True 放行
            if not want_login:
                return True, rtt, int((time.time() - t0) * 1000)
            try:
                j, _ = http_get(s["port"], "/mt5/account/info", 8)
                if str(j.get("login")) == str(want_login):
                    return True, rtt, int((time.time() - t0) * 1000)
            except Exception: pass
        if (s.get("platform") == "MT4" and now - t0 > MT4_STARTUP_HEARTBEAT_GRACE_SECONDS
                and now - last_respawn > MT4_STARTUP_RECOVERY_COOLDOWN_SECONDS):
            terminal_alive = _mt4_term_alive(s)
            heartbeat_reason = (heartbeat or {}).get("reason")
            heartbeat_failed = heartbeat_reason in {
                "missing_or_invalid", "stale", "ea_not_alive",
                "terminal_disconnected", "identity_mismatch"
            }
            # A missing file can be normal while the EA attaches, but after the
            # grace window it is actionable just like a stale heartbeat.
            if not terminal_alive or heartbeat_failed:
                try:
                    _recover_mt4_slot(s, heartbeat_reason or "terminal_missing")
                    log("respawn MT4 %s (bounded heartbeat self-heal)" % s["slot"])
                except Exception as exc:
                    log("respawn MT4 failed %s %s" % (s["slot"], exc.__class__.__name__))
                last_respawn = time.time()
        time.sleep(2)
    return False, None, int((time.time() - t0) * 1000)

app = FastAPI()
CELL_HEALTH_PROBE_TIMEOUT = 1.5

def auth(x_api_key):
    if not API_KEY or x_api_key != API_KEY:
        raise HTTPException(401, "bad api key")

@app.get("/cell/health")
def cell_health():
    with LOCK:
        fixed_topology_errors = topology_errors(SLOTS)
        warm = sum(1 for s in SLOTS if s["state"] == "warm")
        allocated = [
            {k: s.get(k) for k in ("slot", "platform", "port")}
            for s in SLOTS if s["state"] == "allocated"
        ]
    isolation_listeners, isolation_error = local_isolation_status()

    def probe(slot):
        try:
            healthy, rtt, trade_allowed, heartbeat, reason = _slot_health_probe(
                slot, timeout=CELL_HEALTH_PROBE_TIMEOUT)
        except Exception:
            healthy, rtt, trade_allowed = False, None, None
            heartbeat = {"ok": False, "reason": "probe_failed", "age_sec": None,
                         "account": None, "connected": None, "ea_alive": None}
            reason = "probe_failed"
        result = {
            "slot": slot["slot"],
            "platform": slot["platform"],
            "port": slot["port"],
            "healthy": healthy,
            "rtt_ms": rtt,
            "trade_allowed": trade_allowed,
        }
        if slot.get("platform") == "MT4":
            result["ea_heartbeat_ok"] = bool(heartbeat.get("ok"))
            result["ea_heartbeat_age_sec"] = heartbeat.get("age_sec")
            result["ea_heartbeat_account"] = heartbeat.get("account")
            result["ea_heartbeat_reason"] = heartbeat.get("reason")
        if not healthy:
            result["reason"] = reason
        return result

    if allocated:
        workers = min(len(allocated), 8)
        with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="cell-health") as pool:
            allocated_status = list(pool.map(probe, allocated))
    else:
        allocated_status = []
    unhealthy_slots = [
        status for status in allocated_status if not status["healthy"]
    ]
    allocated_healthy = len(allocated_status) - len(unhealthy_slots)
    return {
        "ok": not (unhealthy_slots or fixed_topology_errors or
                   isolation_listeners or isolation_error),
        "cell": CELL_NAME,
        "warm": warm,
        "allocated": len(allocated),
        "allocated_healthy": allocated_healthy,
        "allocated_status": allocated_status,
        "unhealthy_slots": unhealthy_slots,
        "topology_locked": not fixed_topology_errors,
        "topology_errors": fixed_topology_errors,
        "isolation_ok": not isolation_listeners and isolation_error is None,
        "unexpected_listeners": sorted(isolation_listeners),
        "isolation_error": isolation_error,
        "ts": int(time.time()),
    }

@app.get("/cell/status")
def cell_status(x_api_key: str = Header(default="")):
    auth(x_api_key)
    out = []
    for s in SLOTS:
        e = {k: s[k] for k in ("slot", "family", "platform", "port", "state")}
        a = s.get("alloc") or {}
        if a:
            e["alloc"] = {k: a.get(k) for k in ("login", "server", "user", "role", "ts", "measured")}
        if s["state"] == "allocated":
            ok, rtt, ta, heartbeat, reason = _slot_health_probe(s)
        else:
            ok, rtt, ta, heartbeat, reason = None, None, None, None, None
        e["healthy"] = ok; e["rtt_ms"] = rtt; e["trade_allowed"] = ta
        if s.get("platform") == "MT4" and heartbeat is not None:
            e["ea_heartbeat_ok"] = bool(heartbeat.get("ok"))
            e["ea_heartbeat_age_sec"] = heartbeat.get("age_sec")
            e["ea_heartbeat_account"] = heartbeat.get("account")
            e["ea_heartbeat_reason"] = heartbeat.get("reason")
        if reason and reason != "ok":
            e["reason"] = reason
        out.append(e)
    listeners, isolation_error = local_isolation_status()
    errors = topology_errors(SLOTS)
    return {"cell": CELL_NAME, "slots": out,
            "topology_locked": not errors, "topology_errors": errors,
            "isolation_ok": not listeners and isolation_error is None,
            "unexpected_listeners": sorted(listeners),
            "isolation_error": isolation_error}

class AllocReq(BaseModel):
    login: str; password: str; server: str
    platform: str = "MT5"; role: str = ""; user: str = ""; label: str = ""

@app.post("/cell/allocate")
def allocate(r: AllocReq, x_api_key: str = Header(default="")):
    auth(x_api_key)
    if r.platform not in ("MT5", "MT4"):
        raise HTTPException(400, "platform 须为 MT5|MT4")
    login = str(r.login).strip()
    if login in PERMANENTLY_REJECTED_LOGINS or "bybit" in str(r.server).lower():
        raise HTTPException(403, "account is permanently isolated and cannot be started")
    with LOCK:
        errors = topology_errors(SLOTS)
        if errors:
            raise HTTPException(423, "fixed topology validation failed")
        expected_match = [
            (slot_name, expected) for slot_name, expected in FORMAL_CELL_ALLOCATIONS.items()
            if expected["login"] == login
        ]
        if len(expected_match) != 1:
            raise HTTPException(423, "fixed topology does not allow new allocations")
        slot_name, expected = expected_match[0]
        if (r.platform != expected["platform"] or
                str(r.server).lower() != expected["server"].lower() or
                (r.user and r.user != expected["user"]) or
                (r.role and r.role != expected["role"])):
            raise HTTPException(409, "request identity does not match fixed topology")
        matches = [s for s in SLOTS if s.get("slot") == slot_name]
        if len(matches) != 1:
            raise HTTPException(423, "fixed topology slot is unavailable")
        s = matches[0]
        a = s.get("alloc") or {}
    ok, rtt, _ta = http_health(s["port"])
    return {"ok": True, "idempotent": True, "cell": CELL_NAME,
            "slot": s["slot"], "port": s["port"],
            "bridge_url": "http://%s:%d" % (BRIDGE_HOST, s["port"]),
            "healthy": ok, "rtt_ms": rtt, "measured": a.get("measured")}

class ReleaseReq(BaseModel):
    port: int = 0; login: str = ""

@app.post("/cell/release")
def release(r: ReleaseReq, x_api_key: str = Header(default="")):
    auth(x_api_key)
    raise HTTPException(423, "fixed formal topology cannot be released through the Cell API")

def _has_creds(s):
    if s.get("platform") == "MT4":
        return os.path.exists(mt4_paths(s)[0])
    inst, _ = slot_dirs(s)
    return os.path.exists(os.path.join(inst, ".env"))

def watchdog():
    # A transient EA file publication gap is not a reason to kill a terminal.
    # Require five consecutive 30s failures and give the terminal a full
    # reconnect window before performing a destructive slot restart.
    failure_threshold = 5
    restart_cooldown = 300
    bad = {}
    last_r = {}
    last_gate_log = 0
    while True:
        time.sleep(30)
        gate_errors = supervision_gate_errors()
        if gate_errors:
            if time.time() - last_gate_log >= 300:
                log("watchdog fenced: %s" % ",".join(gate_errors))
                last_gate_log = time.time()
            continue
        for s in SLOTS:
            if s["state"] != "allocated": continue
            try:
                ok, _, _, heartbeat, health_reason = _slot_health_probe(s)
            except Exception:
                ok, heartbeat, health_reason = False, {
                    "ok": False, "reason": "probe_failed", "age_sec": None,
                    "account": None, "connected": None, "ea_alive": None,
                }, "probe_failed"
            if ok:
                if bad.get(s["slot"]): log("recovered %s" % s["slot"])
                bad[s["slot"]] = 0; continue
            bad[s["slot"]] = bad.get(s["slot"], 0) + 1
            if s.get("platform") == "MT4" and not heartbeat.get("ok"):
                log("unhealthy %s bad=%d reason=%s age=%s" % (
                    s["slot"], bad[s["slot"]], heartbeat.get("reason"),
                    heartbeat.get("age_sec")))
            else:
                log("unhealthy %s bad=%d reason=%s" % (
                    s["slot"], bad[s["slot"]], health_reason))
            if (bad[s["slot"]] >= failure_threshold and
                    time.time() - last_r.get(s["slot"], 0) > restart_cooldown):
                if s.get("platform") == "MT4":
                    allowed, gate_reason = _mt4_recovery_gate(s)
                    if not allowed:
                        log("recovery deferred %s reason=%s" % (
                            s["slot"], gate_reason))
                        continue
                else:
                    allowed = True
                log("RESTART %s reason=%s" % (s["slot"], health_reason))
                try:
                    if s.get("platform") == "MT4":
                        # MT4 recovery performs exact cleanup, bounded retries,
                        # and refuses to interrupt an active execution request.
                        s["pid"] = _recover_mt4_slot(s, health_reason)
                    else:
                        kill_slot(s)
                        time.sleep(3)
                    # A watchdog revive reuses the persisted credentials.  Re-apply
                    # the latency policy before spawning so a slot created by an
                    # older Cell release cannot silently regress after a restart.
                    if s.get("platform") != "MT4":
                        # Re-apply the latency policy before an MT5 revive so a
                        # slot created by an older release cannot regress.
                        ensure_mt5_execution_env(s)
                        s["pid"] = spawn_bridge(s)
                    with LOCK: save_slots(SLOTS)
                except Exception as e:
                    s["pid"] = None
                    with LOCK: save_slots(SLOTS)
                    log("restart fail %s %s" % (s["slot"], e.__class__.__name__))
                last_r[s["slot"]] = time.time(); bad[s["slot"]] = 0

def adopt():
    """启动收养: 已分配槽位桥活着=adopt, 死了=用留存凭证 revive。"""
    gate_errors = supervision_gate_errors()
    if gate_errors:
        log("startup adoption fenced: %s" % ",".join(gate_errors))
        return False
    # Preserve a deterministic admission order.  MT4 terminals are admitted
    # one at a time and must publish a fresh EA heartbeat before the next one
    # starts; otherwise simultaneous native initialization can reproduce the
    # 8065 timer/OLE failure seen during the previous acceptance.
    adoption_failed = False
    for s in SLOTS:
        if s["state"] == "building":
            cleaned = _cleanup_slot_runtime(s)
            if cleaned:
                s["state"] = "warm"; s["alloc"] = None; s["pid"] = None
            else:
                continue
        if s["state"] != "allocated": continue
        try:
            if s.get("platform") == "MT5":
                ensure_mt5_execution_env(s)
            if s.get("platform") == "MT4":
                ok, _, _, _, _ = _slot_health_probe(s)
            else:
                ok, _, _ = http_health(s["port"])
            if ok:
                log("adopt %s (healthy)" % s["slot"]); continue
            if _has_creds(s):
                log("revive %s" % s["slot"])
                kill_slot(s); s["pid"] = spawn_bridge(s)
                if s.get("platform") == "MT4" or s.get("slot") == "s1":
                    want_login = str((s.get("alloc") or {}).get("login") or "")
                    budget = (MT4_ADOPT_HEALTH_BUDGET_SECONDS
                              if s.get("platform") == "MT4" else 150)
                    ok, _, wait_ms = wait_healthy(
                        s, want_login=want_login, budget_s=budget)
                    log("staged %s startup %s wait_ms=%d" % (
                        s["slot"],
                        "healthy" if ok else "timed_out", wait_ms,
                    ))
                    if not ok:
                        adoption_failed = True
                        log("adoption fenced after unhealthy slot=%s" % s["slot"])
                        break
            else:
                adoption_failed = True
                log("adoption fenced because credentials are missing slot=%s" % s["slot"])
                break
        except Exception as exc:
            s["pid"] = None
            log("revive failed %s %s" % (s["slot"], exc.__class__.__name__))
            adoption_failed = True
            break
    save_slots(SLOTS)
    return not adoption_failed

if adopt():
    threading.Thread(target=watchdog, daemon=True).start()
else:
    log("watchdog not started because the fixed topology gate is closed")
log("=== cell %s up (v2 MT5+MT4), slots=%d ===" % (CELL_NAME, len(SLOTS)))
