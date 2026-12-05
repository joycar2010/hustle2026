param([Parameter(Mandatory=$true)][ValidateSet('ic','exness')]$Instance, [switch]$Portable)
# QHBridge MT4 Agent å¯åŠ¨å™¨(æ¯å®žä¾‹ä¸€è¿›ç¨‹)ã€‚Phase C ç”¨æµ‹è¯• key;Phase F æ¢ go å…±äº« keyã€‚
# æ–‡ä»¶ç›®å½• = ç”¨æˆ·å®žé™…ä½¿ç”¨çš„ appdata å®žä¾‹(IC=5D49F47D / Exness=2191F4A3)çš„ MQL4\Files\qhbridgeã€‚
# EA æŒ‚åœ¨å“ªä¸ªç»ˆç«¯å°±å¾€å…¶æ•°æ®ç›®å½•å†™;ç”¨æˆ·ç”¨çš„æ˜¯å®‰è£…ç‰ˆ(æ•°æ®è½ appdata)ã€‚
$AD = 'C:\Users\Administrator\AppData\Roaming\MetaQuotes\Terminal'
$map = @{
  ic     = @{ port = 8041; wait = 30; files = "$AD\5D49F47D1EA1ECFC0DDC965B6D100AC5\MQL4\Files\qhbridge" }
  exness = @{ port = 8042; wait = 20;  files = "$AD\2191F4A3D14D7B4B1EBB84F924777883\MQL4\Files\qhbridge" }
}
$c = $map[$Instance]
if ($Portable) { $c.files = "D:\MT4LAB\terminals\$Instance\MQL4\Files\qhbridge" }  # portable cutover (default off)
# å¹‚ç­‰å®ˆå«:ç«¯å£å·²åœ¨ç›‘å¬åˆ™é€€å‡º(ä¾›æ¯ N åˆ†é’Ÿè‡ªæ„ˆè§¦å‘,ä¸é‡å¤èµ·è¿›ç¨‹)
if (Get-NetTCPConnection -LocalPort $c.port -State Listen -ErrorAction SilentlyContinue) { exit 0 }
$env:API_KEY           = '<REDACTED_API_KEY>'   # QH å…±äº« key(Phase F åˆ‡æº)
$env:INSTANCE_NAME     = "qhmt4-$Instance"
$env:TERMINAL_FILES_DIR = $c.files
$env:SERVICE_PORT      = "$($c.port)"
$env:CMD_WAIT_SEC      = "$(if ($c.wait) { $c.wait } else { 8 })"   # IC 146ms Ohio; raise SENDING window
$env:SYNC_WAIT_SEC     = "0.85"   # align MT4 with MT5 v3; timeout remains idempotent
Set-Location D:\MT4LAB\agent
New-Item -ItemType Directory -Force D:\MT4LAB\agent\logs | Out-Null
& D:\MT4LAB\agent\venv\Scripts\python.exe -m uvicorn main:app --host 0.0.0.0 --port $c.port --no-use-colors *>> "D:\MT4LAB\agent\logs\$Instance.log"

