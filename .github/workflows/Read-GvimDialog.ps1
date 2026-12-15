param([Parameter(Mandatory)][string]$GvimPath)

Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class GvimDialog {
    private delegate bool EnumWindow(IntPtr window, IntPtr data);

    [DllImport("user32.dll")]
    private static extern bool EnumChildWindows(IntPtr parent, EnumWindow callback, IntPtr data);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr SendMessageTimeout(
        IntPtr window, uint message, UIntPtr capacity, StringBuilder text,
        uint flags, uint milliseconds, out UIntPtr result);

    public static string[] ReadText(IntPtr window) {
        var children = new List<string>();
        EnumChildWindows(window, (handle, data) => {
            var text = new StringBuilder(2048);
            UIntPtr length;
            // WM_GETTEXT is read-only. SMTO_ABORTIFHUNG bounds each child read.
            IntPtr success = SendMessageTimeout(handle, 0x000D, (UIntPtr)text.Capacity,
                text, 0x0002, 500, out length);
            if (success != IntPtr.Zero && length != UIntPtr.Zero) {
                children.Add(text.ToString());
            }
            return true;
        }, IntPtr.Zero);
        return children.ToArray();
    }
}
'@

$expectedPath = (Resolve-Path -LiteralPath $GvimPath).Path
Get-Process -Name gvim -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Path -eq $expectedPath -and
        $_.MainWindowHandle -ne [IntPtr]::Zero -and
        $_.MainWindowTitle -eq 'Vim Initialisation'
    } |
    ForEach-Object {
        Write-Output "gVim process $($_.Id) dialog $($_.MainWindowTitle)"
        [GvimDialog]::ReadText($_.MainWindowHandle)
    }
