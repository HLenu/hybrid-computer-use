using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

class Exp1BStress
{
    const uint DESKTOP_ALL = 0x01FF;
    const uint PW_RENDERFULLCONTENT = 0x00000002;
    const uint WM_CHAR = 0x0102;
    const uint WM_KEYDOWN = 0x0100;
    const uint WM_KEYUP = 0x0101;
    const uint WM_MOUSEMOVE = 0x0200;
    const uint WM_LBUTTONDOWN = 0x0201;
    const uint WM_LBUTTONUP = 0x0202;
    const uint WM_ACTIVATE = 0x0006;
    const uint WM_SETFOCUS = 0x0007;
    const uint MK_LBUTTON = 0x0001;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO
    {
        public int cb;
        public string lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public uint dwProcessId, dwThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    struct INPUT
    {
        public uint type;
        public InputUnion U;
    }
    [StructLayout(LayoutKind.Explicit)]
    struct InputUnion
    {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct MOUSEINPUT { public int dx, dy; public uint mouseData, dwFlags, time; public IntPtr dwExtraInfo; }
    [StructLayout(LayoutKind.Sequential)]
    struct KEYBDINPUT { public ushort wVk, wScan; public uint dwFlags, time; public IntPtr dwExtraInfo; }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string lpszDesktop, IntPtr lpszDevice, IntPtr pDevmode, uint dwFlags, uint dwDesiredAccess, IntPtr lpsa);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr OpenDesktop(string lpszDesktop, uint dwFlags, bool fInherit, uint dwDesiredAccess);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool CloseDesktop(IntPtr hDesktop);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool SetThreadDesktop(IntPtr hDesktop);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(
        string lpApplicationName, string lpCommandLine,
        IntPtr lpProcessAttributes, IntPtr lpThreadAttributes,
        bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment,
        string lpCurrentDirectory, ref STARTUPINFO lpStartupInfo,
        out PROCESS_INFORMATION lpProcessInformation);

    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumDesktopWindows(IntPtr hDesktop, EnumWindowsProc lpfn, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr hWnd, ref POINT lpPoint);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out POINT lpPoint);
    [DllImport("user32.dll")] static extern IntPtr FindWindowEx(IntPtr hwndParent, IntPtr hwndChildAfter, string lpszClass, string lpszWindow);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);
    [DllImport("gdi32.dll")] static extern bool BitBlt(IntPtr hdcDest, int xDest, int yDest, int w, int h, IntPtr hdcSrc, int xSrc, int ySrc, int rop);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr hObject);

    static IntPtr MakeLParam(int x, int y) { return (IntPtr)((y << 16) | (x & 0xFFFF)); }

    static void LaunchOnDesktop(string desktopName, string cmdLine, out PROCESS_INFORMATION pi)
    {
        var si = new STARTUPINFO();
        si.cb = Marshal.SizeOf(si);
        si.lpDesktop = "WinSta0\\" + desktopName;
        if (!CreateProcess(null, cmdLine, IntPtr.Zero, IntPtr.Zero, false, 0, IntPtr.Zero, null, ref si, out pi))
            throw new Exception("CreateProcess failed: " + Marshal.GetLastWin32Error());
    }

    static string ProbeDefaultDesktopState()
    {
        string result = "";
        var t = new Thread(() =>
        {
            IntPtr hDef = OpenDesktop("Default", 0, false, DESKTOP_ALL);
            if (hDef == IntPtr.Zero) { result = "OpenDesktop(Default) err=" + Marshal.GetLastWin32Error(); return; }
            bool ok = SetThreadDesktop(hDef);
            IntPtr fg = GetForegroundWindow();
            POINT pt;
            bool ptOk = GetCursorPos(out pt);
            var sb = new StringBuilder(128);
            if (fg != IntPtr.Zero) GetWindowText(fg, sb, 128);
            result = "set=" + ok + " fg=0x" + fg.ToString("X") + "('" + sb + "') cursor=(" + pt.X + "," + pt.Y + ",ok=" + ptOk + ")";
            CloseDesktop(hDef);
        });
        t.Start();
        t.Join(5000);
        return result;
    }

    static void CaptureWindow(IntPtr hwnd, string outPath)
    {
        RECT r;
        GetWindowRect(hwnd, out r);
        int w = Math.Max(1, r.Right - r.Left);
        int h = Math.Max(1, r.Bottom - r.Top);
        using (var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(bmp))
        {
            IntPtr hdc = g.GetHdc();
            bool ok = PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT);
            g.ReleaseHdc(hdc);
            bmp.Save(outPath, ImageFormat.Png);
            Console.WriteLine("  [CAP] PrintWindow " + w + "x" + h + " ok=" + ok + " -> " + Path.GetFileName(outPath));
        }
    }

    static void CaptureDesktopBitBlt(string outPath)
    {
        using (var bmp = new Bitmap(800, 600, PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(bmp))
        {
            IntPtr hdcSrc = GetDC(IntPtr.Zero);
            IntPtr hdcDst = g.GetHdc();
            bool ok = BitBlt(hdcDst, 0, 0, 800, 600, hdcSrc, 0, 0, 0x00CC0020);
            g.ReleaseHdc(hdcDst);
            ReleaseDC(IntPtr.Zero, hdcSrc);
            // Check if all black
            int nonBlack = 0;
            for (int y = 0; y < 600; y += 20)
                for (int x = 0; x < 800; x += 20)
                    if (bmp.GetPixel(x, y).ToArgb() != Color.Black.ToArgb()) nonBlack++;
            bmp.Save(outPath, ImageFormat.Png);
            Console.WriteLine("  [BITBLT] ok=" + ok + " nonBlackSamples=" + nonBlack + "/1200 -> " + Path.GetFileName(outPath));
        }
    }

    static void Main()
    {
        string outDir = @"<REPO_ROOT>\experiments\exp1_hidden_desktop";
        Console.WriteLine("[HOST Default BEFORE] " + ProbeDefaultDesktopState());

        string deskName = "AgyExp1B_" + Process.GetCurrentProcess().Id;
        IntPtr hDesk = CreateDesktop(deskName, IntPtr.Zero, IntPtr.Zero, 0, DESKTOP_ALL, IntPtr.Zero);
        if (hDesk == IntPtr.Zero) { Console.WriteLine("CreateDesktop err=" + Marshal.GetLastWin32Error()); return; }

        PROCESS_INFORMATION piNote = default(PROCESS_INFORMATION);
        PROCESS_INFORMATION piEdge = default(PROCESS_INFORMATION);
        string edgeProfile = Path.Combine(outDir, "edge_profile_b");
        Directory.CreateDirectory(edgeProfile);
        string testHtml = "file:///<REPO_ROOT>/experiments/exp1_hidden_desktop/test.html";

        try
        {
            LaunchOnDesktop(deskName, @"C:\Windows\System32\notepad.exe", out piNote);
            LaunchOnDesktop(deskName, "\"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe\" --user-data-dir=\"" + edgeProfile + "\" --no-first-run --new-window --window-size=1000,700 " + testHtml, out piEdge);
            Thread.Sleep(4000);

            // Clean MTA thread: call SetThreadDesktop FIRST before touching any User32/GDI/COM!
            var worker = new Thread(() =>
            {
                bool setOk = SetThreadDesktop(hDesk);
                Console.WriteLine("[WORKER MTA] SetThreadDesktop -> " + setOk + " err=" + Marshal.GetLastWin32Error());

                // Test BitBlt on hidden desktop
                CaptureDesktopBitBlt(Path.Combine(outDir, "exp1b_bitblt.png"));

                IntPtr notepadHwnd = IntPtr.Zero;
                IntPtr edgeHwnd = IntPtr.Zero;
                EnumDesktopWindows(hDesk, (h, l) =>
                {
                    if (!IsWindowVisible(h)) return true;
                    var sbT = new StringBuilder(256);
                    var sbC = new StringBuilder(256);
                    GetWindowText(h, sbT, 256);
                    GetClassName(h, sbC, 256);
                    RECT r; GetWindowRect(h, out r);
                    if (sbC.ToString() == "Notepad") notepadHwnd = h;
                    if (sbC.ToString().StartsWith("Chrome_WidgetWin") && sbT.ToString().Contains("AGY")) edgeHwnd = h;
                    Console.WriteLine("  [WIN] 0x" + h.ToString("X") + " class=" + sbC + " rect=(" + r.Left + "," + r.Top + "," + r.Right + "," + r.Bottom + ") title='" + sbT + "'");
                    return true;
                }, IntPtr.Zero);

                // --- TEST 1: SendInput on hidden desktop ---
                Console.WriteLine("[TEST 1] Testing SendInput while attached to hidden desktop...");
                var inp = new INPUT[2];
                inp[0].type = 1; inp[0].U.ki.wVk = 0x41; // 'A' down
                inp[1].type = 1; inp[1].U.ki.wVk = 0x41; inp[1].U.ki.dwFlags = 2; // 'A' up
                uint sent = SendInput(2, inp, Marshal.SizeOf(typeof(INPUT)));
                Console.WriteLine("  SendInput returned=" + sent + " err=" + Marshal.GetLastWin32Error());

                // --- TEST 2: Notepad Menu click via UIA & PostMessage ---
                if (notepadHwnd != IntPtr.Zero)
                {
                    Console.WriteLine("[TEST 2] Notepad menu via UIA...");
                    try
                    {
                        var noteEl = AutomationElement.FromHandle(notepadHwnd);
                        var menuBar = noteEl.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuBar));
                        var items = noteEl.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem));
                        foreach (AutomationElement mi in items)
                        {
                            Console.WriteLine("  MenuItem: '" + mi.Current.Name + "' rect=" + mi.Current.BoundingRectangle);
                            if (mi.Current.Name.Contains("帮助") || mi.Current.Name.Contains("Help") || mi.Current.Name.Contains("文件"))
                            {
                                object p;
                                if (mi.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out p))
                                {
                                    try
                                    {
                                        ((ExpandCollapsePattern)p).Expand();
                                        Console.WriteLine("  -> Expanded '" + mi.Current.Name + "' OK!");
                                    }
                                    catch (Exception ex)
                                    {
                                        Console.WriteLine("  -> Expand '" + mi.Current.Name + "' FAILED: " + ex.Message);
                                    }
                                }
                            }
                        }
                    }
                    catch (Exception ex) { Console.WriteLine("  Notepad UIA err: " + ex.Message); }
                }

                // --- TEST 3: Edge (Chromium) render + PostMessage click/type + UIA ---
                if (edgeHwnd != IntPtr.Zero)
                {
                    Console.WriteLine("[TEST 3] Edge on hidden desktop...");
                    CaptureWindow(edgeHwnd, Path.Combine(outDir, "exp1b_edge_before.png"));

                    // Find the Chrome_RenderWidgetHostHWND child if any
                    IntPtr renderHwnd = FindWindowEx(edgeHwnd, IntPtr.Zero, "Chrome_RenderWidgetHostHWND", null);
                    Console.WriteLine("  renderHwnd=0x" + renderHwnd.ToString("X"));

                    // Try UIA to find <input> and <button> inside Edge web page!
                    try
                    {
                        var edgeEl = AutomationElement.FromHandle(edgeHwnd);
                        var edits = edgeEl.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
                        Console.WriteLine("  [EDGE UIA] Edit elements count=" + edits.Count);
                        AutomationElement targetInput = null;
                        foreach (AutomationElement e in edits)
                        {
                            Console.WriteLine("    Edit: Name='" + e.Current.Name + "' AutoId='" + e.Current.AutomationId + "' rect=" + e.Current.BoundingRectangle);
                            if (e.Current.AutomationId == "txt") targetInput = e;
                        }
                        var buttons = edgeEl.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                        AutomationElement targetBtn = null;
                        foreach (AutomationElement b in buttons)
                        {
                            if (b.Current.AutomationId == "btn" || b.Current.Name == "Click Me")
                            {
                                Console.WriteLine("    Button: Name='" + b.Current.Name + "' AutoId='" + b.Current.AutomationId + "' rect=" + b.Current.BoundingRectangle);
                                targetBtn = b;
                            }
                        }

                        // Try UIA ValuePattern + InvokePattern on Edge DOM!
                        if (targetInput != null)
                        {
                            object vp;
                            if (targetInput.TryGetCurrentPattern(ValuePattern.Pattern, out vp))
                            {
                                ((ValuePattern)vp).SetValue("UIA_TEXT_OK");
                                Console.WriteLine("  [EDGE UIA] ValuePattern.SetValue('UIA_TEXT_OK') OK!");
                            }
                        }
                        if (targetBtn != null)
                        {
                            object ip;
                            if (targetBtn.TryGetCurrentPattern(InvokePattern.Pattern, out ip))
                            {
                                ((InvokePattern)ip).Invoke();
                                Console.WriteLine("  [EDGE UIA] InvokePattern.Invoke() on Click Me OK!");
                            }
                        }
                        Thread.Sleep(500);
                        CaptureWindow(edgeHwnd, Path.Combine(outDir, "exp1b_edge_after_uia.png"));

                        // Now test PostMessage click + WM_CHAR at input/button coordinates!
                        if (targetInput != null && targetBtn != null)
                        {
                            var ir = targetInput.Current.BoundingRectangle;
                            var br = targetBtn.Current.BoundingRectangle;
                            IntPtr clickTarget = renderHwnd != IntPtr.Zero ? renderHwnd : edgeHwnd;
                            POINT pi = new POINT { X = (int)(ir.Left + ir.Width / 2), Y = (int)(ir.Top + ir.Height / 2) };
                            ScreenToClient(clickTarget, ref pi);
                            Console.WriteLine("  [EDGE PostMessage] Clicking input client=(" + pi.X + "," + pi.Y + ") on 0x" + clickTarget.ToString("X"));
                            PostMessage(clickTarget, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, MakeLParam(pi.X, pi.Y));
                            PostMessage(clickTarget, WM_LBUTTONUP, IntPtr.Zero, MakeLParam(pi.X, pi.Y));
                            Thread.Sleep(200);
                            foreach (char c in "_POSTMSG")
                                PostMessage(clickTarget, WM_CHAR, (IntPtr)c, IntPtr.Zero);
                            Thread.Sleep(200);

                            POINT pb = new POINT { X = (int)(br.Left + br.Width / 2), Y = (int)(br.Top + br.Height / 2) };
                            ScreenToClient(clickTarget, ref pb);
                            Console.WriteLine("  [EDGE PostMessage] Clicking button client=(" + pb.X + "," + pb.Y + ")");
                            PostMessage(clickTarget, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, MakeLParam(pb.X, pb.Y));
                            PostMessage(clickTarget, WM_LBUTTONUP, IntPtr.Zero, MakeLParam(pb.X, pb.Y));
                            Thread.Sleep(500);
                            CaptureWindow(edgeHwnd, Path.Combine(outDir, "exp1b_edge_after_postmsg.png"));
                        }
                    }
                    catch (Exception ex) { Console.WriteLine("  [EDGE UIA ERR] " + ex.Message); }
                }
            });
            worker.Start();
            worker.Join(25000);

            Console.WriteLine("[HOST Default AFTER ] " + ProbeDefaultDesktopState());
        }
        finally
        {
            if (piNote.hProcess != IntPtr.Zero) { TerminateProcess(piNote.hProcess, 0); CloseHandle(piNote.hProcess); CloseHandle(piNote.hThread); }
            if (piEdge.hProcess != IntPtr.Zero)
            {
                // kill msedge processes whose command line contains edge_profile_b
                try { TerminateProcess(piEdge.hProcess, 0); } catch { }
                CloseHandle(piEdge.hProcess); CloseHandle(piEdge.hThread);
            }
            // Kill leftover msedge helpers from edge_profile_b
            var psi = new ProcessStartInfo("powershell", "-NoProfile -Command \"Get-CimInstance Win32_Process -Filter \\\"Name='msedge.exe'\\\" | Where-Object { $_.CommandLine -like '*edge_profile_b*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }\"") { CreateNoWindow = true, UseShellExecute = false };
            Process.Start(psi).WaitForExit(5000);
            Thread.Sleep(400);
            Console.WriteLine("[CLEANUP] CloseDesktop -> " + CloseDesktop(hDesk));
        }
    }
}
