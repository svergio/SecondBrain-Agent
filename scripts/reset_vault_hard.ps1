#Requires -Version 5.1
<#
.SYNOPSIS
  Hard reset Obsidian vault to empty agent scaffold (setup rollback).

.DESCRIPTION
  Removes agent content under {VAULT_ROOT}: raw, wiki, Research, MOCs, Projects, rag (including legacy rag/chroma),
  agent-logs, logs, .trash if present.
  Removes the entire Smart Connections directory (.smart-env): multi/, event_logs/, smart_env.json — then recreates
  an empty .smart-env folder so the plugin can rebuild after reopening Obsidian.
  Deletes loose *.md / *.canvas / *.mdc in the vault root (not inside subfolders). *.base files stay unless -PurgeBases.
  Optionally resets .obsidian/workspace.json and workspace-mobile.json so Obsidian does not keep tabs to deleted files
  (use -PreserveWorkspace to skip).
  Optionally clears SECOND_BRAIN_LOG_DIR when it points outside the vault (-ClearAgentLogs).
  Close Obsidian before -Force if Windows locks files under .smart-env or .obsidian.

.EXAMPLE
  .\scripts\reset_vault_hard.ps1 -WhatIf
  .\scripts\reset_vault_hard.ps1 -Force
  .\scripts\reset_vault_hard.ps1 -Force -ClearAgentLogs
  .\scripts\reset_vault_hard.ps1 -Force -PurgeBases
#>
param(
    [string]$VaultRoot = "",
    [switch]$ClearAgentLogs,
    [switch]$PreserveWorkspace,
    [switch]$PurgeBases,
    [switch]$Force,
    [switch]$WhatIf
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$dotenvPath = Join-Path $repoRoot ".env"
if (Test-Path -LiteralPath $dotenvPath) {
    Get-Content $dotenvPath -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $eq = $line.IndexOf("=")
        if ($eq -lt 1) { return }
        $name = $line.Substring(0, $eq).Trim()
        $value = $line.Substring($eq + 1).Trim().Trim('"').Trim("'")
        if (-not [Environment]::GetEnvironmentVariable($name, "Process")) {
            Set-Item -Path "Env:$name" -Value $value
        }
    }
}

function Resolve-VaultRoot {
    if ($VaultRoot) {
        return (Resolve-Path -LiteralPath $VaultRoot).Path
    }
    $envVault = $env:SECOND_BRAIN_VAULT_ROOT
    if ($envVault) {
        return (Resolve-Path -LiteralPath $envVault).Path
    }
    $localYaml = Join-Path $PSScriptRoot "..\config\paths.local.yaml"
    if (Test-Path -LiteralPath $localYaml) {
        $lines = Get-Content $localYaml -Encoding UTF8
        foreach ($line in $lines) {
            if ($line -match '^\s*vault_root:\s*(.+)\s*$') {
                $value = $Matches[1].Trim().Trim('"').Trim("'")
                if ($value) {
                    return (Resolve-Path -LiteralPath $value).Path
                }
            }
        }
    }
    throw "Set -VaultRoot or SECOND_BRAIN_VAULT_ROOT (see .env / config/paths.local.yaml)"
}

function Resolve-AgentLogDir {
    $envLog = $env:SECOND_BRAIN_LOG_DIR
    if (-not $envLog) { return $null }
    if (Test-Path -LiteralPath $envLog) {
        return (Resolve-Path -LiteralPath $envLog).Path
    }
    return $envLog
}

function Remove-TreeContents([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    Get-ChildItem -LiteralPath $Path -Force | ForEach-Object {
        if ($WhatIf) {
            Write-Host "WHATIF remove: $($_.FullName)"
        } else {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force
            Write-Host "Removed: $($_.FullName)"
        }
    }
}

function Remove-PathIfExists([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    if ($WhatIf) {
        Write-Host "WHATIF remove tree: $Path"
        return
    }
    Remove-Item -LiteralPath $Path -Recurse -Force
    Write-Host "Removed: $Path"
}

function Ensure-Dir([string]$Path) {
    if ($WhatIf) {
        Write-Host "WHATIF mkdir: $Path"
        return
    }
    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        Write-Host "Created: $Path"
    }
}

function Remove-LooseNotesAtVaultRoot([string]$VaultPath) {
    $extensions = @(".md", ".canvas", ".mdc")
    Get-ChildItem -LiteralPath $VaultPath -File -Force -ErrorAction SilentlyContinue | ForEach-Object {
        $ext = $_.Extension.ToLowerInvariant()
        if ($extensions -notcontains $ext) {
            return
        }
        if ($WhatIf) {
            Write-Host "WHATIF remove root file: $($_.FullName)"
        } else {
            Remove-Item -LiteralPath $_.FullName -Force
            Write-Host "Removed root file: $($_.FullName)"
        }
    }
}

$vault = Resolve-VaultRoot
$vaultNorm = $vault.TrimEnd('\', '/')
$logDir = if ($ClearAgentLogs) { Resolve-AgentLogDir } else { $null }
$logDirNorm = if ($logDir) { $logDir.TrimEnd('\', '/') } else { "" }

$wipeRelative = @(
    "raw",
    "wiki",
    "Research",
    "MOCs",
    "Projects",
    "rag",
    "agent-logs",
    "logs",
    ".trash"
)

Write-Host "Vault: $vault"
if ($logDir) { Write-Host "Agent logs (SECOND_BRAIN_LOG_DIR): $logDir" }
Write-Host "Smart Connections: removes entire .smart-env, then empty folder (full RAG reset)"
if ($PreserveWorkspace) { Write-Host "Obsidian workspace: preserved" }
else { Write-Host "Obsidian: workspace.json / workspace-mobile.json removed if present" }
Write-Host "Vault root: *.md, *.canvas, *.mdc removed (-PurgeBases also removes *.base)"
Write-Host "Tip: close Obsidian before -Force if file locks occur."
Write-Host ""

if (-not $Force -and -not $WhatIf) {
    Write-Host "This deletes vault data, Smart Connections index, and legacy rag/chroma. Re-run with -Force or -WhatIf."
    exit 1
}

foreach ($name in $wipeRelative) {
    $full = Join-Path $vault $name
    if ($logDirNorm -and $full.TrimEnd('\', '/') -eq $logDirNorm) {
        Write-Host "Skip wipe $name (same path as SECOND_BRAIN_LOG_DIR; use -ClearAgentLogs)"
        continue
    }
    Remove-TreeContents $full
}

$scaffold = @(
    "raw",
    "raw\incoming",
    "raw\incoming\processed",
    "raw\processed",
    "raw\system-scan",
    "wiki",
    "wiki\System",
    "wiki\System\JuryReports",
    "wiki\Archive",
    "Research",
    "MOCs",
    "Projects"
)

foreach ($rel in $scaffold) {
    Ensure-Dir (Join-Path $vault $rel)
}

Remove-LooseNotesAtVaultRoot $vault

if ($PurgeBases) {
    Get-ChildItem -LiteralPath $vault -File -Force -Filter "*.base" -ErrorAction SilentlyContinue | ForEach-Object {
        if ($WhatIf) {
            Write-Host "WHATIF remove base: $($_.FullName)"
        } else {
            Remove-Item -LiteralPath $_.FullName -Force
            Write-Host "Removed base: $($_.FullName)"
        }
    }
}

$smartEnvDir = Join-Path $vault ".smart-env"
Remove-PathIfExists $smartEnvDir
if ($WhatIf) {
    Write-Host "WHATIF mkdir: $smartEnvDir"
} else {
    New-Item -ItemType Directory -Path $smartEnvDir -Force | Out-Null
    Write-Host "Created empty: $smartEnvDir"
}

$obsidianDir = Join-Path $vault ".obsidian"
if (-not $PreserveWorkspace -and (Test-Path -LiteralPath $obsidianDir)) {
    foreach ($name in @("workspace.json", "workspace-mobile.json")) {
        $ws = Join-Path $obsidianDir $name
        if (Test-Path -LiteralPath $ws) {
            if ($WhatIf) {
                Write-Host "WHATIF remove: $ws"
            } else {
                Remove-Item -LiteralPath $ws -Force
                Write-Host "Removed (Obsidian recreates): $ws"
            }
        }
    }
}

if ($logDir) {
    if ($logDirNorm -and $vaultNorm -and $logDirNorm.StartsWith($vaultNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
        Write-Host "SECOND_BRAIN_LOG_DIR is under vault; already cleared with agent-logs/logs wipe if those paths match."
    }
    Remove-TreeContents $logDir
    Ensure-Dir $logDir
}

Write-Host ""
if ($WhatIf) {
    Write-Host "WhatIf complete. Run with -Force to apply."
} else {
    Write-Host "Hard reset complete. Open Obsidian on this vault (Smart Connections will rebuild .smart-env), then:"
    Write-Host "  python main.py --agent rag --mode index --reindex"
}
