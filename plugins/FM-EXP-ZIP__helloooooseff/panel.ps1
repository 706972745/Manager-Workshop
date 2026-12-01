# FontManager ZIP export plugin - Windows UI helper.
#
# ============================ ENCODING CONTRACT ============================
# Read this before editing, it already broke once:
#
#   1. This file MUST stay PURE ASCII. Zero bytes >= 0x80, anywhere:
#      no Chinese comments, no Chinese literals, no typographic quotes.
#   2. Line endings MUST stay CRLF and the file MUST be saved as UTF-8 *with BOM*.
#   3. Every human readable string travels as base64 ("b64:..."). The caller
#      (ui.py) encodes it with E-encoding on the Python side, D() decodes it here.
#      That is how Chinese labels and Windows paths survive the trip.
#
# Why the strictness: Windows PowerShell 5.1 decodes a BOM-less script with the
# active ANSI code page (GBK on zh-CN), so UTF-8 Chinese bytes become mojibake and
# the parser can swallow the following line. A single Chinese comment sitting above
# "$W = 700" did exactly that: the width assignment was commented out, $W stayed
# empty, and the pick dialog collapsed into a 136px wide vertical strip.
# The BOM is the second safety net: with it PS 5.1 decodes the file as UTF-8 no
# matter what the ANSI code page says.
#
# Strings also go base64 because PS 5.1 ConvertFrom-Json / ConvertTo-Json mangle
# both "\" and "/" (C:\Users becomes C://Users). Base64 sidesteps escaping.
#
#   powershell -STA -File panel.ps1 -Mode pick -InFile in.json -OutFile out.json
#
# Modes: pick (multi-select list) / choose (single select list) /
#        settings (text + bool fields) / folder (FolderBrowserDialog) /
#        message (native MessageBox)
# Result: UTF-8 (no BOM) JSON, { ok: true, ... } or { ok: false, error: "..." }
param(
    [string]$Mode = "pick",
    [string]$InFile = "",
    [string]$OutFile = "",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$Utf8 = New-Object System.Text.UTF8Encoding($false)
$script:DryRunMode = [bool]$DryRun
$script:UiFont = $null

function D($value) {
    if ($value -is [string] -and $value.StartsWith("b64:")) {
        try {
            $bytes = [Convert]::FromBase64String($value.Substring(4))
            return [System.Text.Encoding]::UTF8.GetString($bytes)
        } catch {
            return ""
        }
    }
    return $value
}

function E($value) {
    if ($null -eq $value) { return "" }
    if ($value -is [string]) {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($value)
        return "b64:" + [Convert]::ToBase64String($bytes)
    }
    return $value
}

function Read-Cfg($path) {
    $raw = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    return $raw | ConvertFrom-Json
}

function Write-Result($obj) {
    $json = $obj | ConvertTo-Json -Depth 8 -Compress
    [System.IO.File]::WriteAllText($OutFile, $json, $Utf8)
}

function Get-Text($obj, $name, $fallback) {
    if ($null -eq $obj) { return $fallback }
    $raw = $obj.$name
    if ($null -eq $raw) { return $fallback }
    $text = [string](D $raw)
    if ([string]::IsNullOrWhiteSpace($text)) { return $fallback }
    return $text
}

# ---------------------------------------------------------------------------
# Native look and feel helpers
# ---------------------------------------------------------------------------

# Base font = whatever the shell uses for its own dialogs (MessageBoxFont is
# Microsoft YaHei UI 9 on zh-CN Windows, Segoe UI 9 elsewhere). Only when that
# is unavailable do we fall back to a name from the installed font list.
function Get-BaseUiFont {
    try {
        $f = [System.Drawing.SystemFonts]::MessageBoxFont
        if ($null -ne $f) { return $f }
    } catch { }
    try {
        $f = [System.Drawing.SystemFonts]::IconTitleFont
        if ($null -ne $f) { return $f }
    } catch { }

    $installed = @()
    try {
        $col = New-Object System.Drawing.Text.InstalledFontCollection
        foreach ($fam in $col.Families) { $installed += [string]$fam.Name }
    } catch { }
    foreach ($name in @("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "Tahoma")) {
        if ($installed -contains $name) {
            try {
                return (New-Object System.Drawing.Font($name, 9, [System.Drawing.FontStyle]::Regular, [System.Drawing.GraphicsUnit]::Point))
            } catch { }
        }
    }
    return $null
}

# Derive a font from the base UI font; size 0 / null means "inherit default size".
function New-UiFont($size, $bold) {
    $base = $script:UiFont
    if ($null -eq $base) { return $null }
    $emSize = $base.Size
    if ($null -ne $size -and [double]$size -gt 0) { $emSize = [double]$size }
    $style = [System.Drawing.FontStyle]::Regular
    if ($bold) { $style = [System.Drawing.FontStyle]::Bold }
    try {
        return (New-Object System.Drawing.Font($base.FontFamily, $emSize, $style, $base.Unit))
    } catch {
        return $base
    }
}

function New-Label($text, $x, $y, $w, $h, $size, $color) {
    $l = New-Object System.Windows.Forms.Label
    $l.Text = $text
    $l.AutoSize = $false
    $l.Location = New-Object System.Drawing.Point($x, $y)
    $l.Size = New-Object System.Drawing.Size($w, $h)
    $f = New-UiFont $size $false
    if ($null -ne $f) { $l.Font = $f }
    if ($null -ne $color) { $l.ForeColor = $color }
    return $l
}

# Working area of the monitor the dialog will appear on: the owner window's
# monitor when the caller sent ownerRect, otherwise the primary monitor.
function Get-WorkArea($cfg) {
    $area = $null
    $vals = Get-OwnerRect $cfg
    if ($null -ne $vals) {
        try {
            $r = New-Object System.Drawing.Rectangle($vals[0], $vals[1], ($vals[2] - $vals[0]), ($vals[3] - $vals[1]))
            $s = [System.Windows.Forms.Screen]::FromRectangle($r)
            if ($null -ne $s) { $area = $s.WorkingArea }
        } catch { $area = $null }
    }
    if ($null -eq $area) { $area = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea }
    return $area
}

# Returns @(left, top, right, bottom) of the owner window, or $null.
function Get-OwnerRect($cfg) {
    if ($null -eq $cfg) { return $null }
    $raw = $cfg.ownerRect
    if ($null -eq $raw) { return $null }
    try {
        $vals = @($raw)
        if ($vals.Count -ne 4) { return $null }
        $l = [int]$vals[0]
        $t = [int]$vals[1]
        $r = [int]$vals[2]
        $b = [int]$vals[3]
        if (($r - $l) -lt 160 -or ($b - $t) -lt 120) { return $null }
        return @($l, $t, $r, $b)
    } catch {
        return $null
    }
}

# Clamp a preferred width into [minimum, work area width - 80] so the dialog can
# never be wider than the screen on small displays or high DPI scaling.
function Limit-Width($preferred, $minimum, $area) {
    $w = [int]$preferred
    if ($w -lt [int]$minimum) { $w = [int]$minimum }
    $cap = [int]($area.Width - 80)
    if ($cap -lt [int]$minimum) { $cap = [int]$minimum }
    if ($w -gt $cap) { $w = $cap }
    return $w
}

# Place the dialog over the owner window (CenterParent equivalent across
# processes) or centre it on screen when no owner rectangle is known.
function Set-DialogPlacement($form, $cfg) {
    $vals = Get-OwnerRect $cfg
    if ($null -eq $vals) {
        $form.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
        return
    }
    $rect = New-Object System.Drawing.Rectangle($vals[0], $vals[1], ($vals[2] - $vals[0]), ($vals[3] - $vals[1]))
    $area = Get-WorkArea $cfg
    $x = [int]($rect.Left + [Math]::Round((($rect.Width - $form.Width) / 2)))
    $y = [int]($rect.Top + [Math]::Round((($rect.Height - $form.Height) / 2)))
    if ($x -lt $area.Left) { $x = $area.Left + 12 }
    if ($y -lt $area.Top) { $y = $area.Top + 12 }
    if (($x + $form.Width) -gt $area.Right) { $x = $area.Right - $form.Width - 12 }
    if (($y + $form.Height) -gt $area.Bottom) { $y = $area.Bottom - $form.Height - 12 }
    if ($x -lt $area.Left) { $x = $area.Left }
    if ($y -lt $area.Top) { $y = $area.Top }
    $form.StartPosition = [System.Windows.Forms.FormStartPosition]::Manual
    $form.Location = New-Object System.Drawing.Point($x, $y)
}

# Native message box for error / empty-selection feedback. Text comes from the
# caller already decoded (a MessageBox never sees JSON, so no base64 needed).
#
# ORDER MATTERS: always Write-Result BEFORE calling this. The box is modal and
# blocks until the user clicks it, so writing afterwards would leave the caller
# (ui.py) waiting on its timeout while the user stares at a box nobody told it about.
function Show-NativeMessage($text, $heading, $icon) {
    if ($script:DryRunMode) { return }
    if ([string]::IsNullOrWhiteSpace($text)) { return }
    if ([string]::IsNullOrWhiteSpace($heading)) { $heading = "FontManager" }
    $ic = [System.Windows.Forms.MessageBoxIcon]::Information
    if ($icon -eq "warning") { $ic = [System.Windows.Forms.MessageBoxIcon]::Warning }
    if ($icon -eq "error") { $ic = [System.Windows.Forms.MessageBoxIcon]::Error }
    try {
        [void][System.Windows.Forms.MessageBox]::Show(
            $text,
            $heading,
            [System.Windows.Forms.MessageBoxButtons]::OK,
            $ic)
    } catch { }
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

$script:UiFont = Get-BaseUiFont

try {
    $cfg = Read-Cfg $InFile
    if ($null -eq $cfg -and -not $DryRun) {
        Write-Result @{ ok = $false; error = "missing config" }
        Show-NativeMessage "The UI configuration file is missing, so no dialog can be shown." "FontManager" "error"
        exit 0
    }

    $msgTitle = Get-Text $cfg "msgTitle" "FontManager"
    $msgNoSelection = Get-Text $cfg "msgNoSelection" "Nothing was selected."
    $work = Get-WorkArea $cfg

    # ---------------- folder picker ----------------
    if ($Mode -eq "folder") {
        $start = Get-Text $cfg "value" ""
        if ($DryRun) {
            Write-Result @{ ok = $true; path = (E $start) }
            exit 0
        }
        $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
        $dlg.Description = (Get-Text $cfg "description" "Choose a folder")
        $dlg.ShowNewFolderButton = $true
        if ($start -and (Test-Path -LiteralPath $start)) { $dlg.SelectedPath = $start }
        if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
            Write-Result @{ ok = $true; path = (E $dlg.SelectedPath) }
        } else {
            Write-Result @{ ok = $false }
        }
        exit 0
    }

    # ---------------- native message box ----------------
    # Used for plain feedback (failure lists, "not in any collection", ...).
    # Result is written FIRST: the box is modal and blocks until the user clicks it.
    if ($Mode -eq "message") {
        $text = Get-Text $cfg "text" ""
        $heading = Get-Text $cfg "title" "FontManager"
        $icon = Get-Text $cfg "icon" "info"
        Write-Result @{ ok = $true }
        Show-NativeMessage $text $heading $icon
        exit 0
    }

    # ---------------- shared window shell ----------------
    $form = New-Object System.Windows.Forms.Form
    $form.Text = (Get-Text $cfg "title" "FontManager")
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.ShowIcon = $false
    $form.ShowInTaskbar = $false
    $form.TopMost = $true
    if ($null -ne $script:UiFont) { $form.Font = $script:UiFont }
    $form.Add_Shown({ $form.Activate() })

    $okText = Get-Text $cfg "okText" "OK"
    $cancelText = Get-Text $cfg "cancelText" "Cancel"
    $noteText = Get-Text $cfg "note" ""
    $titleSize = 0
    if ($null -ne $script:UiFont) { $titleSize = [double]$script:UiFont.Size + 3 }

    # ---------------- choose mode (single select list) ----------------
    # A ListBox is the native single-select control; Windows has no native
    # radio-list dialog, so this is as native as it gets.
    if ($Mode -eq "choose") {
        $items = @($cfg.items | Where-Object { $null -ne $_ })
        $W = 560
        if (-not $W -or $W -lt 480) { $W = 560 }
        $W = Limit-Width $W 480 $work

        $margin = 14
        $innerW = $W - (2 * $margin)
        $listTop = 62
        $listH = 240
        $listMinH = 120
        $btnH = 30

        $chrome = $listTop + 6 + 2 + $btnH + 40
        $maxH = [int]($work.Height - 60)
        if ($maxH -lt ($chrome + $listMinH)) { $maxH = $chrome + $listMinH }
        $listH = [int][Math]::Min($listH, ($maxH - $chrome))
        if ($listH -lt $listMinH) { $listH = $listMinH }

        $form.Controls.Add((New-Label (Get-Text $cfg "title" "") $margin 12 $innerW 22 $titleSize $null))
        $form.Controls.Add((New-Label (Get-Text $cfg "subtitle" "") $margin 36 $innerW 20 0 ([System.Drawing.Color]::FromArgb(110, 110, 118))))

        $list = New-Object System.Windows.Forms.ListBox
        $list.Location = New-Object System.Drawing.Point($margin, $listTop)
        $list.Size = New-Object System.Drawing.Size($innerW, $listH)
        $list.IntegralHeight = $false
        if ($null -ne $script:UiFont) { $list.Font = $script:UiFont }
        foreach ($it in $items) { [void]$list.Items.Add([string](D $it.text)) }
        $form.Controls.Add($list)

        $sel = 0
        if ($null -ne $cfg.selected) {
            try { $sel = [int]$cfg.selected } catch { $sel = 0 }
        }
        if ($list.Items.Count -gt 0) {
            if ($sel -lt 0 -or $sel -ge $list.Items.Count) { $sel = 0 }
            $list.SelectedIndex = $sel
        }

        $noteY = $listTop + $listH + 8
        $btnY = $noteY + $btnH
        $form.ClientSize = New-Object System.Drawing.Size($W, ($btnY + 40))

        $btnCancelX = $W - $margin - 90
        $btnOkX = $btnCancelX - 6 - 90

        $btnOk = New-Object System.Windows.Forms.Button
        $btnOk.Text = $okText
        $btnOk.Location = New-Object System.Drawing.Point($btnOkX, $btnY)
        $btnOk.Size = New-Object System.Drawing.Size(90, $btnH)
        $btnOk.DialogResult = [System.Windows.Forms.DialogResult]::OK
        $form.Controls.Add($btnOk)

        $btnCancel = New-Object System.Windows.Forms.Button
        $btnCancel.Text = $cancelText
        $btnCancel.Location = New-Object System.Drawing.Point($btnCancelX, $btnY)
        $btnCancel.Size = New-Object System.Drawing.Size(90, $btnH)
        $btnCancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
        $form.Controls.Add($btnCancel)

        if ($noteText) {
            $form.Controls.Add((New-Label $noteText $margin $noteY $innerW 20 0 ([System.Drawing.Color]::FromArgb(140, 140, 148))))
        }

        # Double click = pick and close, the way every list dialog behaves.
        $list.Add_DoubleClick({
            if ($list.SelectedIndex -ge 0) {
                $form.DialogResult = [System.Windows.Forms.DialogResult]::OK
                $form.Close()
            }
        })
        $form.AcceptButton = $btnOk
        $form.CancelButton = $btnCancel
        Set-DialogPlacement $form $cfg

        if ($DryRun) {
            $index = $sel
            if ($list.Items.Count -eq 0) { $index = -1 }
            $form.Dispose()
            Write-Result @{ ok = $true; index = $index }
            exit 0
        }

        if ($form.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
            Write-Result @{ ok = $false }
            exit 0
        }
        $index = $list.SelectedIndex
        if ($index -lt 0) {
            Write-Result @{ ok = $false; error = "nothing selected" }
            Show-NativeMessage $msgNoSelection $msgTitle "warning"
            exit 0
        }
        Write-Result @{ ok = $true; index = $index }
        exit 0
    }

    # ---------------- pick mode ----------------
    if ($Mode -eq "pick") {
        # Filter $null: a missing "items" key would otherwise leave one blank row
        # in the list ($null inside @() still counts as an element).
        $items = @($cfg.items | Where-Object { $null -ne $_ })

        # A list row has to fit family, faces, target file and size, so this
        # dialog is wider than the settings panel.
        $W = 700
        # Defensive: if the assignment above is ever damaged, keep 700 instead of
        # collapsing the dialog (that is exactly how this dialog broke before).
        if (-not $W -or $W -lt 480) { $W = 700 }
        $W = Limit-Width $W 480 $work

        $margin = 14
        $listTop = 62
        $listH = 292
        $listMinH = 160
        $btnH = 30
        $innerW = $W - (2 * $margin)

        # Height of everything except the list, so the list can give way on short screens.
        $optH = 0
        if ($null -ne $cfg.option) { $optH = 32 }
        $dirH = 0
        if ($null -ne $cfg.showDir -and [bool]$cfg.showDir) { $dirH = 30 }
        $chrome = $listTop + 6 + $optH + $dirH + 2 + $btnH + 40
        $maxH = [int]($work.Height - 60)
        if ($maxH -lt ($chrome + $listMinH)) { $maxH = $chrome + $listMinH }
        $listH = [int][Math]::Min($listH, ($maxH - $chrome))
        if ($listH -lt $listMinH) { $listH = $listMinH }

        $form.Controls.Add((New-Label (Get-Text $cfg "title" "") $margin 12 $innerW 22 $titleSize $null))
        $form.Controls.Add((New-Label (Get-Text $cfg "subtitle" "") $margin 36 $innerW 20 0 ([System.Drawing.Color]::FromArgb(110, 110, 118))))

        # CheckedListBox is the native multi-select control; Windows has no native
        # "checkbox list dialog", so this is as native as it gets.
        $list = New-Object System.Windows.Forms.CheckedListBox
        $list.Location = New-Object System.Drawing.Point($margin, $listTop)
        $list.Size = New-Object System.Drawing.Size($innerW, $listH)
        $list.IntegralHeight = $false
        $list.CheckOnClick = $true
        $list.HorizontalScrollbar = $true
        if ($null -ne $script:UiFont) { $list.Font = $script:UiFont }
        foreach ($it in $items) {
            $text = [string](D $it.text)
            $checked = $false
            if ($null -ne $it.checked) { $checked = [bool]$it.checked }
            [void]$list.Items.Add($text, $checked)
        }
        $form.Controls.Add($list)

        $state = @{ all = $false; dir = (Get-Text $cfg "dirPath" "") }
        $y = $listTop + $listH + 6

        # optional single option checkbox (e.g. exclude system fonts)
        $opt = $cfg.option
        $cbOpt = $null
        if ($null -ne $opt) {
            $cbOpt = New-Object System.Windows.Forms.CheckBox
            $cbOpt.Text = [string](D $opt.text)
            $cbOpt.Location = New-Object System.Drawing.Point($margin, $y)
            $cbOpt.Size = New-Object System.Drawing.Size($innerW, 24)
            if ($null -ne $script:UiFont) { $cbOpt.Font = $script:UiFont }
            if ($null -ne $opt.checked) { $cbOpt.Checked = [bool]$opt.checked }
            $form.Controls.Add($cbOpt)
            $y += 32
        }

        # export folder row: label + full path + browse button (skipped when not sent)
        $showDir = ($null -ne $cfg.showDir -and [bool]$cfg.showDir)
        $lblDir = $null
        $tip = $null
        if ($showDir) {
            $dirBtnW = 74
            $btnDirX = $W - $margin - $dirBtnW
            $dirLblW = 58
            $lblDirX = $margin + $dirLblW + 2
            $form.Controls.Add((New-Label (Get-Text $cfg "dirLabel" "Export to") $margin $y $dirLblW 20 0 $null))
            $lblDir = New-Object System.Windows.Forms.Label
            $lblDir.Text = $state.dir
            $lblDir.AutoSize = $false
            $lblDir.Location = New-Object System.Drawing.Point($lblDirX, $y)
            $lblDir.Size = New-Object System.Drawing.Size(($btnDirX - 6 - $lblDirX), 20)
            if ($null -ne $script:UiFont) { $lblDir.Font = $script:UiFont }
            $lblDir.AutoEllipsis = $true
            $lblDir.ForeColor = [System.Drawing.Color]::FromArgb(60, 60, 68)
            $form.Controls.Add($lblDir)
            $tip = New-Object System.Windows.Forms.ToolTip
            $tip.SetToolTip($lblDir, $state.dir)

            $btnDir = New-Object System.Windows.Forms.Button
            $btnDir.Text = (Get-Text $cfg "browseText" "...")
            $btnDir.Location = New-Object System.Drawing.Point($btnDirX, ($y - 4))
            $btnDir.Size = New-Object System.Drawing.Size($dirBtnW, 26)
            $form.Controls.Add($btnDir)
            $browsePrompt = Get-Text $cfg "browseTitle" "Choose folder"
            $btnDir.Add_Click({
                param($sender, $args)
                $d = New-Object System.Windows.Forms.FolderBrowserDialog
                $d.Description = $browsePrompt
                $d.ShowNewFolderButton = $true
                if ($state.dir -and (Test-Path -LiteralPath $state.dir)) { $d.SelectedPath = $state.dir }
                if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
                    $state.dir = $d.SelectedPath
                    $lblDir.Text = $state.dir
                    $tip.SetToolTip($lblDir, $state.dir)
                }
            })
            $y += 30
        }

        $noteY = $y + 2
        $btnY = $noteY + $btnH
        $form.ClientSize = New-Object System.Drawing.Size($W, ($btnY + 40))

        $btnAll = New-Object System.Windows.Forms.Button
        $btnAll.Text = (Get-Text $cfg "allText" "Select all")
        $btnAll.Location = New-Object System.Drawing.Point($margin, $btnY)
        $btnAll.Size = New-Object System.Drawing.Size(160, $btnH)
        $form.Controls.Add($btnAll)

        $btnCancelX = $W - $margin - 90
        $btnOkX = $btnCancelX - 6 - 90

        $btnOk = New-Object System.Windows.Forms.Button
        $btnOk.Text = $okText
        $btnOk.Location = New-Object System.Drawing.Point($btnOkX, $btnY)
        $btnOk.Size = New-Object System.Drawing.Size(90, $btnH)
        $btnOk.DialogResult = [System.Windows.Forms.DialogResult]::OK
        $form.Controls.Add($btnOk)

        $btnCancel = New-Object System.Windows.Forms.Button
        $btnCancel.Text = $cancelText
        $btnCancel.Location = New-Object System.Drawing.Point($btnCancelX, $btnY)
        $btnCancel.Size = New-Object System.Drawing.Size(90, $btnH)
        $btnCancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
        $form.Controls.Add($btnCancel)

        if ($noteText) {
            $form.Controls.Add((New-Label $noteText $margin $noteY $innerW 20 0 ([System.Drawing.Color]::FromArgb(140, 140, 148))))
        }

        $btnAll.Add_Click({
            $state.all = -not $state.all
            for ($i = 0; $i -lt $list.Items.Count; $i++) { $list.SetItemChecked($i, $state.all) }
        })
        $form.AcceptButton = $btnOk
        $form.CancelButton = $btnCancel
        Set-DialogPlacement $form $cfg

        $collect = {
            $picked = @()
            for ($i = 0; $i -lt $list.Items.Count; $i++) {
                if ($list.GetItemChecked($i)) { $picked += $i }
            }
            $res = @{ selected = @($picked) }
            if ($null -ne $cbOpt) { $res.exclude = [bool]$cbOpt.Checked }
            if ($showDir) { $res.dir = (E $state.dir) }
            return $res
        }

        if ($DryRun) {
            $res = & $collect
            $res.ok = $true
            $res.count = $list.Items.Count
            $form.Dispose()
            Write-Result $res
            exit 0
        }

        if ($form.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
            Write-Result @{ ok = $false }
            exit 0
        }
        $res = & $collect
        if ($res.selected.Count -eq 0) {
            # Write the result FIRST: the native box blocks until the user clicks
            # it, and the caller must never wait on a modal dialog to get its JSON.
            Write-Result @{ ok = $false; error = "nothing selected" }
            Show-NativeMessage $msgNoSelection $msgTitle "warning"
            exit 0
        }
        $res.ok = $true
        Write-Result $res
        exit 0
    }

    # ---------------- settings mode ----------------
    if ($Mode -eq "settings") {
        # Same $null filter as the pick list, so a missing "fields" key yields an
        # empty form instead of one phantom row.
        $fields = @($cfg.fields | Where-Object { $null -ne $_ })

        $SW = 604
        # Defensive in the same spirit as the pick width above.
        if (-not $SW -or $SW -lt 480) { $SW = 604 }
        $SW = Limit-Width $SW 480 $work

        $margin = 14
        $innerW = $SW - (2 * $margin)
        $btnH = 30
        $browseW = 84
        $tbBrowseW = $innerW - $browseW - 6
        $browseX = $margin + $tbBrowseW + 6
        $y = 16

        $form.Controls.Add((New-Label (Get-Text $cfg "heading" (Get-Text $cfg "title" "")) $margin $y $innerW 24 $titleSize $null))
        $y += 34
        $form.Controls.Add((New-Label (Get-Text $cfg "subtitle" "") $margin $y $innerW 20 0 ([System.Drawing.Color]::FromArgb(110, 110, 118))))
        $y += 30

        $textBoxes = @{}
        $checkBoxes = @{}
        $order = New-Object System.Collections.ArrayList

        foreach ($f in $fields) {
            $key = [string]$f.key
            $label = [string](D $f.label)
            $type = [string]$f.type
            [void]$order.Add($key)
            if ($type -eq "bool") {
                $cb = New-Object System.Windows.Forms.CheckBox
                $cb.Text = $label
                $cb.Location = New-Object System.Drawing.Point($margin, $y)
                $cb.Size = New-Object System.Drawing.Size($innerW, 24)
                if ($null -ne $script:UiFont) { $cb.Font = $script:UiFont }
                if ($null -ne $f.value) { $cb.Checked = [bool]$f.value }
                $form.Controls.Add($cb)
                $checkBoxes[$key] = $cb
                $y += 32
            } else {
                $form.Controls.Add((New-Label $label $margin $y $innerW 20 0 $null))
                $y += 22
                $tb = New-Object System.Windows.Forms.TextBox
                $tb.Location = New-Object System.Drawing.Point($margin, $y)
                if ($null -ne $script:UiFont) { $tb.Font = $script:UiFont }
                $tb.Text = [string](D $f.value)
                $canBrowse = ($null -ne $f.browse -and [bool]$f.browse)
                if ($canBrowse) {
                    $tb.Size = New-Object System.Drawing.Size($tbBrowseW, 26)
                } else {
                    $tb.Size = New-Object System.Drawing.Size($innerW, 26)
                }
                $form.Controls.Add($tb)
                $textBoxes[$key] = $tb
                if ($canBrowse) {
                    $btn = New-Object System.Windows.Forms.Button
                    $btn.Text = (Get-Text $cfg "browseText" "...")
                    $btn.Location = New-Object System.Drawing.Point($browseX, $y)
                    $btn.Size = New-Object System.Drawing.Size($browseW, 26)
                    $form.Controls.Add($btn)
                    $prompt = (Get-Text $cfg "browseTitle" "Choose folder")
                    $btn.Add_Click({
                        param($sender, $args)
                        $d = New-Object System.Windows.Forms.FolderBrowserDialog
                        $d.Description = $prompt
                        $d.ShowNewFolderButton = $true
                        $cur = $tb.Text
                        if ($cur -and (Test-Path -LiteralPath $cur)) { $d.SelectedPath = $cur }
                        if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { $tb.Text = $d.SelectedPath }
                    }.GetNewClosure())
                }
                $y += 34
            }
        }

        if ($noteText) {
            $form.Controls.Add((New-Label $noteText $margin $y $innerW 34 0 ([System.Drawing.Color]::FromArgb(140, 140, 148))))
            $y += 34
        }

        $btnY = $y + 8
        $btnCancelX = $SW - $margin - 90
        $btnOkX = $btnCancelX - 6 - 90

        $btnOk = New-Object System.Windows.Forms.Button
        $btnOk.Text = $okText
        $btnOk.Location = New-Object System.Drawing.Point($btnOkX, $btnY)
        $btnOk.Size = New-Object System.Drawing.Size(90, $btnH)
        $btnOk.DialogResult = [System.Windows.Forms.DialogResult]::OK
        $form.Controls.Add($btnOk)

        $btnCancel = New-Object System.Windows.Forms.Button
        $btnCancel.Text = $cancelText
        $btnCancel.Location = New-Object System.Drawing.Point($btnCancelX, $btnY)
        $btnCancel.Size = New-Object System.Drawing.Size(90, $btnH)
        $btnCancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
        $form.Controls.Add($btnCancel)

        # If the form is taller than the monitor, scroll instead of overhanging
        # (AutoScroll is native WinForms, no custom scrollbar needed).
        $H = $btnY + 52
        $maxH = [int]($work.Height - 60)
        if ($maxH -lt 320) { $maxH = 320 }
        if ($H -gt $maxH) {
            $form.AutoScroll = $true
            $H = $maxH
        }
        $form.ClientSize = New-Object System.Drawing.Size($SW, $H)
        $form.AcceptButton = $btnOk
        $form.CancelButton = $btnCancel
        Set-DialogPlacement $form $cfg

        $collect = {
            $vals = @{}
            foreach ($k in $order) {
                if ($textBoxes.ContainsKey($k)) {
                    $vals[$k] = E $textBoxes[$k].Text
                } elseif ($checkBoxes.ContainsKey($k)) {
                    $vals[$k] = [bool]$checkBoxes[$k].Checked
                }
            }
            return $vals
        }

        if ($DryRun) {
            $vals = & $collect
            $form.Dispose()
            Write-Result @{ ok = $true; values = $vals }
            exit 0
        }

        if ($form.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
            Write-Result @{ ok = $false }
            exit 0
        }
        $vals = & $collect
        Write-Result @{ ok = $true; values = $vals }
        exit 0
    }

    Write-Result @{ ok = $false; error = "unknown mode" }
    Show-NativeMessage "Unknown dialog mode, nothing to show." "FontManager" "error"
} catch {
    try {
        Write-Result @{ ok = $false; error = $_.Exception.Message }
    } catch { }
    try {
        Show-NativeMessage $_.Exception.Message $msgTitle "error"
    } catch { }
    exit 1
}
