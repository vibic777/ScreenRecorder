<#
.SYNOPSIS
Очищает только кэши и временные промежуточные артефакты ScreenRecorder.

.DESCRIPTION
Удаляет PyInstaller work-каталог build\ScreenRec, сгенерированные build\ScreenRec.spec
и build\screenrec.ico, dist-build, тестовый кэш pytest, Python __pycache__ и egg-info.
Сохраняет build\release-* с прошлыми сборками, весь dist, releases, .test-output с
записями и отчётами, виртуальные окружения, логи и пользовательские настройки.

.PARAMETER WhatIf
Показать список целей без удаления.

.PARAMETER Help
Показать эту справку. Также поддерживаются -h и --help.

.PARAMETER ExtraArgs
Служебный приёмник аргументов для поддержки --help; другие значения не поддерживаются.

.EXAMPLE
.\scripts\clean_artifacts.ps1 -WhatIf
Показывает точный список файлов и каталогов для очистки.

.EXAMPLE
.\scripts\clean_artifacts.ps1
Удаляет только перечисленные кэши и промежуточные артефакты.

.EXAMPLE
.\scripts\clean_artifacts.ps1 -h
Показывает справку, ничего не меняя.

.EXAMPLE
.\scripts\clean_artifacts.ps1 --help
Показывает справку, ничего не меняя.
#>
[CmdletBinding()]
param(
    [switch]$WhatIf,
    [Alias('h')]
    [switch]$Help,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'
if ($Help -or ($ExtraArgs -contains '--help') -or ($ExtraArgs -contains '-help')) {
    Get-Help -Name $MyInvocation.MyCommand.Path -Full
    exit 0
}
if ($ExtraArgs) {
    Write-Error "Неизвестный аргумент: $($ExtraArgs -join ' '). Используй -h или --help для справки."
    exit 2
}

$root = [System.IO.Path]::GetFullPath((Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path)
$targets = [System.Collections.Generic.List[string]]::new()
$explicitRelativeTargets = @(
    'build\ScreenRec',
    'build\ScreenRec.spec',
    'build\screenrec.ico',
    'dist-build'
)

foreach ($relativePath in $explicitRelativeTargets) {
    $path = [System.IO.Path]::GetFullPath((Join-Path $root $relativePath))
    if (-not $path.StartsWith($root + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Цель очистки выходит за пределы проекта: $path"
    }
    if (Test-Path -LiteralPath $path) { $targets.Add($path) }
}

$skipNames = @('.git', '.venv', '.venv-legacy', 'build', 'dist', 'releases', '.test-output', 'technical-debt', 'node_modules')
$cacheNames = @('__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache')
$stack = [System.Collections.Generic.Stack[string]]::new()
$stack.Push($root)
while ($stack.Count -gt 0) {
    $current = $stack.Pop()
    foreach ($directory in @(Get-ChildItem -LiteralPath $current -Directory -Force -ErrorAction SilentlyContinue)) {
        if ($skipNames -contains $directory.Name) { continue }
        if (($cacheNames -contains $directory.Name) -or $directory.Name.EndsWith('.egg-info')) {
            $targets.Add($directory.FullName)
            continue
        }
        $stack.Push($directory.FullName)
    }
}

$uniqueTargets = @($targets | Sort-Object -Unique)
$failures = 0
foreach ($target in $uniqueTargets) {
    $resolved = [System.IO.Path]::GetFullPath($target)
    if (-not $resolved.StartsWith($root + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Цель очистки выходит за пределы проекта: $resolved"
    }
    $relative = $resolved.Substring($root.Length).TrimStart('\', '/')
    if ($WhatIf) {
        Write-Host "[предпросмотр] $relative"
        continue
    }
    try {
        Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction Stop
        Write-Host "[удалено] $relative"
    }
    catch {
        $failures++
        Write-Warning "Не удалось удалить $relative`: $($_.Exception.Message)"
    }
}

if ($uniqueTargets.Count -eq 0) { Write-Host 'Очищать нечего.' }
Write-Host 'Сохранены: build/release-*, dist, releases, .test-output, окружения, логи и настройки.'
if ($failures -gt 0) { Write-Error "Не удалось удалить целей: $failures."; exit 1 }
