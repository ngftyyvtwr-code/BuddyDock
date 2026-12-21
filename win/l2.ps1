param(
    [Parameter(Mandatory = $true)][string]$PayloadFile,
    [Parameter(Mandatory = $true)][string]$ResultFile
)

$ErrorActionPreference = 'Stop'
$result = @{ ok = $false; error = '' }

function Write-ResultFile {
    param([hashtable]$Data)
    $json = $Data | ConvertTo-Json -Depth 6 -Compress
    [IO.File]::WriteAllText($ResultFile, $json, (New-Object System.Text.UTF8Encoding($false)))
}

function Get-RandomIndex {
    param($Rng, [int]$Max)
    $bytes = New-Object byte[] 4
    $Rng.GetBytes($bytes)
    $value = [BitConverter]::ToUInt32($bytes, 0)
    return [int]($value % $Max)
}

function New-RandomPassword {
    $sets = @(
        'ABCDEFGHJKLMNPQRSTUVWXYZ',
        'abcdefghijkmnopqrstuvwxyz',
        '23456789',
        '!@#%+=?'
    )
    $all = ($sets -join '')
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $chars = New-Object System.Collections.Generic.List[char]
    foreach ($set in $sets) {
        $chars.Add($set[(Get-RandomIndex -Rng $rng -Max $set.Length)])
    }
    while ($chars.Count -lt 24) {
        $chars.Add($all[(Get-RandomIndex -Rng $rng -Max $all.Length)])
    }
    for ($i = $chars.Count - 1; $i -gt 0; $i--) {
        $j = Get-RandomIndex -Rng $rng -Max ($i + 1)
        $tmp = $chars[$i]
        $chars[$i] = $chars[$j]
        $chars[$j] = $tmp
    }
    $rng.Dispose()
    return (-join $chars)
}

function Protect-Secret {
    param([string]$PlainText, [string]$Path)
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    $bytes = [Text.Encoding]::UTF8.GetBytes($PlainText)
    $blob = [Security.Cryptography.ProtectedData]::Protect(
        $bytes, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
    [IO.File]::WriteAllBytes($Path, $blob)
    & icacls.exe $Path /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' /Q | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw '无法设置凭据文件权限'
    }
}

function Unprotect-Secret {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        throw '未找到隔离槽凭据，请先重新准备隔离环境'
    }
    $blob = [IO.File]::ReadAllBytes($Path)
    $bytes = [Security.Cryptography.ProtectedData]::Unprotect(
        $blob, $null, [Security.Cryptography.DataProtectionScope]::LocalMachine)
    return [Text.Encoding]::UTF8.GetString($bytes)
}

function Copy-AppDirectory {
    param([string]$Source, [string]$Destination)
    if (-not (Test-Path -LiteralPath $Source)) {
        throw "来源目录不存在：$Source"
    }
    & robocopy.exe $Source $Destination /E /COPY:DAT /DCOPY:DAT /R:1 /W:1 /MT:16 /NFL /NDL /NJH /NJS /NP | Out-Null
    $code = $LASTEXITCODE
    $global:LASTEXITCODE = 0
    if ($code -ge 8) {
        throw "复制程序目录失败（robocopy 退出码 $code）"
    }
}

function Stop-UserProcesses {
    param([string]$UserName)
    $count = 0
    try {
        $procs = Get-Process -IncludeUserName -ErrorAction Stop
        foreach ($p in $procs) {
            if ($p.UserName -and (($p.UserName -split '\\')[-1] -eq $UserName)) {
                Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
                $count++
            }
        }
        return $count
    } catch {
        # 回退到 CIM 逐个读取所有者
    }
    $all = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    foreach ($proc in $all) {
        $owner = Invoke-CimMethod -InputObject $proc -MethodName GetOwner -ErrorAction SilentlyContinue
        if ($owner -and $owner.User -eq $UserName) {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
            $count++
        }
    }
    return $count
}

function Get-UserSid {
    param([string]$UserName)
    try {
        $account = New-Object System.Security.Principal.NTAccount($env:COMPUTERNAME, $UserName)
        return $account.Translate([System.Security.Principal.SecurityIdentifier]).Value
    } catch {
        return ''
    }
}

function Add-HostRootListAce {
    # 仅给宿主目录本身添加一条「不继承」的 RX ACE，让隔离用户能列举并进入桌面/文档等子目录。
    # 用 SetFileSecurity 直接写 DACL（不会像 icacls 那样触发整棵用户目录树的继承传播），瞬间完成。
    param([string]$Path, [string]$UserName)
    if (-not ('BuddyDockNativeSec' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class BuddyDockNativeSec {
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool ConvertStringSecurityDescriptorToSecurityDescriptorW(string sddl, uint rev, out IntPtr sd, out uint size);
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool SetFileSecurityW(string path, uint info, IntPtr sd);
    [DllImport("kernel32.dll")]
    public static extern IntPtr LocalFree(IntPtr mem);
}
'@
    }
    try {
        $sid = (New-Object System.Security.Principal.NTAccount($env:COMPUTERNAME, $UserName)).Translate([System.Security.Principal.SecurityIdentifier])
        $acl = Get-Acl -LiteralPath $Path
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            $sid,
            [System.Security.AccessControl.FileSystemRights]::ReadAndExecute,
            [System.Security.AccessControl.InheritanceFlags]::None,
            [System.Security.AccessControl.PropagationFlags]::None,
            [System.Security.AccessControl.AccessControlType]::Allow)
        $acl.AddAccessRule($rule)
        $sd = [IntPtr]::Zero
        $size = 0
        if (-not [BuddyDockNativeSec]::ConvertStringSecurityDescriptorToSecurityDescriptorW($acl.Sddl, 1, [ref]$sd, [ref]$size)) { return $false }
        try {
            return [BuddyDockNativeSec]::SetFileSecurityW($Path, 4, $sd)
        } finally {
            if ($sd -ne [IntPtr]::Zero) { [BuddyDockNativeSec]::LocalFree($sd) | Out-Null }
        }
    } catch {
        return $false
    }
}

function Grant-HostFilesAccess {
    # 让隔离槽位用户直接打开并读写宿主用户的本机文件（桌面 / 文档 / 下载 / 图片 / 视频 / 音乐）。
    # 仅按槽位用户逐个授予 ACE，不改动宿主目录的所有者；已授权的目录直接跳过，避免重复遍历。
    param([string]$UserName, [string]$HostProfile, $Folders)
    if (-not $UserName -or -not $HostProfile) { return $false }
    if (-not (Test-Path -LiteralPath $HostProfile -PathType Container)) { return $false }
    $principal = "$env:COMPUTERNAME\$UserName"
    $ok = $true

    $rootAcl = @(& icacls.exe $HostProfile 2>$null)
    $global:LASTEXITCODE = 0
    if (($rootAcl -join "`n") -notmatch [regex]::Escape("${principal}:(RX)")) {
        if (-not (Add-HostRootListAce -Path $HostProfile -UserName $UserName)) { $ok = $false }
    }

    $list = @()
    if ($Folders) { $list = @($Folders | Where-Object { $_ }) }
    if ($list.Count -eq 0) {
        $list = @('Desktop', 'Documents', 'Downloads', 'Pictures', 'Videos', 'Music')
    }
    foreach ($name in $list) {
        $dir = [string]$name
        if (-not [IO.Path]::IsPathRooted($dir)) { $dir = Join-Path $HostProfile $dir }
        if (-not (Test-Path -LiteralPath $dir -PathType Container)) { continue }
        $acl = @(& icacls.exe $dir 2>$null)
        $global:LASTEXITCODE = 0
        if (($acl -join "`n") -match [regex]::Escape("${principal}:")) { continue }
        & icacls.exe $dir /grant "${principal}:(OI)(CI)M" /Q | Out-Null
        if ($LASTEXITCODE -ne 0) { $ok = $false }
        $global:LASTEXITCODE = 0
    }
    return $ok
}

function Get-UserProfileDir {
    param([string]$UserName)
    try {
        $sid = Get-UserSid -UserName $UserName
        if ($sid) {
            $prof = Get-CimInstance Win32_UserProfile -Filter "SID='$sid'" -ErrorAction SilentlyContinue
            if ($prof -and $prof.LocalPath) { return [string]$prof.LocalPath }
        }
    } catch {
    }
    return ''
}

function Ensure-HostFolderJunctions {
    # 把隔离用户的桌面/文档/下载/图片/视频/音乐指向宿主用户的同名目录：
    # 客户端文件对话框左侧的“桌面 / 文档 / 下载…”会显示本机真实文件，而不是隔离用户的空目录。
    # 只替换这 6 个已知文件夹；AppData 等仍留在隔离用户自己的配置目录里。
    param([string]$UserName, [string]$HostProfile, $Folders)
    $report = @{ ok = $true; profile = ''; linked = @(); skipped = @(); backups = @(); errors = @() }
    if (-not $UserName -or -not $HostProfile) { $report.ok = $false; $report.errors += '缺少用户名或宿主目录'; return $report }
    if (-not (Test-Path -LiteralPath $HostProfile -PathType Container)) { $report.ok = $false; $report.errors += '宿主目录不存在'; return $report }

    $profileDir = Get-UserProfileDir -UserName $UserName
    if (-not $profileDir) {
        if ($UserName -ieq (Split-Path -Leaf $HostProfile)) { $profileDir = $HostProfile }
        else { $profileDir = Join-Path (Split-Path -Parent $HostProfile) $UserName }
    }
    $report.profile = $profileDir
    for ($i = 0; $i -lt 20; $i++) {
        if (Test-Path -LiteralPath $profileDir -PathType Container) { break }
        Start-Sleep -Milliseconds 250
    }
    if (-not (Test-Path -LiteralPath $profileDir -PathType Container)) {
        $report.ok = $false
        $report.errors += "配置目录尚未创建：$profileDir"
        return $report
    }

    $defaults = @('Desktop', 'Documents', 'Downloads', 'Pictures', 'Videos', 'Music')
    $list = @()
    if ($Folders) {
        foreach ($f in $Folders) {
            $n = [IO.Path]::GetFileName([string]$f)
            if (-not $n) { continue }
            foreach ($d in $defaults) {
                if (($n -ieq $d) -and ($list -notcontains $d)) { $list += $d }
            }
        }
    }
    if ($list.Count -eq 0) { $list = $defaults }

    foreach ($name in $list) {
        $target = Join-Path $HostProfile $name
        if (-not (Test-Path -LiteralPath $target -PathType Container)) { $report.skipped += "$name(宿主无此目录)"; continue }
        $dest = Join-Path $profileDir $name
        try {
            $item = Get-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue
            if ($item) {
                $lt = [string]$item.LinkType
                if ($lt -eq 'Junction' -or $lt -eq 'SymbolicLink') {
                    $t = @($item.Target)[0]
                    if ($t -and ([IO.Path]::GetFullPath([string]$t).TrimEnd('\') -ieq [IO.Path]::GetFullPath($target).TrimEnd('\'))) {
                        $report.skipped += "$name(已映射)"
                        continue
                    }
                    & cmd.exe /c rmdir "$dest" | Out-Null
                } elseif ($item.PSIsContainer) {
                    $stamp = Get-Date -Format 'yyyyMMddHHmmss'
                    $backup = "$dest.bd-orig-$stamp"
                    try {
                        [IO.Directory]::Move($dest, $backup)
                    } catch {
                        $backup = "$dest.bd-orig"
                        [IO.Directory]::Move($dest, $backup)
                    }
                    $report.backups += $backup
                } else {
                    $report.errors += "$name 位置已被同名文件占用"
                    $report.ok = $false
                    continue
                }
            }
            try {
                New-Item -ItemType Junction -Path $dest -Target $target -ErrorAction Stop | Out-Null
            } catch {
                & cmd.exe /c mklink /J "$dest" "$target" | Out-Null
                if ($LASTEXITCODE -ne 0) { throw "创建目录映射失败（$name）" }
                $global:LASTEXITCODE = 0
            }
            $report.linked += $name
        } catch {
            $report.errors += ("{0}: {1}" -f $name, $_.Exception.Message)
            $report.ok = $false
        }
    }
    return $report
}

try {
    Add-Type -AssemblyName System.Security
    Import-Module Microsoft.PowerShell.LocalAccounts -ErrorAction SilentlyContinue

    . (Join-Path $PSScriptRoot 'login-vault.ps1')
    $payload = Get-Content -LiteralPath $PayloadFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $action = [string]$payload.action
    $userName = [string]$payload.userName
    if ($action -ne 'probe' -and $action -ne 'link' -and $userName -notmatch '^[A-Za-z0-9_]{1,20}$') {
        throw '隔离用户名不合法'
    }

    switch ($action) {
        'provision' {
            if (-not (Test-Path -LiteralPath ([string]$payload.sourceRoot))) {
                throw '来源安装目录不存在'
            }
            if (Get-LocalUser -Name $userName -ErrorAction SilentlyContinue) {
                throw "隔离用户 $userName 已存在；请移除旧槽位或重新生成"
            }

            $appDir = [string]$payload.appDir
            $slotRoot = [string]$payload.slotRoot
            $secretFile = [string]$payload.secretFile
            if (Test-Path -LiteralPath $slotRoot) {
                throw '槽位目录已存在，已保留原数据。请检查路径或创建新槽位。'
            }

            $password = New-RandomPassword
            $secure = ConvertTo-SecureString $password -AsPlainText -Force
            New-LocalUser -Name $userName -Password $secure -FullName 'BuddyDock Isolated Slot' `
                -Description 'BuddyDock 隔离客户端专用本地用户' -AccountNeverExpires -PasswordNeverExpires | Out-Null

            try {
                Protect-Secret -PlainText $password -Path $secretFile

                $slotParent = Split-Path -Parent $slotRoot
                if (-not (Test-Path -LiteralPath $slotParent)) {
                    New-Item -ItemType Directory -Force -Path $slotParent | Out-Null
                }
                New-Item -ItemType Directory -Path $slotRoot -ErrorAction Stop | Out-Null
                $createdSlot = $true
                $grant = "$env:COMPUTERNAME\${userName}:(OI)(CI)M"
                # 在写入副本前移除 ProgramData 继承的普通用户读取与写入权限。
                & icacls.exe $slotRoot /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' $grant /Q | Out-Null
                if ($LASTEXITCODE -ne 0) {
                    throw '无法给隔离用户授予程序目录权限'
                }
                New-Item -ItemType Directory -Path $appDir | Out-Null
                Copy-AppDirectory -Source ([string]$payload.sourceRoot) -Destination $appDir

                $hostAccess = $false
                try {
                    $hostAccess = [bool](Grant-HostFilesAccess -UserName $userName -HostProfile ([string]$payload.hostProfile) -Folders $payload.hostFolders)
                } catch {
                    $hostAccess = $false
                }

                $exePath = Join-Path $appDir ([string]$payload.exeRel)
                if (-not (Test-Path -LiteralPath $exePath)) {
                    throw "副本中未找到启动程序：$($payload.exeRel)"
                }
                $result = @{ ok = $true; pid = $null; userName = $userName; appDir = $appDir; hostAccess = $hostAccess }
            } catch {
                # 回滚刚创建的隔离用户，避免留下半成品
                Remove-LocalUser -Name $userName -ErrorAction SilentlyContinue
                if ($createdSlot -and (Test-Path -LiteralPath $slotRoot)) {
                    Remove-Item -LiteralPath $slotRoot -Recurse -Force -ErrorAction SilentlyContinue
                }
                if (Test-Path -LiteralPath $secretFile) {
                    Remove-Item -LiteralPath $secretFile -Force -ErrorAction SilentlyContinue
                }
                throw
            }
        }
        'launch' {
            if (-not (Test-Path -LiteralPath ([string]$payload.exePath))) {
                throw '启动程序不存在，请重新准备隔离环境'
            }
            if ([bool]$payload.forceRestart) {
                # 重启到隐藏桌面：先结束该隔离用户的旧进程，避免单实例软件被旧窗口接管
                $killedOld = Stop-UserProcesses -UserName $userName
                Start-Sleep -Milliseconds 300
            }
            $restored = 0
            $restoreError = ''
            try {
                if ($payload.loginDir -and $payload.loginSources) {
                    $restored = [int](Restore-LoginState -UserName $userName -LoginDir ([string]$payload.loginDir) -LoginSources $payload.loginSources)
                }
            } catch {
                $restoreError = $_.Exception.Message
            }
            $hostAccess = $false
            try {
                $hostAccess = [bool](Grant-HostFilesAccess -UserName $userName -HostProfile ([string]$payload.hostProfile) -Folders $payload.hostFolders)
            } catch {
                $hostAccess = $false
            }
            $plain = Unprotect-Secret -Path ([string]$payload.secretFile)
            $secure = ConvertTo-SecureString $plain -AsPlainText -Force
            $cred = New-Object System.Management.Automation.PSCredential("$env:COMPUTERNAME\$userName", $secure)
            $hiddenMode = [bool]$payload.hiddenDesktop
            if ($hiddenMode) {
                # 隐藏桌面（实验）：在独立 Win32 桌面上由常驻代理启动并接管应用。
                $agentSource = [string]$payload.agentSource
                if (-not $agentSource -or -not (Test-Path -LiteralPath $agentSource)) {
                    throw '未找到隐藏桌面代理程序 BuddyDockHiddenAgent.exe，请重新安装 BuddyDock'
                }
                $agentSourceDir = Split-Path -Parent $agentSource
                $agentRoot = [string]$payload.agentDir
                if (-not $agentRoot) { $agentRoot = Join-Path $env:ProgramData 'BuddyDock\agents' }
                if (-not (Test-Path -LiteralPath $agentRoot)) {
                    New-Item -ItemType Directory -Force -Path $agentRoot | Out-Null
                }
                $srcHash = (Get-FileHash -LiteralPath $agentSource -Algorithm SHA256).Hash
                # 目录模式代理；按版本哈希分目录，运行中槽位不会阻锁新版本覆盖，也便于排查
                $agentDir = Join-Path $agentRoot ('BuddyDockHiddenAgent-' + $srcHash.Substring(0, 12))
                $agentExe = Join-Path $agentDir 'BuddyDockHiddenAgent.exe'
                $needCopy = $true
                if ((Test-Path -LiteralPath $agentExe) -and (Test-Path -LiteralPath (Join-Path $agentDir '_internal'))) {
                    try {
                        $dstHash = (Get-FileHash -LiteralPath $agentExe -Algorithm SHA256).Hash
                        $needCopy = ($srcHash -ne $dstHash)
                    } catch { $needCopy = $true }
                }
                if ($needCopy) {
                    if (Test-Path -LiteralPath $agentDir) {
                        Remove-Item -LiteralPath $agentDir -Recurse -Force -ErrorAction SilentlyContinue
                    }
                    New-Item -ItemType Directory -Force -Path $agentDir | Out-Null
                    & robocopy.exe $agentSourceDir $agentDir /E /COPY:DAT /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
                    if ($LASTEXITCODE -ge 8) {
                        throw "复制隐藏桌面代理失败（robocopy 退出码 $LASTEXITCODE）"
                    }
                }
                & icacls.exe $agentRoot /grant "${env:COMPUTERNAME}\${userName}:(OI)(CI)(RX)" /Q | Out-Null
                & icacls.exe $agentDir /grant "${env:COMPUTERNAME}\${userName}:(OI)(CI)(RX)" /Q | Out-Null
                & icacls.exe $agentExe /grant "${env:COMPUTERNAME}\${userName}:(RX)" /Q | Out-Null
                if ($LASTEXITCODE -ne 0) {
                    throw '无法授予隔离用户访问隐藏桌面代理的权限'
                }
                $slotId = [string]$payload.slotId
                if (-not $slotId) { $slotId = [Guid]::NewGuid().ToString('N').Substring(0, 12) }
                $infoFile = [string]$payload.agentInfoFile
                if (-not $infoFile) {
                    $slotRootDir = Split-Path -Parent ([string]$payload.secretFile)
                    $infoFile = Join-Path $slotRootDir 'hidden-agent.json'
                }
                $infoDir = Split-Path -Parent $infoFile
                if ($infoDir -and -not (Test-Path -LiteralPath $infoDir)) {
                    New-Item -ItemType Directory -Force -Path $infoDir | Out-Null
                }
                foreach ($old in @($infoFile, ($infoFile + '.log'), ($infoFile + '.tmp'), ($infoFile + '.out'))) {
                    if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }
                }
                $desktopName = 'BdAgentDesk-' + ($slotId -replace '[^A-Za-z0-9_-]', '_')
                $q = { param($v) '"' + ([string]$v -replace '"', '\"') + '"' }
                $agentArgs = @(
                    '--slot', (& $q $slotId),
                    '--exe', (& $q ([string]$payload.exePath)),
                    '--workdir', (& $q ([string]$payload.workDir)),
                    '--info', (& $q $infoFile),
                    '--desktop', (& $q $desktopName)
                )
                $agentProc = Start-Process -FilePath $agentExe -ArgumentList $agentArgs `
                    -WorkingDirectory $agentDir -Credential $cred -LoadUserProfile -WindowStyle Hidden -PassThru
                if (-not $agentProc) {
                    throw '未能启动隐藏桌面代理进程'
                }
                $info = $null
                $deadline = (Get-Date).AddSeconds(45)
                while ((Get-Date) -lt $deadline) {
                    if (Test-Path -LiteralPath $infoFile) {
                        try {
                            $rawInfo = [IO.File]::ReadAllText($infoFile, [Text.Encoding]::UTF8)
                            if ($rawInfo) {
                                $parsed = $rawInfo | ConvertFrom-Json
                                if ($parsed.error) { throw [string]$parsed.error }
                                if ($parsed.port -and $parsed.token) { $info = $parsed; break }
                            }
                        } catch {
                            if ($_.Exception.Message -and $_.Exception.Message -notmatch 'JSON|转换|Convert') {
                                throw $_.Exception.Message
                            }
                        }
                    }
                    Start-Sleep -Milliseconds 250
                }
                if (-not $info) {
                    $logParts = @()
                    foreach ($suffix in @('.log', '.out')) {
                        $candidate = $infoFile + $suffix
                        if (Test-Path -LiteralPath $candidate) {
                            try {
                                $lines = @(Get-Content -LiteralPath $candidate -Encoding UTF8 -Tail 6 -ErrorAction SilentlyContinue)
                                if ($lines.Count -gt 0) { $logParts += ($lines -join ' | ') }
                            } catch { }
                        }
                    }
                    if ($logParts.Count -gt 0) {
                        throw ("等待隐藏桌面代理超时（45 秒）：" + ($logParts -join ' || '))
                    }
                    throw '等待隐藏桌面代理超时（45 秒），请查看隐藏桌面日志'
                }
                try {
                    # 连接令牌只允许管理员、SYSTEM 与所属隔离用户读取，避免其他槽位用户读到
                    & icacls.exe $infoFile /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' "${env:COMPUTERNAME}\${userName}:(R)" /Q | Out-Null
                    if (Test-Path -LiteralPath ($infoFile + '.log')) {
                        & icacls.exe ($infoFile + '.log') /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' "${env:COMPUTERNAME}\${userName}:(F)" /Q | Out-Null
                    }
                } catch { }
                $hostLinks = $null
                try {
                    $hostLinks = Ensure-HostFolderJunctions -UserName $userName -HostProfile ([string]$payload.hostProfile) -Folders $payload.hostFolders
                } catch {
                    $hostLinks = @{ ok = $false; errors = @($_.Exception.Message) }
                }
                $hiddenInfo = @{
                    desktop = [string]$info.desktop
                    port = [int]$info.port
                    token = [string]$info.token
                    agentPid = [int]$info.agent_pid
                    appPid = [int]$info.app_pid
                    infoFile = $infoFile
                    exe = [string]$payload.exePath
                    workDir = [string]$payload.workDir
                }
                $result = @{
                    ok = $true
                    pid = [int]$info.app_pid
                    loginRestored = $restored
                    loginRestoreError = $restoreError
                    hostAccess = $hostAccess
                    hostLinks = $hostLinks
                    hidden = $hiddenInfo
                }
            } else {
            $proc = Start-Process -FilePath ([string]$payload.exePath) `
                -WorkingDirectory ([string]$payload.workDir) -Credential $cred -LoadUserProfile -PassThru
            if (-not $proc) {
                throw '未能启动隔离客户端进程'
            }
            $hostLinks = $null
            try {
                $hostLinks = Ensure-HostFolderJunctions -UserName $userName -HostProfile ([string]$payload.hostProfile) -Folders $payload.hostFolders
            } catch {
                $hostLinks = @{ ok = $false; errors = @($_.Exception.Message) }
            }
            $result = @{ ok = $true; pid = [int]$proc.Id; loginRestored = $restored; loginRestoreError = $restoreError; hostAccess = $hostAccess; hostLinks = $hostLinks }
            }
        }
        'link' {
            $users = @()
            if ($payload.userNames) { $users = @($payload.userNames | ForEach-Object { [string]$_ }) }
            if ($users.Count -eq 0 -and $userName) { $users = @($userName) }
            if ($users.Count -eq 0) { throw '缺少隔离用户名' }
            $reports = @{}
            $allOk = $true
            foreach ($u in $users) {
                if ($u -notmatch '^[A-Za-z0-9_]{1,20}$') { throw "隔离用户名不合法：$u" }
                $r = Ensure-HostFolderJunctions -UserName $u -HostProfile ([string]$payload.hostProfile) -Folders $payload.hostFolders
                $reports[$u] = $r
                if (-not $r.ok) { $allOk = $false }
            }
            $result = @{ ok = $true; allOk = $allOk; reports = $reports }
        }
        'stop' {
            $killed = Stop-UserProcesses -UserName $userName
            if ($killed -gt 0) { Start-Sleep -Milliseconds 700 }
            $loginSaved = 0
            $loginError = ''
            try {
                if ($payload.loginDir) {
                    $loginSaved = [int](Save-LoginState -UserName $userName -LoginDir ([string]$payload.loginDir) `
                        -AppId ([string]$payload.appId) -LoginSources $payload.loginSources)
                }
            } catch {
                $loginError = $_.Exception.Message
            }
            $result = @{ ok = $true; killed = $killed; loginSaved = $loginSaved; loginError = $loginError }
        }
        'remove' {
            $killed = Stop-UserProcesses -UserName $userName
            $sid = Get-UserSid -UserName $userName
            if (Get-LocalUser -Name $userName -ErrorAction SilentlyContinue) {
                Remove-LocalUser -Name $userName
            }
            if ([bool]$payload.purgeProfile -and $sid) {
                Start-Sleep -Milliseconds 600
                Get-CimInstance Win32_UserProfile -ErrorAction SilentlyContinue |
                    Where-Object { $_.SID -eq $sid } |
                    ForEach-Object { Remove-CimInstance -InputObject $_ -ErrorAction SilentlyContinue }
            }
            if (Test-Path -LiteralPath ([string]$payload.slotRoot)) {
                Remove-Item -LiteralPath ([string]$payload.slotRoot) -Recurse -Force -ErrorAction SilentlyContinue
            }
            if (Test-Path -LiteralPath ([string]$payload.secretFile)) {
                Remove-Item -LiteralPath ([string]$payload.secretFile) -Force -ErrorAction SilentlyContinue
            }
            $result = @{ ok = $true; killed = $killed }
        }
        'probe' {
            $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
            $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
            $result = @{
                ok = $true
                probe = 'buddydock-l2-probe'
                script = $PSCommandPath
                user = $identity.Name
                admin = $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
                version = '1.7.0'
            }
        }
        default {
            throw "未知操作：$action"
        }
    }
} catch {
    $result = @{ ok = $false; error = $_.Exception.Message }
}

try {
    Write-ResultFile -Data $result
} catch {
}
if ($result.ok) { exit 0 } else { exit 1 }
