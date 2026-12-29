# ECNU-Charger Round 4.5F — Persistent Safe UIA Session Helper for Unified Code Entry
# Protocol: newline-delimited JSON commands on stdin -> single-line JSON response on stdout.
# Privacy: type_digits NEVER echoes the digit string to stdout or stderr!
# Safety: click checks WindowFromPoint/GetAncestor & refuses outside/minimized windows.
#         type_digits only accepts 12..16 numeric digits (validated again in Python blacklist).
param(
    [string]$WindowTitle = "麦希充"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $utf8NoBom } catch { }
try { [Console]::InputEncoding = $utf8NoBom } catch { }
$script:InReader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8NoBom, $false)
$script:OutWriter = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8NoBom)
$script:OutWriter.NewLine = "`n"
$script:OutWriter.AutoFlush = $true

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, System.Drawing, System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public class R45FSession {
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X, Y; }
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(POINT Point);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd, uint gaFlags);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, uint dx, uint dy, int dwData, UIntPtr dwExtraInfo);
    [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassNameW(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] public static extern bool SystemParametersInfoW(uint uiAction, uint uiParam, ref RECT pvParam, uint fWinIni);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
}
"@
[void][R45FSession]::SetProcessDPIAware()

function Find-TargetWindow([string]$title) {
    $root = [System.Windows.Automation.AutomationElement]::RootElement
    $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
    $found = New-Object System.Collections.ArrayList
    foreach ($w in $wins) {
        try {
            if ($w.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window) { continue }
            if ($w.Current.Name -ceq $title) { [void]$found.Add($w) }
        } catch { continue }
    }
    if ($found.Count -eq 0) { return @{ ok = $false; error = "window_not_found" } }
    if ($found.Count -gt 1) { return @{ ok = $false; error = "ambiguous_window" } }
    return @{ ok = $true; win = $found[0]; hwnd = [IntPtr]$found[0].Current.NativeWindowHandle }
}

function Safe-Rect($r) {
    if ([double]::IsInfinity($r.Left) -or [double]::IsNaN($r.Left) -or
        [double]::IsInfinity($r.Top) -or [double]::IsNaN($r.Top) -or
        [double]::IsInfinity($r.Right) -or [double]::IsNaN($r.Right) -or
        [double]::IsInfinity($r.Bottom) -or [double]::IsNaN($r.Bottom)) {
        return @{ invalid = "infinity_or_nan" }
    }
    return @{
        left = [math]::Round($r.Left); top = [math]::Round($r.Top)
        right = [math]::Round($r.Right); bottom = [math]::Round($r.Bottom)
        width = [math]::Round($r.Right - $r.Left); height = [math]::Round($r.Bottom - $r.Top)
    }
}

function Write-JsonLine($obj) {
    $script:OutWriter.WriteLine(($obj | ConvertTo-Json -Depth 7 -Compress))
    $script:OutWriter.Flush()
}

function Get-BlockerInfo([IntPtr]$hit, [IntPtr]$targetHwnd, [int]$x, [int]$y, $targetRect) {
    $root = [R45FSession]::GetAncestor($hit, 2)
    if ($root -eq [IntPtr]::Zero) { $root = $hit }
    [uint32]$hitPid = 0
    [void][R45FSession]::GetWindowThreadProcessId($root, [ref]$hitPid)
    if ($hitPid -eq 0) {
        [void][R45FSession]::GetWindowThreadProcessId($hit, [ref]$hitPid)
    }
    $procName = ""
    if ($hitPid -gt 0) {
        try { $procName = (Get-Process -Id $hitPid -ErrorAction SilentlyContinue).ProcessName } catch { $procName = "" }
    }
    $clsSb = New-Object System.Text.StringBuilder 256
    [void][R45FSession]::GetClassNameW($hit, $clsSb, $clsSb.Capacity)
    $rootClsSb = New-Object System.Text.StringBuilder 256
    [void][R45FSession]::GetClassNameW($root, $rootClsSb, $rootClsSb.Capacity)
    $titleSb = New-Object System.Text.StringBuilder 512
    [void][R45FSession]::GetWindowTextW($root, $titleSb, $titleSb.Capacity)
    if ($titleSb.Length -eq 0) {
        [void][R45FSession]::GetWindowTextW($hit, $titleSb, $titleSb.Capacity)
    }
    $hr = New-Object R45FSession+RECT
    [void][R45FSession]::GetWindowRect($root, [ref]$hr)
    $safeTitle = ($titleSb.ToString() -replace '\d{12,16}', '[REDACTED_CODE]')
    $hitCls = $clsSb.ToString()
    $rootCls = $rootClsSb.ToString()
    $isOverlay = (
        $procName -match 'NVIDIA|TextInputHost|ShellExperienceHost|StartMenuExperienceHost|explorer|ScreenClipping|SnippingTool|Notification' -or
        $rootCls -match 'CEF-OSC-WIDGET|Shell_TrayWnd|CoreWindow|NotifyIcon|Toast' -or
        $safeTitle -match 'NVIDIA GeForce Overlay|Windows Input Experience|Microsoft Text Input'
    )
    return @{
        hit_hwnd = $hit.ToInt64()
        hit_root_hwnd = $root.ToInt64()
        hit_pid = [int]$hitPid
        hit_proc = [string]$procName
        hit_class = $hitCls
        hit_root_class = $rootCls
        hit_title = $safeTitle
        hit_rect = @{ left = $hr.Left; top = $hr.Top; right = $hr.Right; bottom = $hr.Bottom; width = ($hr.Right - $hr.Left); height = ($hr.Bottom - $hr.Top) }
        is_known_overlay = [bool]$isOverlay
        target_hwnd = $targetHwnd.ToInt64()
        target_x = $x
        target_y = $y
        target_rect = @{ left = $targetRect.Left; top = $targetRect.Top; right = $targetRect.Right; bottom = $targetRect.Bottom }
    }
}

function Capture-WindowPng([IntPtr]$hwnd, [string]$outPath) {
    $wr = New-Object R45FSession+RECT
    [void][R45FSession]::GetWindowRect($hwnd, [ref]$wr)
    $w = [int]($wr.Right - $wr.Left)
    $h = [int]($wr.Bottom - $wr.Top)
    if ($w -le 0 -or $h -le 0) { throw "invalid_window_rect" }
    $dir = [System.IO.Path]::GetDirectoryName($outPath)
    if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $bmp = New-Object System.Drawing.Bitmap $w, $h
    try {
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        try {
            $g.CopyFromScreen($wr.Left, $wr.Top, 0, 0, (New-Object System.Drawing.Size($w, $h)))
        } finally {
            $g.Dispose()
        }
        $bmp.Save($outPath, [System.Drawing.Imaging.ImageFormat]::Png)
    } finally {
        $bmp.Dispose()
    }
    return @{ width = $w; height = $h; path = $outPath }
}

try {
    while ($true) {
        $line = $script:InReader.ReadLine()
        if ($null -eq $line) { break }
        $line = $line.Trim([char]0xFEFF, [char]' ', [char]"`t", [char]"`r", [char]"`n")
        if (-not $line) { continue }
        try {
        $req = $line | ConvertFrom-Json
        $cmd = [string]$req.cmd
        $title = if ($req.window_title) { [string]$req.window_title } else { $WindowTitle }

        if ($cmd -eq "quit") {
            Write-JsonLine @{ ok = $true; cmd = "quit" }
            break
        }
        elseif ($cmd -eq "ping") {
            Write-JsonLine @{ ok = $true; cmd = "ping"; pid = $PID; ts = (Get-Date -Format "o") }
        }
        elseif ($cmd -eq "probe") {
            $maxNodes = if ($req.max_nodes) { [int]$req.max_nodes } else { 3000 }
            $includeEmptyEdits = [bool]$req.include_empty_edits
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "probe"; error = $fw.error }; continue }
            $win = $fw.win; $hwnd = $fw.hwnd
            $wr = New-Object R45FSession+RECT
            [void][R45FSession]::GetWindowRect($hwnd, [ref]$wr)
            $all = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
            $ctls = New-Object System.Collections.ArrayList
            $errors = 0; $limit = [math]::Min($all.Count, $maxNodes)
            for ($i = 0; $i -lt $limit; $i++) {
                try {
                    $el = $all.Item($i)
                    $ct = $el.Current.ControlType.ProgrammaticName
                    $nm = $el.Current.Name
                    if ($nm -or ($includeEmptyEdits -and $ct -eq "ControlType.Edit")) {
                        $hasVal = $false
                        try {
                            $vp = $null
                            if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
                                $hasVal = $true
                            }
                        } catch { }
                        [void]$ctls.Add(@{
                            name = if ($nm) { $nm } else { "" }
                            type = $ct
                            rect = (Safe-Rect $el.Current.BoundingRectangle)
                            offscreen = $el.Current.IsOffscreen
                            enabled = $el.Current.IsEnabled
                            has_value_pattern = $hasVal
                            class_name = $el.Current.ClassName
                        })
                    }
                } catch { $errors++ }
            }
            Write-JsonLine @{
                ok = $true; cmd = "probe"
                captured_at = (Get-Date -Format "o")
                native_handle = $hwnd.ToInt64()
                pid = $win.Current.ProcessId
                is_minimized = [R45FSession]::IsIconic($hwnd)
                is_visible = [R45FSession]::IsWindowVisible($hwnd)
                is_foreground = ([R45FSession]::GetForegroundWindow() -eq $hwnd)
                win32_rect = @{ left = $wr.Left; top = $wr.Top; right = $wr.Right; bottom = $wr.Bottom; width = ($wr.Right - $wr.Left); height = ($wr.Bottom - $wr.Top) }
                total_descendants = $all.Count
                errors = $errors
                controls = @($ctls)
            }
        }
        elseif ($cmd -eq "screenshot") {
            $outPath = [string]$req.path
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "screenshot"; error = $fw.error }; continue }
            $hwnd = $fw.hwnd
            if ([R45FSession]::IsIconic($hwnd)) { Write-JsonLine @{ ok = $false; cmd = "screenshot"; error = "window_minimized" }; continue }
            if ($req.bring_front) {
                [void][R45FSession]::SetForegroundWindow($hwnd)
                Start-Sleep -Milliseconds 150
            }
            $info = Capture-WindowPng $hwnd $outPath
            Write-JsonLine @{ ok = $true; cmd = "screenshot"; path = $info.path; width = $info.width; height = $info.height; ts = (Get-Date -Format "o") }
        }
        elseif ($cmd -eq "click") {
            $x = [int]$req.x; $y = [int]$req.y
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "click"; error = $fw.error }; continue }
            $hwnd = $fw.hwnd
            if ([R45FSession]::IsIconic($hwnd)) { Write-JsonLine @{ ok = $false; cmd = "click"; error = "window_minimized" }; continue }
            [void][R45FSession]::SetForegroundWindow($hwnd)
            Start-Sleep -Milliseconds 120
            if ([R45FSession]::GetForegroundWindow() -ne $hwnd) { Write-JsonLine @{ ok = $false; cmd = "click"; error = "not_foreground" }; continue }
            $wr = New-Object R45FSession+RECT
            [void][R45FSession]::GetWindowRect($hwnd, [ref]$wr)
            if ($x -lt $wr.Left -or $x -gt $wr.Right -or $y -lt $wr.Top -or $y -gt $wr.Bottom) {
                Write-JsonLine @{ ok = $false; cmd = "click"; error = "point_outside_window" }; continue
            }
            $pt = New-Object R45FSession+POINT; $pt.X = $x; $pt.Y = $y
            $hit = [R45FSession]::WindowFromPoint($pt)
            if ($hit -ne $hwnd -and [R45FSession]::GetAncestor($hit, 2) -ne [R45FSession]::GetAncestor($hwnd, 2)) {
                $blocker = Get-BlockerInfo $hit $hwnd $x $y $wr
                Write-JsonLine @{ ok = $false; cmd = "click"; error = "hit_other_window"; blocker = $blocker; ts = (Get-Date -Format "o") }; continue
            }
            [void][R45FSession]::SetCursorPos($x, $y)
            Start-Sleep -Milliseconds 50
            [R45FSession]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
            Start-Sleep -Milliseconds 40
            [R45FSession]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
            Write-JsonLine @{ ok = $true; cmd = "click"; x = $x; y = $y; ts = (Get-Date -Format "o") }
        }
        elseif ($cmd -eq "type_digits") {
            $digits = [string]$req.digits
            $method = if ($req.method) { [string]$req.method } else { "auto" }
            if ($digits -notmatch '^[0-9]{14}$') {
                Write-JsonLine @{ ok = $false; cmd = "type_digits"; error = "invalid_digit_length_or_chars" }; continue
            }
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "type_digits"; error = $fw.error }; continue }
            $win = $fw.win; $hwnd = $fw.hwnd
            if ([R45FSession]::IsIconic($hwnd)) { Write-JsonLine @{ ok = $false; cmd = "type_digits"; error = "window_minimized" }; continue }
            [void][R45FSession]::SetForegroundWindow($hwnd)
            Start-Sleep -Milliseconds 120
            if ([R45FSession]::GetForegroundWindow() -ne $hwnd) { Write-JsonLine @{ ok = $false; cmd = "type_digits"; error = "not_foreground" }; continue }

            $usedMethod = $null
            if ($method -eq "auto" -or $method -eq "value_pattern") {
                $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)
                $edits = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
                if ($edits.Count -ge 1) {
                    $ed = $edits.Item(0)
                    $vp = $null
                    if ($ed.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp) -and -not $vp.Current.IsReadOnly) {
                        try { $ed.SetFocus() } catch { }
                        Start-Sleep -Milliseconds 80
                        $vp.SetValue($digits)
                        $usedMethod = "value_pattern"
                    }
                }
            }
            if (-not $usedMethod -and ($method -eq "auto" -or $method -eq "keybd_digits")) {
                # Clear existing via Ctrl+A then Backspace
                [R45FSession]::keybd_event(0x11, 0, 0, [UIntPtr]::Zero) # Ctrl down
                [R45FSession]::keybd_event(0x41, 0, 0, [UIntPtr]::Zero) # A down
                Start-Sleep -Milliseconds 25
                [R45FSession]::keybd_event(0x41, 0, 2, [UIntPtr]::Zero) # A up
                [R45FSession]::keybd_event(0x11, 0, 2, [UIntPtr]::Zero) # Ctrl up
                Start-Sleep -Milliseconds 30
                [R45FSession]::keybd_event(0x08, 0, 0, [UIntPtr]::Zero) # Backspace down
                Start-Sleep -Milliseconds 20
                [R45FSession]::keybd_event(0x08, 0, 2, [UIntPtr]::Zero) # Backspace up
                Start-Sleep -Milliseconds 40
                foreach ($ch in $digits.ToCharArray()) {
                    $vk = [byte][int]$ch # '0'..'9' ASCII == VK_0..VK_9 (0x30..0x39)
                    [R45FSession]::keybd_event($vk, 0, 0, [UIntPtr]::Zero)
                    Start-Sleep -Milliseconds 18
                    [R45FSession]::keybd_event($vk, 0, 2, [UIntPtr]::Zero)
                    Start-Sleep -Milliseconds 22
                }
                $usedMethod = "keybd_digits"
            }
            if (-not $usedMethod) {
                Write-JsonLine @{ ok = $false; cmd = "type_digits"; error = "no_input_method_succeeded" }; continue
            }
            Write-JsonLine @{ ok = $true; cmd = "type_digits"; len = $digits.Length; method = $usedMethod; ts = (Get-Date -Format "o") }
        }
        elseif ($cmd -eq "scroll") {
            $x = [int]$req.x; $y = [int]$req.y; $delta = [int]$req.delta
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "scroll"; error = $fw.error }; continue }
            $hwnd = $fw.hwnd
            if ([R45FSession]::IsIconic($hwnd)) { Write-JsonLine @{ ok = $false; cmd = "scroll"; error = "window_minimized" }; continue }
            [void][R45FSession]::SetForegroundWindow($hwnd)
            Start-Sleep -Milliseconds 120
            if ([R45FSession]::GetForegroundWindow() -ne $hwnd) { Write-JsonLine @{ ok = $false; cmd = "scroll"; error = "not_foreground" }; continue }
            $wr = New-Object R45FSession+RECT
            [void][R45FSession]::GetWindowRect($hwnd, [ref]$wr)
            $pt = New-Object R45FSession+POINT; $pt.X = $x; $pt.Y = $y
            $hit = [R45FSession]::WindowFromPoint($pt)
            if ($hit -ne $hwnd -and [R45FSession]::GetAncestor($hit, 2) -ne [R45FSession]::GetAncestor($hwnd, 2)) {
                $blocker = Get-BlockerInfo $hit $hwnd $x $y $wr
                Write-JsonLine @{ ok = $false; cmd = "scroll"; error = "hit_other_window"; blocker = $blocker; ts = (Get-Date -Format "o") }; continue
            }
            [void][R45FSession]::SetCursorPos($x, $y)
            Start-Sleep -Milliseconds 40
            [R45FSession]::mouse_event(0x0800, 0, 0, $delta, [UIntPtr]::Zero)
            Write-JsonLine @{ ok = $true; cmd = "scroll"; x = $x; y = $y; delta = $delta; ts = (Get-Date -Format "o") }
        }
        elseif ($cmd -eq "key") {
            $k = ([string]$req.key).ToUpperInvariant()
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "key"; error = $fw.error }; continue }
            $hwnd = $fw.hwnd
            if ([R45FSession]::IsIconic($hwnd)) { Write-JsonLine @{ ok = $false; cmd = "key"; error = "window_minimized" }; continue }
            [void][R45FSession]::SetForegroundWindow($hwnd)
            Start-Sleep -Milliseconds 100
            if ([R45FSession]::GetForegroundWindow() -ne $hwnd) { Write-JsonLine @{ ok = $false; cmd = "key"; error = "not_foreground" }; continue }
            if ($k -eq "ENTER") {
                [R45FSession]::keybd_event(0x0D, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 25; [R45FSession]::keybd_event(0x0D, 0, 2, [UIntPtr]::Zero)
            } elseif ($k -eq "ESC") {
                [R45FSession]::keybd_event(0x1B, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 25; [R45FSession]::keybd_event(0x1B, 0, 2, [UIntPtr]::Zero)
            } elseif ($k -eq "CLEAR") {
                [R45FSession]::keybd_event(0x11, 0, 0, [UIntPtr]::Zero); [R45FSession]::keybd_event(0x41, 0, 0, [UIntPtr]::Zero)
                Start-Sleep -Milliseconds 25
                [R45FSession]::keybd_event(0x41, 0, 2, [UIntPtr]::Zero); [R45FSession]::keybd_event(0x11, 0, 2, [UIntPtr]::Zero)
                Start-Sleep -Milliseconds 25
                [R45FSession]::keybd_event(0x08, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 20; [R45FSession]::keybd_event(0x08, 0, 2, [UIntPtr]::Zero)
            } else {
                Write-JsonLine @{ ok = $false; cmd = "key"; error = "unsupported_key:$k" }; continue
            }
            Write-JsonLine @{ ok = $true; cmd = "key"; key = $k; ts = (Get-Date -Format "o") }
        }
        elseif ($cmd -eq "fit_workarea") {
            $margin = if ($null -ne $req.margin) { [int]$req.margin } else { 4 }
            $fw = Find-TargetWindow $title
            if (-not $fw.ok) { Write-JsonLine @{ ok = $false; cmd = "fit_workarea"; error = $fw.error }; continue }
            $hwnd = $fw.hwnd
            if ([R45FSession]::IsIconic($hwnd)) { Write-JsonLine @{ ok = $false; cmd = "fit_workarea"; error = "window_minimized" }; continue }
            $wa = New-Object R45FSession+RECT
            $gotWa = [R45FSession]::SystemParametersInfoW(0x0030, 0, [ref]$wa, 0)
            if (-not $gotWa) { Write-JsonLine @{ ok = $false; cmd = "fit_workarea"; error = "spi_getworkarea_failed" }; continue }
            $wr = New-Object R45FSession+RECT
            [void][R45FSession]::GetWindowRect($hwnd, [ref]$wr)
            $before = @{ left = $wr.Left; top = $wr.Top; right = $wr.Right; bottom = $wr.Bottom; width = ($wr.Right - $wr.Left); height = ($wr.Bottom - $wr.Top) }
            $workArea = @{ left = $wa.Left; top = $wa.Top; right = $wa.Right; bottom = $wa.Bottom; width = ($wa.Right - $wa.Left); height = ($wa.Bottom - $wa.Top) }
            $maxBottom = $wa.Bottom - $margin
            $nx = $wr.Left; $ny = $wr.Top; $nw = $wr.Right - $wr.Left; $nh = $wr.Bottom - $wr.Top
            $adjusted = $false
            if ($ny -lt $wa.Top) { $ny = $wa.Top; $adjusted = $true }
            if ($nx -lt $wa.Left) { $nx = $wa.Left; $adjusted = $true }
            if (($nx + $nw) -gt $wa.Right) { $nx = [math]::Max($wa.Left, $wa.Right - $nw); $adjusted = $true }
            if (($ny + $nh) -gt $maxBottom) {
                $availH = $maxBottom - $ny
                if ($availH -ge 700) {
                    $nh = $availH
                } else {
                    $targetH = [math]::Min($nh, $maxBottom - $wa.Top)
                    $ny = [math]::Max($wa.Top, $maxBottom - $targetH)
                    $nh = $maxBottom - $ny
                }
                $adjusted = $true
            }
            if ($adjusted) {
                [void][R45FSession]::SetWindowPos($hwnd, [IntPtr]::Zero, $nx, $ny, $nw, $nh, (0x0004 -bor 0x0010))
                Start-Sleep -Milliseconds 120
            }
            $ar = New-Object R45FSession+RECT
            [void][R45FSession]::GetWindowRect($hwnd, [ref]$ar)
            $after = @{ left = $ar.Left; top = $ar.Top; right = $ar.Right; bottom = $ar.Bottom; width = ($ar.Right - $ar.Left); height = ($ar.Bottom - $ar.Top) }
            Write-JsonLine @{
                ok = $true; cmd = "fit_workarea"
                adjusted = $adjusted
                fits_workarea = ($ar.Bottom -le $maxBottom -and $ar.Top -ge $wa.Top)
                is_minimized = [R45FSession]::IsIconic($hwnd)
                is_visible = [R45FSession]::IsWindowVisible($hwnd)
                margin = $margin
                work_area = $workArea
                before_rect = $before
                after_rect = $after
                ts = (Get-Date -Format "o")
            }
        }
        else {
            Write-JsonLine @{ ok = $false; error = "unknown_cmd:$cmd" }
        }
        } catch {
            Write-JsonLine @{ ok = $false; error = ($_.Exception.Message -replace '\d{12,16}', '[REDACTED_CODE]') }
        }
    }
} finally {
    try { $script:OutWriter.Flush() } catch { }
    try { $script:OutWriter.Dispose() } catch { }
    try { $script:InReader.Dispose() } catch { }
}
