# 本地全量测试入口（Windows 版，批次16）。
# 与 scripts/test_local.sh 同逻辑：显式解析 DSN 后再跑 pytest，禁止 conftest 隐式探测。
#
# 用法： powershell -File scripts/test_local.ps1 -q
#        powershell -File scripts/test_local.ps1 -q -k queue
#        $env:PYTHON = "C:\path\to\python.exe"; powershell -File scripts/test_local.ps1 -q
# 参数原样透传给 pytest（与 .sh 的 "$@" 一致）；解析不出 DSN 时 exit 2，绝不静默跳过 PG 族。
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PytestArgs = @()
)

$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

# 解释器优先级与 .sh 一致：显式 PYTHON > 仓库 .venv > 裸 python。
# 裸 python 可能是全局解释器（缺 psycopg），会让 pg_guard_reason() 因缺驱动整族 skip，基线不可信。
$python = $env:PYTHON
if (-not $python) {
    $venvPython = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
    if (Test-Path $venvPython) { $python = $venvPython } else { $python = "python" }
}

$dsn = & $python -c @"
import importlib.util, pathlib
spec = importlib.util.spec_from_file_location('rpt', pathlib.Path('scripts/run_pg_tests.py'))
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
env = mod._dotenv_values(mod._env_file())
dsn, _ = mod._resolve_dsn(env)
print(dsn or '')
"@

if (-not $dsn) {
    [Console]::Error.WriteLine("test_local: 解析不出 PostgreSQL DSN；需要的键：HERO_CHECKPOINT_DSN / HERO_PG_DSN，或 HERO_PG_HOST + HERO_PG_USER + HERO_PG_PASSWORD")
    [Console]::Error.WriteLine("test_local: 也可显式导出 HERO_CHECKPOINT_DSN / HERO_PG_DSN（进程环境优先于 .env）；配置错不静默跳过")
    exit 2
}

$env:HERO_CHECKPOINT_DSN = $dsn
$env:HERO_PG_DSN = $dsn
& $python -m pytest @PytestArgs
exit $LASTEXITCODE
