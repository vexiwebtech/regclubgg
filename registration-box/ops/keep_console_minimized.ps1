# keep_console_minimized.ps1 — keep ClubGG UNOBSTRUCTED for the live view / the bot's own capture.
#
# The worker console (and any stray terminal) can sit on top of the ClubGG window, which both clutters
# the Phase 2.6 live view and breaks capture (ClubGG's CEF/WebView2 surface only paints cleanly when it
# is the unobstructed, actively-rendered window). minimize_console.ps1 minimizes the console ONCE at
# startup, but it can reappear (e.g. when the worker is (re)started from an interactive session). This
# loop keeps console windows minimized continuously so they never cover ClubGG.
#
# SCOPE: console windows ONLY (classic ConsoleWindowClass + Windows Terminal CASCADIA_HOSTING_WINDOW_CLASS).
# It never touches VS Code, browsers, ClubGG, or any other app. Minimizing a console does NOT stop the
# process running in it — the worker keeps running fine while minimized.
#
# Launched hidden+minimized from start_registration_worker_forever.cmd; runs for the life of the box.

$ErrorActionPreference = "SilentlyContinue"
Add-Type @'
using System; using System.Runtime.InteropServices; using System.Text;
public class KCM {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern int GetClassName(IntPtr h, StringBuilder s, int m);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int n);
  public static int MinConsoles() {
    int n = 0;
    EnumWindows((h, l) => {
      if (IsWindowVisible(h) && !IsIconic(h)) {
        var sb = new StringBuilder(128); GetClassName(h, sb, 128); string c = sb.ToString();
        if (c == "ConsoleWindowClass" || c == "CASCADIA_HOSTING_WINDOW_CLASS") { ShowWindow(h, 6); n++; } // 6 = SW_MINIMIZE
      }
      return true;
    }, IntPtr.Zero);
    return n;
  }
}
'@
while ($true) {
    try { [KCM]::MinConsoles() | Out-Null } catch {}
    Start-Sleep -Seconds 4
}
