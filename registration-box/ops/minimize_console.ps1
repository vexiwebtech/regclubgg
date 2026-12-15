# Minimize this worker's OWN console window at startup so it never sits on top of ClubGG.
# Both the live-view occlusion gate and the bot's own screen capture require ClubGG to be the
# unobstructed foreground window (its CEF/WebView2 content is a GPU overlay that only captures
# when visible/foreground); a visible worker console over ClubGG breaks both. Mirrors the login
# box fix (ops\minimize_console.ps1 there). Safe no-op if there is no console window.
try {
    Add-Type -Name Win -Namespace Con -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")] public static extern System.IntPtr GetConsoleWindow();
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool ShowWindow(System.IntPtr hWnd, int nCmdShow);
'@
    $h = [Con.Win]::GetConsoleWindow()
    if ($h -ne [System.IntPtr]::Zero) { [Con.Win]::ShowWindow($h, 6) | Out-Null }  # 6 = SW_MINIMIZE
} catch {}
