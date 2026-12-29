param(
    [string]$InstallRoot = '',
    [string]$ArchivePath = ''
)

$scriptMarker = 'BTC_LIQUIDITY_HUNTER_UPDATER_V2'
$scriptBuildMarker = 'BTC_LIQUIDITY_HUNTER_UPDATER_V3'
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

if ([string]::IsNullOrWhiteSpace($InstallRoot)) {
    $InstallRoot = (Get-Location).Path
}
$root = [IO.Path]::GetFullPath($InstallRoot)
if (-not (Test-Path -LiteralPath $root -PathType Container)) {
    throw ('Install folder does not exist: ' + $root)
}

Write-Host ('Target install folder: ' + $root) -ForegroundColor Cyan
Write-Host ('Updater build: ' + $scriptBuildMarker) -ForegroundColor Cyan

$workRoot = Join-Path $env:TEMP ('BTC_Liquidity_Hunter_Update_' + [guid]::NewGuid().ToString('N'))
$extractRoot = Join-Path $workRoot 'extract'
$stageRoot = Join-Path $workRoot 'stage'
$archive = $ArchivePath
$backupDir = $null
$changed = New-Object System.Collections.Generic.List[object]
$exitCode = 0

try {
    New-Item -ItemType Directory -Path $workRoot -Force | Out-Null

    # Refuse to replace files while this installation is still running.
    try {
        $running = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.Name -in @('python.exe', 'pythonw.exe', 'py.exe') -and
            $_.CommandLine -and
            $_.CommandLine.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            $_.CommandLine -match 'btc_liquidity_hunter_1_0\.py'
        })
    } catch {
        throw ('Could not verify whether the app is closed. Close BTC Liquidity Hunter and retry. Details: ' + $_.Exception.Message)
    }
    if ($running.Count -gt 0) {
        throw 'BTC Liquidity Hunter is running. Close the app before updating.'
    }

    if ([string]::IsNullOrWhiteSpace($archive)) {
        $archive = Join-Path $workRoot 'repository.zip'
        $headers = @{
            'Cache-Control' = 'no-cache'
            'Pragma' = 'no-cache'
            'User-Agent' = 'BTC-Liquidity-Hunter-Updater'
        }
        $nonce = [guid]::NewGuid().ToString('N')
        $urls = @(
            ('https://codeload.github.com/dkmbm11-pixel/2/zip/refs/heads/main?nocache=' + $nonce),
            ('https://github.com/dkmbm11-pixel/2/archive/refs/heads/main.zip?nocache=' + $nonce)
        )
        $downloaded = $false
        foreach ($url in $urls) {
            try {
                Write-Host 'Downloading one consistent repository snapshot...'
                Invoke-WebRequest -UseBasicParsing -Uri $url -Headers $headers -OutFile $archive -TimeoutSec 120
                if ((Test-Path -LiteralPath $archive) -and (Get-Item -LiteralPath $archive).Length -gt 10000) {
                    $downloaded = $true
                    break
                }
                throw 'Repository archive is empty or unexpectedly small.'
            } catch {
                Write-Warning ('Archive source failed: ' + $_.Exception.Message)
                if (Test-Path -LiteralPath $archive) {
                    Remove-Item -LiteralPath $archive -Force
                }
            }
        }
        if (-not $downloaded) {
            throw 'Could not download the repository archive from GitHub.'
        }
    } elseif (-not (Test-Path -LiteralPath $archive -PathType Leaf)) {
        throw ('Bootstrap archive does not exist: ' + $archive)
    }

    if (-not (Test-Path -LiteralPath $extractRoot)) {
        New-Item -ItemType Directory -Path $extractRoot -Force | Out-Null
    }
    Expand-Archive -LiteralPath $archive -DestinationPath $extractRoot -Force
    $sourceFolders = @(Get-ChildItem -LiteralPath $extractRoot -Directory)
    if ($sourceFolders.Count -ne 1) {
        throw 'GitHub archive has an unexpected folder structure.'
    }
    $sourceRoot = $sourceFolders[0].FullName

    $manifestPath = Join-Path $sourceRoot 'update_manifest.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw 'update_manifest.json is missing from the repository archive.'
    }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.schema_version -ne 1) {
        throw 'Unsupported update manifest version.'
    }

    $payloadFiles = @($manifest.payload_files | ForEach-Object { [string]$_ })
    $pythonFiles = @($manifest.python_files | ForEach-Object { [string]$_ })
    if ($payloadFiles.Count -lt 8 -or $pythonFiles.Count -lt 1) {
        throw 'Update manifest is incomplete.'
    }
    $uniquePayload = @($payloadFiles | Sort-Object -Unique)
    if ($uniquePayload.Count -ne $payloadFiles.Count) {
        throw 'Update manifest contains duplicate file names.'
    }
    if ($payloadFiles -notcontains [string]$manifest.app_entry) {
        throw 'Application entry point is not in the update payload.'
    }
    if ($payloadFiles -notcontains [string]$manifest.test_entry) {
        throw 'Self-test entry point is not in the update payload.'
    }

    foreach ($relative in $payloadFiles) {
        if ([IO.Path]::GetFileName($relative) -ne $relative -or
            $relative -match '[/\\]' -or
            [string]::IsNullOrWhiteSpace($relative)) {
            throw ('Unsafe path in update manifest: ' + $relative)
        }
        $source = Join-Path $sourceRoot $relative
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw ('Required update file is missing: ' + $relative)
        }
        if ((Get-Item -LiteralPath $source).Length -le 0) {
            throw ('Required update file is empty: ' + $relative)
        }
    }
    foreach ($relative in $pythonFiles) {
        if ($payloadFiles -notcontains $relative) {
            throw ('Python validation file is not in payload: ' + $relative)
        }
    }

    $appSource = Get-Content -LiteralPath (Join-Path $sourceRoot $manifest.app_entry) -Raw -Encoding UTF8
    foreach ($forbidden in @('coinglass.com', 'CoinGlassBrowserFeed', 'LiquidityHeatmap/BTC')) {
        if ($appSource.IndexOf($forbidden, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
            throw ('The downloaded app contains retired integration code: ' + $forbidden)
        }
    }

    # Prefer the exact interpreter selected by the BAT launcher.
    $pythonCommand = $null
    $pythonPrefix = @()
    $pythonDiagnostics = New-Object System.Collections.Generic.List[string]
    $launcherCandidates = @()
    $executableCandidates = @()
    $environmentPython = [string]$env:BTC_LH_PYTHON_EXE
    if (-not [string]::IsNullOrWhiteSpace($environmentPython)) {
        if (Test-Path -LiteralPath $environmentPython -PathType Leaf) {
            # The BAT launcher has already verified this exact executable is 64-bit Python 3.11-3.14.
            # Do not re-probe it through PowerShell; some Windows Python launcher configurations
            # return a misleading native exit code after PowerShell stream redirection.
            $pythonCommand = $environmentPython
            Write-Host ('Accepted launcher-verified Python: ' + $pythonCommand) -ForegroundColor Cyan
        } else {
            $pythonDiagnostics.Add(($environmentPython + ' does not exist.'))
        }
    }

    # Trust the standard python.org install directory for a supported version.
    # The selected interpreter is then validated by the real py_compile step before any files change.
    if (-not $pythonCommand) {
        foreach ($versionFolder in @('Python314', 'Python313', 'Python312', 'Python311')) {
            foreach ($baseDirectory in @(
                (Join-Path $env:LOCALAPPDATA 'Programs\Python'),
                $env:ProgramFiles,
                $env:ProgramW6432
            )) {
                if ($baseDirectory) {
                    foreach ($folderName in @($versionFolder, ($versionFolder + '-64'))) {
                        $standardCandidate = Join-Path (Join-Path $baseDirectory $folderName) 'python.exe'
                        if (Test-Path -LiteralPath $standardCandidate -PathType Leaf) {
                            $pythonCommand = $standardCandidate
                            $pythonPrefix = @()
                            Write-Host ('Selected supported Python install path: ' + $pythonCommand) -ForegroundColor Cyan
                            break
                        }
                    }
                }
                if ($pythonCommand) { break }
            }
            if ($pythonCommand) { break }
        }
    }

    foreach ($commandName in @('py', 'py.exe')) {
        try {
            $commands = @(Get-Command $commandName -All -ErrorAction SilentlyContinue)
            foreach ($command in $commands) {
                if ($command.CommandType -eq 'Application' -and $command.Source) {
                    if ($launcherCandidates -notcontains $command.Source) {
                        $launcherCandidates += $command.Source
                    }
                }
            }
        } catch {}
        try {
            $whereResults = @(where.exe $commandName 2>$null)
            foreach ($candidate in $whereResults) {
                if ($candidate -and (Test-Path -LiteralPath $candidate) -and
                    $launcherCandidates -notcontains $candidate) {
                    $launcherCandidates += $candidate
                }
            }
        } catch {}
    }

    if (-not $pythonCommand) {
        foreach ($launcher in $launcherCandidates) {
            foreach ($version in @('3.14', '3.13', '3.12', '3.11')) {
                $versionArg = '-' + $version
                try {
                    & $launcher $versionArg -c 'import struct,sys; raise SystemExit(0 if struct.calcsize("P")==8 and (3,11)<=sys.version_info[:2]<(3,15) else 1)' *> $null
                    if ($LASTEXITCODE -eq 0) {
                        $pythonCommand = $launcher
                        $pythonPrefix = @($versionArg)
                        break
                    }
                } catch {}
            }
            if ($pythonCommand) { break }
        }
    }

    foreach ($commandName in @('python', 'python.exe', 'python3', 'python3.exe')) {
        try {
            $commands = @(Get-Command $commandName -All -ErrorAction SilentlyContinue)
            foreach ($command in $commands) {
                if ($command.CommandType -eq 'Application' -and $command.Source -and
                    $executableCandidates -notcontains $command.Source) {
                    $executableCandidates += $command.Source
                }
            }
        } catch {}
        try {
            $whereResults = @(where.exe $commandName 2>$null)
            foreach ($candidate in $whereResults) {
                if ($candidate -and (Test-Path -LiteralPath $candidate) -and
                    $executableCandidates -notcontains $candidate) {
                    $executableCandidates += $candidate
                }
            }
        } catch {}
    }

    # Select Python 3.13 (or another supported install) by its detected path.
    # The real py_compile call below validates that the selected executable can run.
    if (-not $pythonCommand) {
        foreach ($versionFolder in @('Python313', 'Python312', 'Python314', 'Python311')) {
            $versionPath = '\' + $versionFolder.ToLowerInvariant() + '\'
            $versionPath64 = '\' + $versionFolder.ToLowerInvariant() + '-64\'
            foreach ($candidate in $executableCandidates) {
                $lowerCandidate = $candidate.ToLowerInvariant()
                if (($lowerCandidate.Contains($versionPath) -or $lowerCandidate.Contains($versionPath64)) -and
                    $lowerCandidate.EndsWith('\python.exe') -and
                    (Test-Path -LiteralPath $candidate -PathType Leaf)) {
                    $pythonCommand = $candidate
                    $pythonPrefix = @()
                    Write-Host ('Selected Python by detected install path: ' + $pythonCommand) -ForegroundColor Cyan
                    break
                }
            }
            if ($pythonCommand) { break }
        }
    }
    # Include per-user and machine-wide Python registry registrations.
    foreach ($registryRoot in @(
        'HKCU:\Software\Python\PythonCore',
        'HKLM:\Software\Python\PythonCore',
        'HKLM:\Software\WOW6432Node\Python\PythonCore'
    )) {
        try {
            if (Test-Path -LiteralPath $registryRoot) {
                foreach ($versionKey in @(Get-ChildItem -LiteralPath $registryRoot -ErrorAction SilentlyContinue)) {
                    $installKey = Join-Path $versionKey.PSPath 'InstallPath'
                    if (Test-Path -LiteralPath $installKey) {
                        $installItem = Get-Item -LiteralPath $installKey -ErrorAction SilentlyContinue
                        if ($installItem) {
                            $registeredExe = [string]$installItem.GetValue('ExecutablePath')
                            if (-not $registeredExe) {
                                $registeredDir = [string]$installItem.GetValue('')
                                if ($registeredDir) {
                                    $registeredExe = Join-Path $registeredDir 'python.exe'
                                }
                            }
                            if ($registeredExe -and (Test-Path -LiteralPath $registeredExe) -and
                                $executableCandidates -notcontains $registeredExe) {
                                $executableCandidates += $registeredExe
                            }
                        }
                    }
                }
            }
        } catch {}
    }

    # Include standard python.org install directories even when PATH was not updated.
    foreach ($baseDirectory in @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python'),
        $env:ProgramFiles,
        $env:ProgramW6432
    )) {
        if ($baseDirectory -and (Test-Path -LiteralPath $baseDirectory)) {
            foreach ($version in @('311', '312', '313', '314')) {
                foreach ($folderName in @('Python' + $version, 'Python' + $version + '-64')) {
                    $candidate = Join-Path (Join-Path $baseDirectory $folderName) 'python.exe'
                    if ((Test-Path -LiteralPath $candidate) -and
                        $executableCandidates -notcontains $candidate) {
                        $executableCandidates += $candidate
                    }
                }
            }
        }
    }

    if (-not $pythonCommand) {
        foreach ($pythonExe in $executableCandidates) {
            try {
                & $pythonExe -c 'import struct,sys; raise SystemExit(0 if struct.calcsize("P")==8 and (3,11)<=sys.version_info[:2]<(3,15) else 1)' *> $null
                if ($LASTEXITCODE -eq 0) {
                    $pythonCommand = $pythonExe
                    $pythonPrefix = @()
                    break
                } else {
                    $pythonDiagnostics.Add(($pythonExe + ' is not Python 3.11-3.14 64-bit.'))
                }
            } catch {
                $pythonDiagnostics.Add(($pythonExe + ' could not be started.'))
            }
        }
    }

    if (-not $pythonCommand) {
        $foundCommands = @($launcherCandidates + $executableCandidates | Sort-Object -Unique)
        if ($foundCommands.Count -gt 0) {
            $foundText = $foundCommands -join '; '
        } else {
            $foundText = 'No py/python executable was found on PATH or in common install locations.'
        }
        throw ('No suitable Python runtime found. Required: Python 3.11-3.14, 64-bit. Detected: ' + $foundText + ' Install Python 3.12 or 3.13 (64-bit) with Tcl/Tk, then retry.')
    }

    $runtimeLabel = $pythonCommand
    if ($pythonPrefix.Count -gt 0) { $runtimeLabel += ' ' + ($pythonPrefix -join ' ') }
    Write-Host ('Using Python runtime: ' + $runtimeLabel) -ForegroundColor Cyan

    New-Item -ItemType Directory -Path $stageRoot -Force | Out-Null
    foreach ($relative in $payloadFiles) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot $relative) -Destination (Join-Path $stageRoot $relative) -Force
    }

    $pythonPaths = @($pythonFiles | ForEach-Object { Join-Path $stageRoot $_ })
    $compileArgs = @()
    $compileArgs += $pythonPrefix
    $compileArgs += @('-m', 'py_compile')
    $compileArgs += $pythonPaths
    Write-Host 'Checking Python syntax before installing...'
    & $pythonCommand @compileArgs
    if ($LASTEXITCODE -ne 0) {
        throw 'Python syntax validation failed. No application files were changed.'
    }

    # Run the offline test suite when the existing Python environment has runtime dependencies.
    $dependencyArgs = @()
    $dependencyArgs += $pythonPrefix
    $dependencyArgs += @('-c', 'import tkinter,websocket')
    & $pythonCommand @dependencyArgs *> $null
    if ($LASTEXITCODE -eq 0) {
        Write-Host 'Running offline self-tests before installing...'
        Push-Location $stageRoot
        try {
            $testArgs = @()
            $testArgs += $pythonPrefix
            $testArgs += @('-m', 'unittest', '-q', 'self_test')
            & $pythonCommand @testArgs
            if ($LASTEXITCODE -ne 0) {
                throw 'Offline self-tests failed. No application files were changed.'
            }
        } finally {
            Pop-Location
        }
    } else {
        Write-Warning 'Local self-tests skipped because tkinter or websocket-client is not installed. Python syntax validation passed.'
    }

    $backupRoot = Join-Path $root 'update_backups'
    New-Item -ItemType Directory -Path $backupRoot -Force | Out-Null
    $backupDir = Join-Path $backupRoot (Get-Date -Format 'yyyyMMdd_HHmmss_fff')
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null

    # Stage each replacement on the same drive as the destination, then keep a restorable copy.
    foreach ($relative in $payloadFiles) {
        $source = Join-Path $stageRoot $relative
        $target = Join-Path $root $relative
        $tempTarget = $target + '.update.tmp'
        $backup = Join-Path $backupDir $relative
        $hadOriginal = Test-Path -LiteralPath $target -PathType Leaf
        $record = [pscustomobject]@{
            Target = $target
            TempTarget = $tempTarget
            Backup = $backup
            HadOriginal = $hadOriginal
            File = $relative
        }
        $changed.Add($record)
        if ($hadOriginal) {
            Copy-Item -LiteralPath $target -Destination $backup -Force
        }
        Copy-Item -LiteralPath $source -Destination $tempTarget -Force
        Move-Item -LiteralPath $tempTarget -Destination $target -Force
    }

    # Verify every installed payload file after replacement.
    foreach ($relative in $payloadFiles) {
        $target = Join-Path $root $relative
        if (-not (Test-Path -LiteralPath $target -PathType Leaf) -or
            (Get-Item -LiteralPath $target).Length -le 0) {
            throw ('Installed file validation failed: ' + $relative)
        }
    }

    # Retain the three latest rollback folders.
    $oldBackups = @(Get-ChildItem -LiteralPath $backupRoot -Directory | Sort-Object LastWriteTime -Descending | Select-Object -Skip 3)
    foreach ($oldBackup in $oldBackups) {
        Remove-Item -LiteralPath $oldBackup.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }

    # Stop only Chromium processes launched with the retired dedicated CoinGlass profile.
    try {
        $legacyBrowserProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.Name -in @('chrome.exe', 'msedge.exe', 'chromium.exe') -and
            $_.CommandLine -and
            $_.CommandLine.IndexOf('coinglass_browser_profile', [StringComparison]::OrdinalIgnoreCase) -ge 0
        })
        foreach ($browserProcess in $legacyBrowserProcesses) {
            try {
                Stop-Process -Id $browserProcess.ProcessId -Force -ErrorAction Stop
            } catch {
                Write-Warning ('Could not close retired browser PID ' + $browserProcess.ProcessId + ': ' + $_.Exception.Message)
            }
        }
    } catch {
        Write-Warning ('Could not inspect retired browser processes: ' + $_.Exception.Message)
    }

    # Remove only retired project integrations after a successful install.
    foreach ($obsoleteName in @('coinglass_browser.py', 'wall_events.py')) {
        $obsoletePath = Join-Path $root $obsoleteName
        if (Test-Path -LiteralPath $obsoletePath -PathType Leaf) {
            Remove-Item -LiteralPath $obsoletePath -Force -ErrorAction SilentlyContinue
        }
    }
    $profileRoot = $env:LOCALAPPDATA
    if ($profileRoot) {
        $profilePath = Join-Path $profileRoot 'BTC_Liquidity_Hunter\coinglass_browser_profile'
        if (Test-Path -LiteralPath $profilePath -PathType Container) {
            Remove-Item -LiteralPath $profilePath -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    Write-Host 'UPDATE COMPLETED SUCCESSFULLY' -ForegroundColor Green
    Write-Host ('Backup saved to: ' + $backupDir) -ForegroundColor Cyan
} catch {
    $exitCode = 1
    Write-Host ('UPDATE FAILED: ' + $_.Exception.Message) -ForegroundColor Red
    if ($changed.Count -gt 0) {
        Write-Warning 'Restoring the previous application files...'
        for ($index = $changed.Count - 1; $index -ge 0; $index--) {
            $record = $changed[$index]
            try {
                if ($record.HadOriginal -and (Test-Path -LiteralPath $record.Backup -PathType Leaf)) {
                    Copy-Item -LiteralPath $record.Backup -Destination $record.Target -Force
                } elseif (-not $record.HadOriginal -and (Test-Path -LiteralPath $record.Target -PathType Leaf)) {
                    Remove-Item -LiteralPath $record.Target -Force
                }
                if (Test-Path -LiteralPath $record.TempTarget) {
                    Remove-Item -LiteralPath $record.TempTarget -Force
                }
            } catch {
                Write-Warning ('Rollback failed for ' + $record.File + ': ' + $_.Exception.Message)
            }
        }
        Write-Host 'Rollback attempted. Check update_backups if manual recovery is needed.' -ForegroundColor Yellow
    }
} finally {
    if ($workRoot -and (Test-Path -LiteralPath $workRoot -PathType Container)) {
        Remove-Item -LiteralPath $workRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $exitCode

                if ($candidate -match $pattern -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
                    $pythonCommand = $candidate
                    $pythonPrefix = @()
                    Write-Host ('Selected supported Python from detected executable list: ' + $pythonCommand) -ForegroundColor Cyan
                    break
                }
            }
            if ($pythonCommand) { break }
        }
    }

    foreach ($commandName in @('python', 'python.exe', 'python3', 'python3.exe')) {
        try {
            $commands = @(Get-Command $commandName -All -ErrorAction SilentlyContinue)
            foreach ($command in $commands) {
                if ($command.CommandType -eq 'Application' -and $command.Source -and
                    $executableCandidates -notcontains $command.Source) {
                    $executableCandidates += $command.Source
                }
            }
        } catch {}
        try {
            $whereResults = @(where.exe $commandName 2>$null)
            foreach ($candidate in $whereResults) {
                if ($candidate -and (Test-Path -LiteralPath $candidate) -and
                    $executableCandidates -notcontains $candidate) {
                    $executableCandidates += $candidate
                }
            }
        } catch {}
    }

    # Include per-user and machine-wide Python registry registrations.
    foreach ($registryRoot in @(
        'HKCU:\Software\Python\PythonCore',
        'HKLM:\Software\Python\PythonCore',
        'HKLM:\Software\WOW6432Node\Python\PythonCore'
    )) {
        try {
            if (Test-Path -LiteralPath $registryRoot) {
                foreach ($versionKey in @(Get-ChildItem -LiteralPath $registryRoot -ErrorAction SilentlyContinue)) {
                    $installKey = Join-Path $versionKey.PSPath 'InstallPath'
                    if (Test-Path -LiteralPath $installKey) {
                        $installItem = Get-Item -LiteralPath $installKey -ErrorAction SilentlyContinue
                        if ($installItem) {
                            $registeredExe = [string]$installItem.GetValue('ExecutablePath')
                            if (-not $registeredExe) {
                                $registeredDir = [string]$installItem.GetValue('')
                                if ($registeredDir) {
                                    $registeredExe = Join-Path $registeredDir 'python.exe'
                                }
                            }
                            if ($registeredExe -and (Test-Path -LiteralPath $registeredExe) -and
                                $executableCandidates -notcontains $registeredExe) {
                                $executableCandidates += $registeredExe
                            }
                        }
                    }
                }
            }
        } catch {}
    }

    # Include standard python.org install directories even when PATH was not updated.
    foreach ($baseDirectory in @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python'),
        $env:ProgramFiles,
        $env:ProgramW6432
    )) {
        if ($baseDirectory -and (Test-Path -LiteralPath $baseDirectory)) {
            foreach ($version in @('311', '312', '313', '314')) {
                foreach ($folderName in @('Python' + $version, 'Python' + $version + '-64')) {
                    $candidate = Join-Path (Join-Path $baseDirectory $folderName) 'python.exe'
                    if ((Test-Path -LiteralPath $candidate) -and
                        $executableCandidates -notcontains $candidate) {
                        $executableCandidates += $candidate
                    }
                }
            }
        }
    }

    if (-not $pythonCommand) {
        foreach ($pythonExe in $executableCandidates) {
            try {
                & $pythonExe -c 'import struct,sys; raise SystemExit(0 if struct.calcsize("P")==8 and (3,11)<=sys.version_info[:2]<(3,15) else 1)' *> $null
                if ($LASTEXITCODE -eq 0) {
                    $pythonCommand = $pythonExe
                    $pythonPrefix = @()
                    break
                } else {
                    $pythonDiagnostics.Add(($pythonExe + ' is not Python 3.11-3.14 64-bit.'))
                }
            } catch {
                $pythonDiagnostics.Add(($pythonExe + ' could not be started.'))
            }
        }
    }

    if (-not $pythonCommand) {
        $foundCommands = @($launcherCandidates + $executableCandidates | Sort-Object -Unique)
        if ($foundCommands.Count -gt 0) {
            $foundText = $foundCommands -join '; '
        } else {
            $foundText = 'No py/python executable was found on PATH or in common install locations.'
        }
        throw ('No suitable Python runtime found. Required: Python 3.11-3.14, 64-bit. Detected: ' + $foundText + ' Install Python 3.12 or 3.13 (64-bit) with Tcl/Tk, then retry.')
    }

    $runtimeLabel = $pythonCommand
    if ($pythonPrefix.Count -gt 0) { $runtimeLabel += ' ' + ($pythonPrefix -join ' ') }
    Write-Host ('Using Python runtime: ' + $runtimeLabel) -ForegroundColor Cyan

    New-Item -ItemType Directory -Path $stageRoot -Force | Out-Null
    foreach ($relative in $payloadFiles) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot $relative) -Destination (Join-Path $stageRoot $relative) -Force
    }

    $pythonPaths = @($pythonFiles | ForEach-Object { Join-Path $stageRoot $_ })
    $compileArgs = @()
    $compileArgs += $pythonPrefix
    $compileArgs += @('-m', 'py_compile')
    $compileArgs += $pythonPaths
    Write-Host 'Checking Python syntax before installing...'
    & $pythonCommand @compileArgs
    if ($LASTEXITCODE -ne 0) {
        throw 'Python syntax validation failed. No application files were changed.'
    }

    # Run the offline test suite when the existing Python environment has runtime dependencies.
    $dependencyArgs = @()
    $dependencyArgs += $pythonPrefix
    $dependencyArgs += @('-c', 'import tkinter,websocket')
    & $pythonCommand @dependencyArgs *> $null
    if ($LASTEXITCODE -eq 0) {
        Write-Host 'Running offline self-tests before installing...'
        Push-Location $stageRoot
        try {
            $testArgs = @()
            $testArgs += $pythonPrefix
            $testArgs += @('-m', 'unittest', '-q', 'self_test')
            & $pythonCommand @testArgs
            if ($LASTEXITCODE -ne 0) {
                throw 'Offline self-tests failed. No application files were changed.'
            }
        } finally {
            Pop-Location
        }
    } else {
        Write-Warning 'Local self-tests skipped because tkinter or websocket-client is not installed. Python syntax validation passed.'
    }

    $backupRoot = Join-Path $root 'update_backups'
    New-Item -ItemType Directory -Path $backupRoot -Force | Out-Null
    $backupDir = Join-Path $backupRoot (Get-Date -Format 'yyyyMMdd_HHmmss_fff')
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null

    # Stage each replacement on the same drive as the destination, then keep a restorable copy.
    foreach ($relative in $payloadFiles) {
        $source = Join-Path $stageRoot $relative
        $target = Join-Path $root $relative
        $tempTarget = $target + '.update.tmp'
        $backup = Join-Path $backupDir $relative
        $hadOriginal = Test-Path -LiteralPath $target -PathType Leaf
        $record = [pscustomobject]@{
            Target = $target
            TempTarget = $tempTarget
            Backup = $backup
            HadOriginal = $hadOriginal
            File = $relative
        }
        $changed.Add($record)
        if ($hadOriginal) {
            Copy-Item -LiteralPath $target -Destination $backup -Force
        }
        Copy-Item -LiteralPath $source -Destination $tempTarget -Force
        Move-Item -LiteralPath $tempTarget -Destination $target -Force
    }

    # Verify every installed payload file after replacement.
    foreach ($relative in $payloadFiles) {
        $target = Join-Path $root $relative
        if (-not (Test-Path -LiteralPath $target -PathType Leaf) -or
            (Get-Item -LiteralPath $target).Length -le 0) {
            throw ('Installed file validation failed: ' + $relative)
        }
    }

    # Retain the three latest rollback folders.
    $oldBackups = @(Get-ChildItem -LiteralPath $backupRoot -Directory | Sort-Object LastWriteTime -Descending | Select-Object -Skip 3)
    foreach ($oldBackup in $oldBackups) {
        Remove-Item -LiteralPath $oldBackup.FullName -Recurse -Force -ErrorAction SilentlyContinue
    }

    # Stop only Chromium processes launched with the retired dedicated CoinGlass profile.
    try {
        $legacyBrowserProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.Name -in @('chrome.exe', 'msedge.exe', 'chromium.exe') -and
            $_.CommandLine -and
            $_.CommandLine.IndexOf('coinglass_browser_profile', [StringComparison]::OrdinalIgnoreCase) -ge 0
        })
        foreach ($browserProcess in $legacyBrowserProcesses) {
            try {
                Stop-Process -Id $browserProcess.ProcessId -Force -ErrorAction Stop
            } catch {
                Write-Warning ('Could not close retired browser PID ' + $browserProcess.ProcessId + ': ' + $_.Exception.Message)
            }
        }
    } catch {
        Write-Warning ('Could not inspect retired browser processes: ' + $_.Exception.Message)
    }

    # Remove only retired project integrations after a successful install.
    foreach ($obsoleteName in @('coinglass_browser.py', 'wall_events.py')) {
        $obsoletePath = Join-Path $root $obsoleteName
        if (Test-Path -LiteralPath $obsoletePath -PathType Leaf) {
            Remove-Item -LiteralPath $obsoletePath -Force -ErrorAction SilentlyContinue
        }
    }
    $profileRoot = $env:LOCALAPPDATA
    if ($profileRoot) {
        $profilePath = Join-Path $profileRoot 'BTC_Liquidity_Hunter\coinglass_browser_profile'
        if (Test-Path -LiteralPath $profilePath -PathType Container) {
            Remove-Item -LiteralPath $profilePath -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    Write-Host 'UPDATE COMPLETED SUCCESSFULLY' -ForegroundColor Green
    Write-Host ('Backup saved to: ' + $backupDir) -ForegroundColor Cyan
} catch {
    $exitCode = 1
    Write-Host ('UPDATE FAILED: ' + $_.Exception.Message) -ForegroundColor Red
    if ($changed.Count -gt 0) {
        Write-Warning 'Restoring the previous application files...'
        for ($index = $changed.Count - 1; $index -ge 0; $index--) {
            $record = $changed[$index]
            try {
                if ($record.HadOriginal -and (Test-Path -LiteralPath $record.Backup -PathType Leaf)) {
                    Copy-Item -LiteralPath $record.Backup -Destination $record.Target -Force
                } elseif (-not $record.HadOriginal -and (Test-Path -LiteralPath $record.Target -PathType Leaf)) {
                    Remove-Item -LiteralPath $record.Target -Force
                }
                if (Test-Path -LiteralPath $record.TempTarget) {
                    Remove-Item -LiteralPath $record.TempTarget -Force
                }
            } catch {
                Write-Warning ('Rollback failed for ' + $record.File + ': ' + $_.Exception.Message)
            }
        }
        Write-Host 'Rollback attempted. Check update_backups if manual recovery is needed.' -ForegroundColor Yellow
    }
} finally {
    if ($workRoot -and (Test-Path -LiteralPath $workRoot -PathType Container)) {
        Remove-Item -LiteralPath $workRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
exit $exitCode
