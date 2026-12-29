#
# run-tests.ps1 -- Test harness for Snowflake AI Kit (Windows)
#
# Validates plugin structure, runs unit tests, checks content sanity.
# Updated for the plugin architecture (plugins/cortex-code/), plus
# tests/test_repo_docs.py for the Devin plugin and docs consistency.
#
# Usage:
#   .\tests\run-tests.ps1                # Run all tests
#   .\tests\run-tests.ps1 -SkipUnit      # Skip unit tests
#   .\tests\run-tests.ps1 -Verbose       # Show extra detail
#

param(
    [switch]$SkipUnit,
    [switch]$Verbose
)

$ErrorActionPreference = "Continue"
$Pass = 0; $Fail = 0; $Warn = 0; $Skip = 0
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$PluginDir = Join-Path $RepoRoot "plugins\cortex-code"
$RouterDir = Join-Path $PluginDir "scripts\router"

# === Helpers ==================================================

function Write-Result {
    param([string]$Name, [string]$Status, [string]$Detail = "")
    switch ($Status) {
        "PASS" { Write-Host "  PASS  " -ForegroundColor Green -NoNewline; $script:Pass++ }
        "FAIL" { Write-Host "  FAIL  " -ForegroundColor Red -NoNewline; $script:Fail++ }
        "WARN" { Write-Host "  WARN  " -ForegroundColor Yellow -NoNewline; $script:Warn++ }
        "SKIP" { Write-Host "  SKIP  " -ForegroundColor DarkGray -NoNewline; $script:Skip++ }
    }
    Write-Host $Name
    if ($Detail -and $Verbose) { Write-Host "         $Detail" -ForegroundColor DarkGray }
}

# ==============================================================

Write-Host ""
Write-Host "Snowflake AI Kit -- Test Harness (Windows)" -ForegroundColor White
Write-Host "==========================================="
Write-Host ""

# === 1. Prerequisites =========================================

Write-Host "Prerequisites" -ForegroundColor Cyan

$hasPython = [bool](Get-Command "python" -ErrorAction SilentlyContinue)
Write-Result "Python available" $(if ($hasPython) { "PASS" } else { "FAIL" })

$hasGit = [bool](Get-Command "git" -ErrorAction SilentlyContinue)
Write-Result "Git available" $(if ($hasGit) { "PASS" } else { "FAIL" })

$hasCortex = [bool](Get-Command "cortex" -ErrorAction SilentlyContinue)
Write-Result "cortex CLI in PATH" $(if ($hasCortex) { "PASS" } else { "WARN" })

$hasSnow = [bool](Get-Command "snow" -ErrorAction SilentlyContinue)
Write-Result "snow CLI in PATH" $(if ($hasSnow) { "PASS" } else { "WARN" })

if ($hasCortex) {
    $cortexVer = & cortex --version 2>&1
    Write-Result "cortex --version runs ($cortexVer)" $(if ($LASTEXITCODE -eq 0) { "PASS" } else { "FAIL" })
}

if (-not (Test-Path $PluginDir)) {
    Write-Host ""
    Write-Host "ERROR: Plugin dir not found at $PluginDir" -ForegroundColor Red
    Write-Host "Run this script from the repo root: .\tests\run-tests.ps1" -ForegroundColor Red
    exit 1
}

# === 2. Plugin file structure ==================================

Write-Host ""
Write-Host "Plugin structure" -ForegroundColor Cyan

# Plugin manifest
$pluginJson = Join-Path $PluginDir ".claude-plugin\plugin.json"
Write-Result "plugin.json exists" $(if (Test-Path $pluginJson) { "PASS" } else { "FAIL" })

# Skills dirs
$skillDirs = @("cortex-router", "cortex-run", "cortex-setup")
foreach ($d in $skillDirs) {
    $p = Join-Path $PluginDir "skills\$d"
    Write-Result "skills/$d exists" $(if (Test-Path $p) { "PASS" } else { "FAIL" })
}

# Claude Code router agent
$routerAgent = Join-Path $PluginDir "agents\cortex-router-agent.md"
Write-Result "agents/cortex-router-agent.md exists" $(if (Test-Path $routerAgent) { "PASS" } else { "FAIL" })

# Router scripts (current architecture)
$routerScripts = @(
    "backend.py",
    "config.yaml.example",
    "discover_cortex.py",
    "envelope_policy.py",
    "execute_cortex.py",
    "predict_tools.py",
    "prompt_filter.py",
    "read_cortex_sessions.py",
    "route_request.py",
    "session_state.py"
)
$allRouter = $true
foreach ($f in $routerScripts) {
    if (-not (Test-Path (Join-Path $RouterDir $f))) {
        Write-Result "router: $f" "FAIL"
        $allRouter = $false
    }
}
if ($allRouter) {
    Write-Result "All $($routerScripts.Count) router scripts present" "PASS"
}

# Test files
Write-Result "test_envelope_policy.py exists" $(if (Test-Path (Join-Path $RouterDir "test_envelope_policy.py")) { "PASS" } else { "FAIL" })
Write-Result "test_plugin_units.py exists" $(if (Test-Path (Join-Path $RouterDir "test_plugin_units.py")) { "PASS" } else { "FAIL" })
Write-Result "run_python.sh exists" $(if (Test-Path (Join-Path $PluginDir "scripts\run_python.sh")) { "PASS" } else { "FAIL" })
Write-Result "test_launcher_config.py exists" $(if (Test-Path (Join-Path $RouterDir "test_launcher_config.py")) { "PASS" } else { "FAIL" })
Write-Result "test_hosts.py exists" $(if (Test-Path (Join-Path $RouterDir "test_hosts.py")) { "PASS" } else { "FAIL" })
Write-Result "test_workloads.py exists" $(if (Test-Path (Join-Path $RouterDir "test_workloads.py")) { "PASS" } else { "FAIL" })
Write-Result "test_remote_backend.py exists" $(if (Test-Path (Join-Path $RouterDir "test_remote_backend.py")) { "PASS" } else { "FAIL" })

# === 3. Codex plugin & marketplace manifests ==================

Write-Host ""
Write-Host "Codex plugin & marketplace" -ForegroundColor Cyan

# .codex-plugin/plugin.json exists
$codexManifest = Join-Path $PluginDir ".codex-plugin\plugin.json"
Write-Result ".codex-plugin/plugin.json exists" $(if (Test-Path $codexManifest) { "PASS" } else { "FAIL" })

# .codex-plugin/plugin.json is valid JSON
if (Test-Path $codexManifest) {
    try {
        Get-Content $codexManifest -Raw | ConvertFrom-Json | Out-Null
        Write-Result ".codex-plugin/plugin.json is valid JSON" "PASS"
    }
    catch {
        Write-Result ".codex-plugin/plugin.json is valid JSON" "FAIL"
    }
}

# marketplace.json exists
$marketplaceJson = Join-Path $RepoRoot ".agents\plugins\marketplace.json"
Write-Result "marketplace.json exists" $(if (Test-Path $marketplaceJson) { "PASS" } else { "FAIL" })

# marketplace.json is valid JSON
if (Test-Path $marketplaceJson) {
    try {
        $mktData = Get-Content $marketplaceJson -Raw | ConvertFrom-Json
        Write-Result "marketplace.json is valid JSON" "PASS"
    }
    catch {
        Write-Result "marketplace.json is valid JSON" "FAIL"
        $mktData = $null
    }
}

# Marketplace source path resolves to actual plugin directory
if ($mktData) {
    $allResolved = $true
    foreach ($plugin in $mktData.plugins) {
        $srcPath = $plugin.source.path
        $resolved = Join-Path $RepoRoot $srcPath
        if (-not (Test-Path $resolved)) {
            $allResolved = $false
        }
    }
    Write-Result "marketplace source path resolves to plugin directory" $(if ($allResolved) { "PASS" } else { "FAIL" })
}

# Both manifests share the same name and version
if ((Test-Path $pluginJson) -and (Test-Path $codexManifest)) {
    $claude = Get-Content $pluginJson -Raw | ConvertFrom-Json
    $codex = Get-Content $codexManifest -Raw | ConvertFrom-Json
    $nameMatch = ($claude.name -eq $codex.name)
    $verMatch = ($claude.version -eq $codex.version)
    Write-Result "Claude and Codex manifests have matching name+version" $(if ($nameMatch -and $verMatch) { "PASS" } else { "FAIL" })
}

# Codex manifest has required interface block
if (Test-Path $codexManifest) {
    $codex = Get-Content $codexManifest -Raw | ConvertFrom-Json
    $hasInterface = $codex.interface -and $codex.interface.displayName -and $codex.interface.shortDescription -and $codex.interface.category
    Write-Result "Codex manifest has required interface fields" $(if ($hasInterface) { "PASS" } else { "FAIL" })
}

# Codex manifest declares hooks
if (Test-Path $codexManifest) {
    $codex = Get-Content $codexManifest -Raw | ConvertFrom-Json
    Write-Result "Codex manifest declares hooks" $(if ($codex.hooks) { "PASS" } else { "FAIL" })
}

# === 4. Content checks ========================================

Write-Host ""
Write-Host "Content checks" -ForegroundColor Cyan

# plugin.json is valid JSON
if (Test-Path $pluginJson) {
    try {
        Get-Content $pluginJson -Raw | ConvertFrom-Json | Out-Null
        Write-Result "plugin.json is valid JSON" "PASS"
    }
    catch {
        Write-Result "plugin.json is valid JSON" "FAIL"
    }
}

# envelope_policy.py defines decide()
$epPath = Join-Path $RouterDir "envelope_policy.py"
if (Test-Path $epPath) {
    $content = Get-Content $epPath -Raw
    Write-Result "envelope_policy.py defines decide()" $(if ($content -match "def decide\(") { "PASS" } else { "FAIL" })
}

# execute_cortex.py uses --permission-prompt-tool
$exPath = Join-Path $RouterDir "execute_cortex.py"
if (Test-Path $exPath) {
    $content = Get-Content $exPath -Raw
    Write-Result "execute_cortex.py uses --permission-prompt-tool" $(if ($content -match "permission-prompt-tool") { "PASS" } else { "FAIL" })
    Write-Result "execute_cortex.py imports envelope_policy" $(if ($content -match "from envelope_policy import") { "PASS" } else { "FAIL" })
}

# session_state.py defines expected functions
$ssPath = Join-Path $RouterDir "session_state.py"
if (Test-Path $ssPath) {
    $content = Get-Content $ssPath -Raw
    Write-Result "session_state.py defines load_active_session()" $(if ($content -match "def load_active_session") { "PASS" } else { "FAIL" })
    Write-Result "session_state.py defines save_active_session()" $(if ($content -match "def save_active_session") { "PASS" } else { "FAIL" })
    Write-Result "session_state.py defines clear_active_session()" $(if ($content -match "def clear_active_session") { "PASS" } else { "FAIL" })
}

# config.yaml.example is non-empty
$cfgPath = Join-Path $RouterDir "config.yaml.example"
if (Test-Path $cfgPath) {
    Write-Result "config.yaml.example is non-empty" $(if ((Get-Item $cfgPath).Length -gt 10) { "PASS" } else { "FAIL" })
}

# === 5. Unit tests =============================================

Write-Host ""
Write-Host "Unit tests" -ForegroundColor Cyan

if ($SkipUnit) {
    Write-Result "Unit tests (skipped via -SkipUnit)" "SKIP"
}
elseif (-not $hasPython) {
    Write-Result "Unit tests (Python not available)" "SKIP"
}
else {
    # Exercise real hook processes without CLIs or credentials.
    Write-Host "  Running test_remote_backend.py..."
    $testFile = Join-Path $RouterDir "test_remote_backend.py"
    $output = & python $testFile 2>&1 | Out-String
    $testExit = $LASTEXITCODE
    Write-Result "test_remote_backend.py" $(if ($testExit -eq 0) { "PASS" } else { "FAIL" }) $output
    if ($testExit -ne 0) { Write-Host $output }

    # Run envelope policy tests
    Write-Host "  Running test_envelope_policy.py..."
    $testFile = Join-Path $RouterDir "test_envelope_policy.py"
    $output = & python $testFile 2>&1 | Out-String
    if ($LASTEXITCODE -eq 0 -and $output -match "(\d+)/(\d+) passed") {
        $passed = $Matches[1]; $total = $Matches[2]
        Write-Result "test_envelope_policy.py: $passed/$total passed" $(if ($passed -eq $total) { "PASS" } else { "FAIL" }) $output
    }
    else {
        Write-Result "test_envelope_policy.py: could not parse results" "FAIL" $output
    }

    # Run plugin unit tests
    Write-Host "  Running test_plugin_units.py..."
    $testFile = Join-Path $RouterDir "test_plugin_units.py"
    $output = & python $testFile 2>&1 | Out-String
    if ($LASTEXITCODE -eq 0 -and $output -match "(\d+)/(\d+) passed") {
        $passed = $Matches[1]; $total = $Matches[2]
        Write-Result "test_plugin_units.py: $passed/$total passed" $(if ($passed -eq $total) { "PASS" } else { "FAIL" }) $output
    }
    else {
        Write-Result "test_plugin_units.py: could not parse results" "FAIL" $output
    }

    Write-Host "  Running test_launcher_config.py..."
    $testFile = Join-Path $RouterDir "test_launcher_config.py"
    $output = & python $testFile -v 2>&1 | Out-String
    Write-Result "test_launcher_config.py" $(if ($LASTEXITCODE -eq 0) { "PASS" } else { "FAIL" }) $output

    Write-Host "  Running test_hosts.py..."
    $testFile = Join-Path $RouterDir "test_hosts.py"
    $output = & python $testFile -v 2>&1 | Out-String
    Write-Result "test_hosts.py (Claude Code, Codex, Devin CLI hosts)" $(if ($LASTEXITCODE -eq 0) { "PASS" } else { "FAIL" }) $output

    Write-Host "  Running test_workloads.py..."
    $testFile = Join-Path $RouterDir "test_workloads.py"
    $output = & python $testFile -v 2>&1 | Out-String
    Write-Result "test_workloads.py (Devin CLI migrations to Snowflake AIM)" $(if ($LASTEXITCODE -eq 0) { "PASS" } else { "FAIL" }) $output

    Write-Host "  Running test_repo_docs.py..."
    $testFile = Join-Path $ScriptDir "test_repo_docs.py"
    $output = & python $testFile -v 2>&1 | Out-String
    Write-Result "test_repo_docs.py (Devin plugin + docs)" $(if ($LASTEXITCODE -eq 0) { "PASS" } else { "FAIL" }) $output

    Write-Host "  Running test_installers.py..."
    $testFile = Join-Path $ScriptDir "test_installers.py"
    $output = & python $testFile -v 2>&1 | Out-String
    Write-Result "test_installers.py (install.sh / install.ps1, --include-aim)" $(if ($LASTEXITCODE -eq 0) { "PASS" } else { "FAIL" }) $output
}

$hookCases = @(
    @{
        Name = "install.ps1 -Check warns when Git Bash is missing"
        ExpectedWarning = "Git Bash not found in the Git for Windows locations checked. Python hook check skipped."
        HideGitBash = $true
    }
    @{
        Name = "install.ps1 -Check warns when Python is older than 3.9"
        ExpectedWarning = "Cortex Code launcher selected Python 3.8.10. Python 3.9 or newer is required."
        HideGitBash = $false
    }
)
$installerPath = Join-Path $ScriptDir "..\install.ps1"
$gitDiscoveryVariables = @("PATH", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
$environmentNames = $gitDiscoveryVariables + "USERPROFILE"

foreach ($hookCase in $hookCases) {
    $tempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
    $savedEnvironment = @{}
    foreach ($name in $environmentNames) {
        $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
    }

    try {
        $stubDirectory = Join-Path $tempRoot "bin"
        $testProfile = Join-Path $tempRoot "profile"
        $snowflakeConfig = Join-Path $testProfile ".snowflake"
        New-Item -ItemType Directory -Path $stubDirectory, $snowflakeConfig -Force | Out-Null
        New-Item -ItemType File -Path (Join-Path $snowflakeConfig "connections.toml") | Out-Null
        $env:USERPROFILE = $testProfile

        if ($hookCase.HideGitBash) {
            foreach ($name in $gitDiscoveryVariables) {
                [Environment]::SetEnvironmentVariable($name, $stubDirectory, "Process")
            }
        }
        else {
            # Git Bash needs LF line endings for the extensionless python3 stub.
            $pythonStub = @(
                '#!/bin/sh'
                'case "$*" in'
                '    *sys.version_info*) exit 0 ;;'
                '    *platform.python_version*) printf "%s\n" "3.8.10" ;;'
                '    *) exit 2 ;;'
                'esac'
                ''
            ) -join "`n"
            [System.IO.File]::WriteAllText((Join-Path $stubDirectory "python3"), $pythonStub)
            $env:PATH = "$stubDirectory;$env:PATH"
        }

        # Keep the ProgramFiles override and installer invocation in the same process.
        $output = (& $installerPath -Check 6>&1) | Out-String
        $warningIndex = $output.IndexOf($hookCase.ExpectedWarning)
        $authCheckIndex = $output.IndexOf("Snowflake config found")

        if ($warningIndex -ge 0 -and $authCheckIndex -gt $warningIndex) {
            Write-Result $hookCase.Name "PASS"
        }
        else {
            Write-Result $hookCase.Name "FAIL" $output
        }
    }
    catch {
        Write-Result $hookCase.Name "FAIL" ($_ | Out-String)
    }
    finally {
        foreach ($name in $environmentNames) {
            [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], "Process")
        }
        if (Test-Path -LiteralPath $tempRoot) {
            Remove-Item -LiteralPath $tempRoot -Recurse -Force
        }
    }
}

# === 6. Snowflake connection ===================================

Write-Host ""
Write-Host "Snowflake connection" -ForegroundColor Cyan

$connToml = Join-Path $env:USERPROFILE ".snowflake\connections.toml"
$cfgToml  = Join-Path $env:USERPROFILE ".snowflake\config.toml"
$hasConfig = (Test-Path $connToml) -or (Test-Path $cfgToml) -or $env:SNOWFLAKE_HOST -or $env:SNOWFLAKE_ACCOUNT
Write-Result "Snowflake connection configured" $(if ($hasConfig) { "PASS" } else { "WARN" })

# === Summary ===================================================

Write-Host ""
Write-Host "==========================================="
$total = $Pass + $Fail + $Warn + $Skip
Write-Host "Results ($total tests): " -NoNewline
Write-Host "$Pass passed" -ForegroundColor Green -NoNewline
Write-Host ", " -NoNewline
if ($Fail -gt 0) { Write-Host "$Fail failed" -ForegroundColor Red -NoNewline }
else { Write-Host "0 failed" -NoNewline }
Write-Host ", " -NoNewline
Write-Host "$Warn warnings" -ForegroundColor Yellow -NoNewline
Write-Host ", " -NoNewline
Write-Host "$Skip skipped" -ForegroundColor DarkGray
Write-Host ""

if ($Fail -gt 0) {
    Write-Host "SOME TESTS FAILED -- review output above." -ForegroundColor Red
    exit 1
}
elseif ($Warn -gt 0) {
    Write-Host "All critical checks passed. Warnings are non-blocking." -ForegroundColor Yellow
    exit 0
}
else {
    Write-Host "All tests passed." -ForegroundColor Green
    exit 0
}
