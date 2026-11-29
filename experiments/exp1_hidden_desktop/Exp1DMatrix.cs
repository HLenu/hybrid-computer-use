using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

class Exp1DMatrix
{
    const uint DESKTOP_ALL = 0x01FF;
    const uint PW_RENDERFULLCONTENT = 0x00000002;
    const uint WM_CHAR = 0x0102;
    const uint WM_KEYDOWN = 0x0100;
    const uint WM_KEYUP = 0x0101;
    const uint WM_SYSKEYDOWN = 0x0104;
    const uint WM_SYSKEYUP = 0x0105;
    const uint WM_COMMAND = 0x0111;
    const uint WM_MOUSEMOVE = 0x0200;
    const uint WM_LBUTTONDOWN = 0x0201;
    const uint WM_LBUTTONUP = 0x0202;
    const uint WM_MOUSEWHEEL = 0x020A;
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
    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public uint dwProcessId, dwThreadId; }
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string lpszDesktop, IntPtr lpszDevice, IntPtr pDevmode, uint dwFlags, uint dwDesiredAccess, IntPtr lpsa);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr hDesktop);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(string app, string cmd, IntPtr pa, IntPtr ta, bool inh, uint flags, IntPtr env, string dir, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumDesktopWindows(IntPtr hDesktop, EnumWindowsProc lpfn, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll")] static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr hWnd, ref POINT pt);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    [DllImport("user32.dll")] static extern IntPtr GetMenu(IntPtr hWnd);
    [DllImport("user32.dll")] static extern IntPtr GetSubMenu(IntPtr hMenu, int nPos);
    [DllImport("user32.dll")] static extern uint GetMenuItemID(IntPtr hMenu, int nPos);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetMenuString(IntPtr hMenu, uint uIDItem, StringBuilder lpString, int nMaxCount, uint uFlag);
    [DllImport("user32.dll")] static extern int GetMenuItemCount(IntPtr hMenu);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string win);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr hObject);

    static IntPtr MakeLParam(int x, int y) { return (IntPtr)((y << 16) | (x & 0xFFFF)); }

    static void CompositeDesktop(IntPtr hDesk, int width, int height, string outPath)
    {
        var wins = new List<IntPtr>();
        EnumDesktopWindows(hDesk, (h, l) =>
        {
            if (IsWindowVisible(h) && !IsIconic(h))
            {
                RECT r; GetWindowRect(h, out r);
                if ((r.Right - r.Left) > 5 && (r.Bottom - r.Top) > 5)
                    wins.Add(h);
            }
            return true;
        }, IntPtr.Zero);
        // EnumDesktopWindows enumerates top-to-bottom in Z-order; reverse to paint bottom-to-top!
        wins.Reverse();

        using (var canvas = new Bitmap(width, height, PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(canvas))
        {
            g.Clear(Color.FromArgb(24, 32, 48));
            foreach (var h in wins)
            {
                RECT r; GetWindowRect(h, out r);
                int w = Math.Max(1, r.Right - r.Left);
                int hgt = Math.Max(1, r.Bottom - r.Top);
                using (var wb = new Bitmap(w, hgt, PixelFormat.Format32bppArgb))
                using (var wg = Graphics.FromImage(wb))
                {
                    IntPtr hdc = wg.GetHdc();
                    bool ok = PrintWindow(h, hdc, PW_RENDERFULLCONTENT);
                    wg.ReleaseHdc(hdc);
                    if (ok) g.DrawImage(wb, r.Left, r.Top);
                }
            }
            canvas.Save(outPath, ImageFormat.Png);
            Console.WriteLine("[COMPOSITE] Painted " + wins.Count + " windows -> " + Path.GetFileName(outPath));
        }
    }

    static void Launch(string deskName, string cmd, out PROCESS_INFORMATION pi)
    {
        var si = new STARTUPINFO { cb = Marshal.SizeOf(typeof(STARTUPINFO)), lpDesktop = "WinSta0\\" + deskName };
        if (!CreateProcess(null, cmd, IntPtr.Zero, IntPtr.Zero, false, 0, IntPtr.Zero, null, ref si, out pi))
            throw new Exception("CreateProcess failed: " + Marshal.GetLastWin32Error());
    }

    static void Main()
    {
        SetProcessDPIAware();
        string outDir = @"<REPO_ROOT>\experiments\exp1_hidden_desktop";
        string deskName = "AgyExp1D_" + Process.GetCurrentProcess().Id;
        IntPtr hDesk = CreateDesktop(deskName, IntPtr.Zero, IntPtr.Zero, 0, DESKTOP_ALL, IntPtr.Zero);

        PROCESS_INFORMATION piNote = default(PROCESS_INFORMATION);
        PROCESS_INFORMATION piPaint = default(PROCESS_INFORMATION);

        try
        {
            Launch(deskName, @"C:\Windows\System32\notepad.exe", out piNote);
            Launch(deskName, @"C:\Windows\System32\mspaint.exe", out piPaint);
            Thread.Sleep(2500);

            var worker = new Thread(() =>
            {
                SetThreadDesktop(hDesk);
                IntPtr noteHwnd = IntPtr.Zero, paintHwnd = IntPtr.Zero;
                EnumDesktopWindows(hDesk, (h, l) =>
                {
                    if (!IsWindowVisible(h)) return true;
                    var t = new StringBuilder(256); var c = new StringBuilder(256);
                    GetWindowText(h, t, 256); GetClassName(h, c, 256);
                    Console.WriteLine("  [WIN] 0x" + h.ToString("X") + " class=" + c + " title='" + t + "'");
                    if (c.ToString() == "Notepad") noteHwnd = h;
                    if (c.ToString() == "MSPaintApp") paintHwnd = h;
                    return true;
                }, IntPtr.Zero);

                if (noteHwnd != IntPtr.Zero) MoveWindow(noteHwnd, 40, 40, 600, 500, true);
                if (paintHwnd != IntPtr.Zero) MoveWindow(paintHwnd, 680, 40, 680, 560, true);
                Thread.Sleep(400);

                // 1) Type into Notepad + read menu items + invoke menu via WM_COMMAND (About Notepad!)
                if (noteHwnd != IntPtr.Zero)
                {
                    IntPtr edit = FindWindowEx(noteHwnd, IntPtr.Zero, "Edit", null);
                    foreach (char c in "Line 1: Hello AGY!\r\nLine 2: Testing Notepad + Menu + Paint drag!")
                        PostMessage(edit, WM_CHAR, (IntPtr)c, IntPtr.Zero);
                    Thread.Sleep(300);

                    // Inspect Win32 HMENU & invoke Help -> About Notepad via WM_COMMAND!
                    IntPtr hMenu = GetMenu(noteHwnd);
                    int topCount = GetMenuItemCount(hMenu);
                    Console.WriteLine("[NOTEPAD MENU] topCount=" + topCount);
                    uint aboutCmdId = 0;
                    for (int i = 0; i < topCount; i++)
                    {
                        var sb = new StringBuilder(64);
                        GetMenuString(hMenu, (uint)i, sb, 64, 0x0400); // MF_BYPOSITION
                        IntPtr sub = GetSubMenu(hMenu, i);
                        int subCnt = GetMenuItemCount(sub);
                        Console.WriteLine("  Top[" + i + "] '" + sb + "' subItems=" + subCnt);
                        for (int j = 0; j < subCnt; j++)
                        {
                            var sb2 = new StringBuilder(64);
                            GetMenuString(sub, (uint)j, sb2, 64, 0x0400);
                            uint cmdId = GetMenuItemID(sub, j);
                            if (sb2.ToString().Contains("关于") || sb2.ToString().Contains("About"))
                            {
                                aboutCmdId = cmdId;
                                Console.WriteLine("    -> Found About item '" + sb2 + "' cmdId=" + cmdId);
                            }
                        }
                    }
                    if (aboutCmdId != 0)
                    {
                        PostMessage(noteHwnd, WM_COMMAND, (IntPtr)aboutCmdId, IntPtr.Zero);
                        Thread.Sleep(600);
                        Console.WriteLine("[NOTEPAD] Posted WM_COMMAND(" + aboutCmdId + ") for About dialog!");
                    }
                }

                // 2) Test Paint drag drawing via PostMessage (WM_LBUTTONDOWN -> WM_MOUSEMOVE -> WM_LBUTTONUP)
                if (paintHwnd != IntPtr.Zero)
                {
                    IntPtr view = FindWindowEx(paintHwnd, IntPtr.Zero, "MSPaintView", null);
                    IntPtr canvas = view != IntPtr.Zero ? FindWindowEx(view, IntPtr.Zero, "Afx:00007FF", null) : IntPtr.Zero;
                    // enumerate child windows of paint
                    if (view != IntPtr.Zero)
                    {
                        IntPtr child = FindWindowEx(view, IntPtr.Zero, null, null);
                        if (child != IntPtr.Zero) canvas = child;
                    }
                    Console.WriteLine("[PAINT] view=0x" + view.ToString("X") + " canvas=0x" + canvas.ToString("X"));
                    if (canvas != IntPtr.Zero)
                    {
                        PostMessage(canvas, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, MakeLParam(50, 50));
                        for (int x = 50; x <= 260; x += 10)
                        {
                            PostMessage(canvas, WM_MOUSEMOVE, (IntPtr)MK_LBUTTON, MakeLParam(x, 50 + (x - 50) / 2));
                            Thread.Sleep(15);
                        }
                        PostMessage(canvas, WM_LBUTTONUP, IntPtr.Zero, MakeLParam(260, 155));
                        Thread.Sleep(300);
                        Console.WriteLine("[PAINT] Sent drag stroke (50,50)->(260,155)!");
                    }
                }

                // 3) Composite entire desktop canvas!
                CompositeDesktop(hDesk, 1440, 800, Path.Combine(outDir, "exp1d_composite_desktop.png"));
            });
            worker.Start();
            worker.Join(15000);
        }
        finally
        {
            if (piNote.hProcess != IntPtr.Zero) { TerminateProcess(piNote.hProcess, 0); CloseHandle(piNote.hProcess); CloseHandle(piNote.hThread); }
            if (piPaint.hProcess != IntPtr.Zero) { TerminateProcess(piPaint.hProcess, 0); CloseHandle(piPaint.hProcess); CloseHandle(piPaint.hThread); }
            Thread.Sleep(300);
            CloseDesktop(hDesk);
        }
    }
}
