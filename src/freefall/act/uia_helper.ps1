# Persistent UI Automation helper for Freefall Background mode (Windows).
# Reads one JSON request per line on stdin, writes one JSON response per line.
# The PowerShell process is DPI aware so UIA rectangles are physical pixels.
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
try { [Console]::InputEncoding = $utf8; [Console]::OutputEncoding = $utf8 } catch {}
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
try {
    Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class FreefallDpi {
    [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
}
"@
    [FreefallDpi]::SetProcessDpiAwarenessContext([IntPtr](-4)) | Out-Null
} catch {}
try {
    Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class FreefallMsg {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr SendMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, string lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr SendMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, StringBuilder lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr SendMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassNameW(IntPtr hWnd, StringBuilder lParam, int maxCount);
}
"@
} catch {}

$AE = [System.Windows.Automation.AutomationElement]
$TS = [System.Windows.Automation.TreeScope]
$script:Snap = @{}
$script:TableId = ''

$ACTION_TYPES = @(
    'Button', 'CheckBox', 'RadioButton', 'ComboBox', 'Edit', 'Document', 'Hyperlink', 'ListItem',
    'DataItem', 'MenuItem', 'TabItem', 'TreeItem', 'Slider', 'Spinner', 'SplitButton'
)
$SKIP = @('Pane', 'Group', 'Custom', 'TitleBar', 'ScrollBar', 'Thumb', 'Separator', 'ToolBar', 'MenuBar', 'Header', 'HeaderItem')

function Write-Resp($obj) {
    [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress -Depth 6))
    [Console]::Out.Flush()
}

function Get-Current($el) {
    try { return $el.Current } catch { return $null }
}

function Get-TypeName($el) {
    try {
        $n = $el.Current.ControlType.ProgrammaticName
        if ($n.StartsWith('ControlType.')) { return $n.Substring(12) }
        return $n
    } catch { return '' }
}

function Make-Match($w, [string]$via, [int]$order) {
    $c = Get-Current $w
    if ($null -eq $c) { return $null }
    try { $r = $c.BoundingRectangle } catch { return $null }
    return [pscustomobject]@{ El = $w; Title = [string]$c.Name; Pid = [int]$c.ProcessId; Class = [string]$c.ClassName; Via = $via
        Hwnd = [int64]$c.NativeWindowHandle; Left = [double]$r.Left; Top = [double]$r.Top
        Width = [double]$r.Width; Height = [double]$r.Height; Offscreen = [bool]$c.IsOffscreen; Order = $order }
}

function Find-TargetWindows([string]$app, [int64]$onlyHwnd = 0, [int]$onlyPid = 0) {
    if ($onlyHwnd -gt 0) {
        try {
            $w = $AE::FromHandle([IntPtr]$onlyHwnd)
            $m = Make-Match $w 'hwnd' 1
            if ($null -eq $m) { return @{ ok = $false; error = "window handle $onlyHwnd is not available" } }
            return @{ ok = $true; windows = @($m); pid_count = 1 }
        } catch {
            return @{ ok = $false; error = "window handle $onlyHwnd not found ($($_.Exception.Message))" }
        }
    }
    $name = $app.Trim()
    if ($name.ToLower().EndsWith('.exe')) { $name = $name.Substring(0, $name.Length - 4) }
    $procs = @()
    if ($onlyPid -gt 0) {
        $p = Get-Process -Id $onlyPid -ErrorAction SilentlyContinue
        if ($null -eq $p) { return @{ ok = $false; error = "no running process with pid $onlyPid" } }
        $procs = @($p); $name = [string]$p.ProcessName
    } else {
        $procs = @(Get-Process -Name $name -ErrorAction SilentlyContinue)
        if ($procs.Count -eq 0) { return @{ ok = $false; error = "no running process named '$name'; start the app first" } }
    }
    $pids = @{}
    foreach ($p in $procs) { $pids[[int]$p.Id] = $true }

    $root = $AE::RootElement
    $winCond = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
    $wins = $root.FindAll($TS::Children, $winCond)
    $matches = @()
    $idx = 0
    foreach ($w in $wins) {
        $idx++
        $c = Get-Current $w
        if ($null -eq $c) { continue }
        $wpid = [int]$c.ProcessId
        $cls = [string]$c.ClassName
        $title = [string]$c.Name
        if ($title.Length -eq 0) { continue }
        try { $r = $c.BoundingRectangle } catch { continue }
        if ($r.Width -lt 80 -or $r.Height -lt 60) { continue }
        if ($title -eq 'Program Manager' -or $cls -eq 'Progman' -or $cls -eq 'Shell_TrayWnd') { continue }
        $matched = $pids.ContainsKey($wpid)
        $via = 'process'
        if (-not $matched -and $cls -eq 'ApplicationFrameWindow') {
            # Store apps draw their frame through ApplicationFrameHost.exe; the
            # real process owns a CoreWindow descendant.
            foreach ($pidKey in $pids.Keys) {
                try {
                    $cond = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, [int]$pidKey)
                    $owned = $w.FindFirst($TS::Descendants, $cond)
                    if ($null -ne $owned) { $matched = $true; $via = 'frame-host'; break }
                } catch {}
            }
        }
        if (-not $matched) { continue }
        $matches += [pscustomobject]@{ El = $w; Title = $title; Pid = $wpid; Class = $cls; Via = $via
            Hwnd = [int64]$c.NativeWindowHandle; Left = [double]$r.Left; Top = [double]$r.Top
            Width = [double]$r.Width; Height = [double]$r.Height; Offscreen = [bool]$c.IsOffscreen; Order = $idx }
    }
    if ($matches.Count -eq 0) {
        $extra = ''
        if ($onlyPid -gt 0) { $extra = " (pid $onlyPid)" }
        return @{ ok = $false; error = "no visible top-level window found for '$name'$extra" }
    }
    # Prefer the frontmost on-screen non-minimized window (UIA order approximates z-order).
    $on = @($matches | Where-Object { -not $_.Offscreen -and $_.Height -ge 150 -and $_.Title.Length -gt 0 })
    if ($on.Count -eq 0) { $on = $matches }
    return @{ ok = $true; windows = $on; pid_count = $pids.Count }
}

function Make-Role([string]$typeName) {
    switch ($typeName) {
        'Button' { return 'AXButton' }
        'CheckBox' { return 'AXCheckBox' }
        'RadioButton' { return 'AXRadioButton' }
        'ComboBox' { return 'AXComboBox' }
        'Edit' { return 'AXTextField' }
        'Document' { return 'AXTextArea' }
        'Hyperlink' { return 'AXLink' }
        'ListItem' { return 'AXRow' }
        'DataItem' { return 'AXRow' }
        'MenuItem' { return 'AXMenuItem' }
        'TabItem' { return 'AXTab' }
        'TreeItem' { return 'AXRow' }
        'Slider' { return 'AXSlider' }
        'Spinner' { return 'AXIncrementor' }
        'SplitButton' { return 'AXMenuButton' }
        'Text' { return 'AXStaticText' }
        'Image' { return 'AXImage' }
        default { return $typeName }
    }
}

function Clean-Text([object]$value, [int]$max = 200) {
    if ($null -eq $value) { return '' }
    $s = [string]$value
    $s = ($s -replace '[\x00-\x1f\x7f]+', ' ') -replace '\s+', ' '
    $s = $s.Trim()
    if ($s.Length -gt $max) { $s = $s.Substring(0, $max) }
    return $s
}

function Get-Table([string]$app, [int64]$onlyHwnd = 0, [int]$onlyPid = 0) {
    $found = Find-TargetWindows $app $onlyHwnd $onlyPid
    if (-not $found.ok) { return $found }
    $win = $found.windows[0]
    $rootEl = $win.El
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
    $script:Snap = @{}
    $script:TableId = [guid]::NewGuid().ToString('N')
    $actionList = New-Object System.Collections.ArrayList
    $textList = New-Object System.Collections.ArrayList
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue($rootEl)
    $visited = 0
    while ($queue.Count -gt 0 -and $visited -lt 700) {
        $node = $queue.Dequeue()
        $visited++
        $c = Get-Current $node
        if ($null -eq $c) { continue }
        $type = ''
        try {
            $tp = $c.ControlType
            if ($null -ne $tp) {
                $pn = [string]$tp.ProgrammaticName
                if ($pn.StartsWith('ControlType.')) { $type = $pn.Substring(12) } else { $type = $pn }
            }
        } catch { $type = '' }
        $isContainer = ($type -eq '') -or ($type -eq 'Window' -and $visited -gt 1) -or ($type -in @('ToolBar', 'MenuBar', 'Header'))
        if (-not $isContainer) {
            try { $r = $c.BoundingRectangle } catch { $r = $null }
            if ($null -ne $r) {
                $name = Clean-Text $c.Name
                $off = [bool]$c.IsOffscreen
                $w = [double]$r.Width; $h = [double]$r.Height
                $visible = (-not $off) -and $w -gt 1 -and $h -gt 1
                $aid = Clean-Text $c.AutomationId 80
                $chromeBtn = $aid -in @('Minimize', 'Maximize', 'Close', 'SystemMenuBar')
                $skipType = $type -in @('TitleBar', 'ScrollBar', 'Separator', 'Thumb')
                if ($visible -and -not $chromeBtn -and -not $skipType -and $ACTION_TYPES -contains $type) {
                    $help = Clean-Text $c.HelpText 120
                    if ($name.Length -gt 0 -or $help.Length -gt 0 -or $type -eq 'Edit' -or $type -eq 'Document') {
                        $el = [ordered]@{
                            role = (Make-Role $type); title = $name; id = (Clean-Text $c.AutomationId 80)
                            label = ''; placeholder = $help; value = ''; enabled = [bool]$c.IsEnabled
                            x = [int][math]::Floor($r.Left); y = [int][math]::Floor($r.Top)
                            w = [int][math]::Ceiling($w); h = [int][math]::Ceiling($h)
                        }
                        if ($type -eq 'Edit' -or $type -eq 'Document' -or $type -eq 'ComboBox') {
                            $isPwd = $false
                            try { $isPwd = [bool]$c.IsPassword } catch {}
                            if ($isPwd) { $el = $null }  # never read or act on password fields
                            elseif ($name.Length -eq 0 -and $help.Length -eq 0) { $el.placeholder = (Clean-Text $c.AutomationId 80) }
                            if ($null -ne $el) {
                                try {
                                    $vp = $node.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
                                    $val = Clean-Text $vp.Current.Value 200
                                    if ($val.Length -gt 0 -and $val -ne $null) { $el.value = $val }
                                } catch {}
                            }
                        }
                        if ($null -ne $el) { [void]$actionList.Add(@{ El = $node; Type = $type; Name = $name; Data = $el; Kind = 'action' }) }
                    }
                } elseif ($visible -and -not $chromeBtn -and -not $skipType -and $type -eq 'Text' -and $name.Length -gt 0 -and $name.Length -le 120) {
                    $el = [ordered]@{
                        role = 'AXStaticText'; title = $name; id = ''; label = ''; placeholder = ''; value = ''
                        enabled = [bool]$c.IsEnabled; x = [int][math]::Floor($r.Left); y = [int][math]::Floor($r.Top)
                        w = [int][math]::Ceiling($w); h = [int][math]::Ceiling($h)
                    }
                    [void]$textList.Add(@{ El = $node; Type = $type; Name = $name; Data = $el; Kind = 'text' })
                } elseif ($visible -and -not $chromeBtn -and -not $skipType -and $w -gt 40 -and $h -gt 40 -and ($type -in @('Pane', 'Group', 'Custom', 'List', 'DataGrid', 'Table', 'Tree', 'Document'))) {
                    # Scrollable containers are not actionable buttons, but the model can scroll them with `scroll #N`.
                    $isScroll = $false
                    try {
                        $sp = $node.GetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern)
                        if ($null -ne $sp -and ($sp.Current.VerticallyScrollable -or $sp.Current.HorizontallyScrollable)) { $isScroll = $true }
                    } catch {}
                    if ($isScroll) {
                        $el = [ordered]@{
                            role = 'AXScrollArea'; title = $name; id = $aid; label = ''; placeholder = ''; value = ''
                            enabled = [bool]$c.IsEnabled; x = [int][math]::Floor($r.Left); y = [int][math]::Floor($r.Top)
                            w = [int][math]::Ceiling($w); h = [int][math]::Ceiling($h)
                        }
                        [void]$actionList.Add(@{ El = $node; Type = $type; Name = $name; Data = $el; Kind = 'scroll' })
                    }
                } elseif ($visible -and -not $skipType -and ($type -eq 'Pane' -or $type -eq 'Custom') -and $aid -match '^\d+$') {
                    # Legacy WinForms/Win32 controls often surface as Pane/Custom with AutomationId = HWND.
                    # Name them by their native window class so raw window messages can act on them.
                    $clsName = ''
                    try {
                        $sb = New-Object System.Text.StringBuilder 128
                        [void][FreefallMsg]::GetClassNameW([IntPtr][int64]$aid, $sb, 128)
                        $clsName = $sb.ToString().ToUpper()
                    } catch {}
                    $rawRole = ''
                    if ($clsName -match 'BUTTON') { $rawRole = 'AXButton' }
                    elseif ($clsName -match 'EDIT|RICHEDIT') { $rawRole = 'AXTextField' }
                    elseif ($clsName -match 'COMBOBOX') { $rawRole = 'AXComboBox' }
                    if ($rawRole -ne '') {
                        $ph = ''
                        if ($name.Length -eq 0 -and $rawRole -ne 'AXButton') { $ph = 'Edit' }
                        $el = [ordered]@{
                            role = $rawRole; title = $name; id = $aid; label = ''; placeholder = $ph; value = ''
                            enabled = [bool]$c.IsEnabled; x = [int][math]::Floor($r.Left); y = [int][math]::Floor($r.Top)
                            w = [int][math]::Ceiling($w); h = [int][math]::Ceiling($h)
                        }
                        [void]$actionList.Add(@{ El = $node; Type = $type; Name = $name; Data = $el; Kind = 'raw' })
                    }
                }
            }
        }
        # Enqueue children (bounded).
        try {
            $child = $walker.GetFirstChild($node)
            while ($null -ne $child -and $queue.Count -lt 800) {
                $queue.Enqueue($child)
                $child = $walker.GetNextSibling($child)
            }
        } catch {}
    }
    $maxInteractive = 110
    $maxTexts = 24
    $all = New-Object System.Collections.ArrayList
    foreach ($it in ($actionList | Select-Object -First $maxInteractive)) { [void]$all.Add($it) }
    foreach ($it in ($textList | Select-Object -First $maxTexts)) { [void]$all.Add($it) }
    $els = @()
    $n = 0
    foreach ($it in $all) {
        $n++
        $d = $it.Data
        $d.n = $n
        $els += $d
        $script:Snap[$n] = @{ El = $it.El; Type = $it.Type; Name = $it.Name; Role = $d.role }
    }
    return @{
        ok = $true; table = $script:TableId; elements = $els; visited = $visited
        window = @{ title = $win.Title; pid = $win.Pid; hwnd = $win.Hwnd; class = $win.Class; via = $win.Via
            left = $win.Left; top = $win.Top; width = $win.Width; height = $win.Height }
    }
}

function Invoke-Act($req) {
    $n = [int]$req.n
    $verb = [string]$req.verb
    if (-not $script:Snap.ContainsKey($n)) { return @{ ok = $false; error = "stale_target: element #$n is not in the current table" } }
    $item = $script:Snap[$n]
    $ae = $item.El
    try {
        $cur = $ae.Current
    } catch {
        return @{ ok = $false; error = "stale_target: element #$n is no longer available; read a new table" }
    }
    try {
        $type = ''
        $tp = $cur.ControlType
        if ($null -ne $tp) {
            $pn = [string]$tp.ProgrammaticName
            if ($pn.StartsWith('ControlType.')) { $type = $pn.Substring(12) } else { $type = $pn }
        }
    } catch { return @{ ok = $false; error = "stale_target: element #$n changed" } }
    if ($type -ne $item.Type) { return @{ ok = $false; error = "stale_target: element #$n changed type from $($item.Type) to $type" } }
    $name = Clean-Text $cur.Name
    if ($name -ne $item.Name) { return @{ ok = $false; error = "stale_target: element #$n changed name; read a new table" } }
    $isPwd = $false
    try { $isPwd = [bool]$cur.IsPassword } catch {}
    if ($isPwd) { return @{ ok = $false; error = "element #$n is a password field; refusing" } }
    if (-not [bool]$cur.IsEnabled) { return @{ ok = $false; error = "element #$n is disabled" } }
    $natHwnd = [int64]0
    try { $natHwnd = [int64]$cur.NativeWindowHandle } catch {}
    if ($natHwnd -eq 0) {
        $curAid = Clean-Text $cur.AutomationId 40
        if ($curAid -match '^\d+$') { $natHwnd = [int64]$curAid }
    }
    $forceRaw = ($req.force_raw -eq $true)
    $via = ''
    try {
        if ($verb -eq 'el_press') {
            $done = $false
            if (-not $forceRaw) {
            foreach ($pair in @(
                @([System.Windows.Automation.InvokePattern]::Pattern, 'InvokePattern', 'Invoke'),
                @([System.Windows.Automation.TogglePattern]::Pattern, 'TogglePattern', 'Toggle'),
                @([System.Windows.Automation.SelectionItemPattern]::Pattern, 'SelectionItemPattern', 'Select'),
                @([System.Windows.Automation.ExpandCollapsePattern]::Pattern, 'ExpandCollapsePattern', 'Expand')
            )) {
                try {
                    $pat = $ae.GetCurrentPattern($pair[0])
                    if ($null -ne $pat) {
                        if ($pair[2] -eq 'Invoke') { $pat.Invoke() }
                        elseif ($pair[2] -eq 'Toggle') { $pat.Toggle() }
                        elseif ($pair[2] -eq 'Select') { $pat.Select() }
                        else { $pat.Expand() }
                        $via = $pair[1]; $done = $true; break
                    }
                } catch {}
            }
            }
            if (-not $done) {
                if ($type -eq 'Edit' -or $type -eq 'Document' -or $type -eq 'ComboBox') { $ae.SetFocus(); $via = 'SetFocus' }
                elseif ($natHwnd -ne 0 -and ($item.Role -in @('AXButton', 'AXCheckBox', 'AXRadioButton', 'AXMenuButton'))) {
                    # Raw window message: BM_CLICK to the control's own window, no UIA InvokePattern needed.
                    [void][FreefallMsg]::SendMessageW([IntPtr]$natHwnd, 0x00F5, [IntPtr]::Zero, [IntPtr]::Zero)
                    $via = 'raw:BM_CLICK'
                }
                else { return @{ ok = $false; error = "element #$n ($($item.Role)) does not support Invoke, Toggle, Select or Expand in Background mode and has no native handle for raw BM_CLICK" } }
            }
        } elseif ($verb -eq 'el_type') {
            $text = [string]$req.text
            $pat = $null
            if (-not $forceRaw) {
                try { $pat = $ae.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern) } catch {}
            }
            if ($null -ne $pat) {
                $pat.SetValue($text); $via = 'ValuePattern'
            } elseif ($natHwnd -ne 0) {
                # Raw window messages to the control's own HWND: WM_SETTEXT, then read back with WM_GETTEXT;
                # if that fails, select all (EM_SETSEL) and replace (EM_REPLACESEL).
                $WM_SETTEXT = 0x000C; $WM_GETTEXT = 0x000D; $WM_GETTEXTLENGTH = 0x000E; $EM_SETSEL = 0x00B1; $EM_REPLACESEL = 0x00C2
                $want = ($text -replace "`r`n", "`n")
                [void][FreefallMsg]::SendMessageW([IntPtr]$natHwnd, $WM_SETTEXT, [IntPtr]::Zero, $text)
                Start-Sleep -Milliseconds 50
                $got = ''
                for ($try = 0; $try -lt 2; $try++) {
                    $len = [int][FreefallMsg]::SendMessageW([IntPtr]$natHwnd, $WM_GETTEXTLENGTH, [IntPtr]::Zero, [IntPtr]::Zero)
                    $sb = New-Object System.Text.StringBuilder ($len + 2)
                    [void][FreefallMsg]::SendMessageW([IntPtr]$natHwnd, $WM_GETTEXT, [IntPtr]($len + 1), $sb)
                    $got = ($sb.ToString() -replace "`r`n", "`n")
                    if ($got -eq $want) { break }
                    if ($try -eq 0) {
                        [void][FreefallMsg]::SendMessageW([IntPtr]$natHwnd, $EM_SETSEL, [IntPtr]0, [IntPtr](-1))
                        [void][FreefallMsg]::SendMessageW([IntPtr]$natHwnd, $EM_REPLACESEL, [IntPtr]1, $text)
                        Start-Sleep -Milliseconds 50
                    }
                }
                if ($got -ne $want) {
                    $preview = $got.Substring(0, [Math]::Min(60, $got.Length))
                    return @{ ok = $false; error = "raw WM_SETTEXT readback mismatch on element #$n (got '$preview'); use Drive mode" }
                }
                $via = 'raw:WM_SETTEXT'
            } else {
                return @{ ok = $false; error = "element #$n has no ValuePattern and no native window handle for raw input; use Drive mode" }
            }
        } elseif ($verb -eq 'el_focus') {
            $ae.SetFocus(); $via = 'SetFocus'
        } elseif ($verb -eq 'el_scroll') {
            $dir = ([string]$req.direction).ToLower()
            $count = [int]$req.count
            if ($count -lt 1) { $count = 1 }
            if ($count -gt 10) { $count = 10 }
            $pat = $ae.GetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern)
            if ($null -eq $pat) { return @{ ok = $false; error = "element #$n does not support ScrollPattern in Background mode" } }
            $SC = [System.Windows.Automation.ScrollAmount]
            if ($dir -eq 'down' -or $dir -eq 'up') {
                if (-not $pat.Current.VerticallyScrollable) { return @{ ok = $false; error = "element #$n is not vertically scrollable" } }
                for ($i = 0; $i -lt $count; $i++) {
                    if ($dir -eq 'down') { $pat.Scroll($SC::NoAmount, $SC::LargeIncrement) } else { $pat.Scroll($SC::NoAmount, $SC::LargeDecrement) }
                    Start-Sleep -Milliseconds 70
                }
                $via = 'ScrollPattern'
            } elseif ($dir -eq 'right' -or $dir -eq 'left') {
                if (-not $pat.Current.HorizontallyScrollable) { return @{ ok = $false; error = "element #$n is not horizontally scrollable" } }
                for ($i = 0; $i -lt $count; $i++) {
                    if ($dir -eq 'right') { $pat.Scroll($SC::LargeIncrement, $SC::NoAmount) } else { $pat.Scroll($SC::LargeDecrement, $SC::NoAmount) }
                    Start-Sleep -Milliseconds 70
                }
                $via = 'ScrollPattern'
            } else {
                return @{ ok = $false; error = "unknown scroll direction '$dir'; use up, down, left or right" }
            }
        } else {
            return @{ ok = $false; error = "unknown element verb $verb" }
        }
    } catch {
        return @{ ok = $false; error = "stale_target: element #$n action failed ($($_.Exception.Message))" }
    }
    Start-Sleep -Milliseconds 120
    return @{ ok = $true; via = $via }
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    if ($line.Trim().Length -eq 0) { continue }
    $resp = $null
    try {
        $req = $line | ConvertFrom-Json
        $op = [string]$req.op
        if ($op -eq 'quit') { Write-Resp @{ ok = $true }; break }
        elseif ($op -eq 'probe') {
            $found = Find-TargetWindows ([string]$req.app) ([int64]$req.hwnd) ([int]$req.pid)
            if (-not $found.ok) { $resp = @{ ok = $false; error = $found.error } }
            else {
                $w = $found.windows[0]
                $resp = @{ ok = $true; title = $w.Title; pid = $w.Pid; hwnd = $w.Hwnd; class = $w.Class; via = $w.Via; left = $w.Left; top = $w.Top; width = $w.Width; height = $w.Height; windows = $found.windows.Count }
            }
        }
        elseif ($op -eq 'table') { $resp = Get-Table ([string]$req.app) ([int64]$req.hwnd) ([int]$req.pid) }
        elseif ($op -eq 'act') { $resp = Invoke-Act $req }
        else { $resp = @{ ok = $false; error = "unknown op $op" } }
    } catch {
        $ln = $_.InvocationInfo.ScriptLineNumber
        $resp = @{ ok = $false; error = ("helper error at line ${ln}: " + $_.Exception.Message) }
    }
    Write-Resp $resp
}
