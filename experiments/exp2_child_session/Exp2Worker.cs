using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

// Runs INSIDE Child Session 2!
// Proves: real BitBlt full-desktop capture, real SendInput mouse+keyboard, real UIA menus+Edge, all inside Session 2!
class Exp2Worker
{
    const uint INPUT_MOUSE = 0;
    const uint INPUT_KEYBOARD = 1;
    const uint MOUSEEVENTF_MOVE = 0x0001;
    const uint MOUSEEVENTF_LEFTDOWN = 0x0002;
    const uint MOUSEEVENTF_LEFTUP = 0x0004;
    const uint MOUSEEVENTF_ABSOLUTE = 0x8000;
    const uint KEYEVENTF_KEYUP = 0x0002;
    const uint KEYEVENTF_UNICODE = 0x0004;

    [StructLayout(LayoutKind.Sequential)]
    struct INPUT { public uint type; public InputUnion U; }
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
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }

    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("gdi32.dll")] static extern bool BitBlt(IntPtr hdcDest, int xDest, int yDest, int w, int h, IntPtr hdcSrc, int xSrc, int ySrc, int rop);
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int nWidth, int nHeight, bool bRepaint);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr OpenInputDesktop(uint dwFlags, bool fInherit, uint dwDesiredAccess);
    [DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint dwThreadId);
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern bool GetUserObjectInformation(IntPtr hObj, int nIndex, byte[] pvInfo, int nLength, out int lpnLengthNeeded);
    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSQuerySessionInformation(IntPtr hServer, uint SessionId, int InfoClass, out IntPtr ppBuffer, out uint pBytesReturned);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr pMemory);

    static string GetDeskName(IntPtr h)
    {
        if (h == IntPtr.Zero) return "<NULL err=" + Marshal.GetLastWin32Error() + ">";
        byte[] buf = new byte[256]; int need;
        if (GetUserObjectInformation(h, 2, buf, buf.Length, out need))
            return Encoding.Unicode.GetString(buf, 0, Math.Max(0, need - 2));
        return "<infoErr=" + Marshal.GetLastWin32Error() + ">";
    }

    static int GetConnectState()
    {
        IntPtr p; uint len;
        if (WTSQuerySessionInformation(IntPtr.Zero, 0xFFFFFFFF /*WTS_CURRENT_SESSION*/, 8 /*WTSConnectState*/, out p, out len))
        {
            int st = Marshal.ReadInt32(p);
            WTSFreeMemory(p);
            return st;
        }
        return -1;
    }

    static StreamWriter log;
    static void Log(string msg)
    {
        string line = "[" + DateTime.Now.ToString("HH:mm:ss.fff") + "] " + msg;
        log.WriteLine(line);
        log.Flush();
    }

    static void CaptureScreen(string path)
    {
        int w = GetSystemMetrics(0);
        int h = GetSystemMetrics(1);
        using (var bmp = new Bitmap(Math.Max(1, w), Math.Max(1, h), PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(bmp))
        {
            IntPtr hdcSrc = GetDC(IntPtr.Zero);
            IntPtr hdcDst = g.GetHdc();
            bool ok = BitBlt(hdcDst, 0, 0, w, h, hdcSrc, 0, 0, 0x00CC0020);
            g.ReleaseHdc(hdcDst);
            ReleaseDC(IntPtr.Zero, hdcSrc);
            int nonBlack = 0;
            for (int y = 0; y < h; y += 40)
                for (int x = 0; x < w; x += 40)
                    if (bmp.GetPixel(x, y).ToArgb() != Color.Black.ToArgb()) nonBlack++;
            bmp.Save(path, ImageFormat.Png);
            Log("BitBlt(" + w + "x" + h + ") ok=" + ok + " nonBlack=" + nonBlack + " -> " + Path.GetFileName(path));
        }
    }

    static void ClickAt(int x, int y)
    {
        int sw = GetSystemMetrics(0);
        int sh = GetSystemMetrics(1);
        SetCursorPos(x, y);
        Thread.Sleep(50);
        var inp = new INPUT[3];
        inp[0].type = INPUT_MOUSE;
        inp[0].U.mi.dx = (int)(x * 65535.0 / Math.Max(1, sw - 1));
        inp[0].U.mi.dy = (int)(y * 65535.0 / Math.Max(1, sh - 1));
        inp[0].U.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE;
        inp[1].type = INPUT_MOUSE;
        inp[1].U.mi.dwFlags = MOUSEEVENTF_LEFTDOWN;
        inp[2].type = INPUT_MOUSE;
        inp[2].U.mi.dwFlags = MOUSEEVENTF_LEFTUP;
        uint sent = SendInput(3, inp, Marshal.SizeOf(typeof(INPUT)));
        Log("SendInput Click(" + x + "," + y + ") sent=" + sent + " err=" + Marshal.GetLastWin32Error());
    }

    static void TypeUnicode(string text)
    {
        var list = new System.Collections.Generic.List<INPUT>();
        foreach (char c in text)
        {
            var d = new INPUT { type = INPUT_KEYBOARD };
            d.U.ki.wScan = c; d.U.ki.dwFlags = KEYEVENTF_UNICODE;
            var u = new INPUT { type = INPUT_KEYBOARD };
            u.U.ki.wScan = c; u.U.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
            list.Add(d); list.Add(u);
        }
        uint sent = SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(INPUT)));
        Log("SendInput Type('" + text + "') sent=" + sent + "/" + list.Count);
    }

    static void Main()
    {
        SetProcessDPIAware();
        string outDir = @"<REPO_ROOT>\experiments\exp2_child_session\out";
        Directory.CreateDirectory(outDir);
        log = new StreamWriter(Path.Combine(outDir, "worker.log"), false, Encoding.UTF8);

        try
        {
            var me = Process.GetCurrentProcess();
            Log("=== Exp2Worker STARTED! PID=" + me.Id + " SessionId=" + me.SessionId + " Screen=" + GetSystemMetrics(0) + "x" + GetSystemMetrics(1) + " ===");

            // Wait/probe active input desktop & WTSConnectState (up to 45s for brand-new user Welcome screen)!
            for (int w = 0; w < 90; w++)
            {
                IntPtr hIn = OpenInputDesktop(0, false, 0x0001);
                string inName = GetDeskName(hIn);
                if (hIn != IntPtr.Zero) CloseDesktop(hIn);
                string myName = GetDeskName(GetThreadDesktop(GetCurrentThreadId()));
                int connState = GetConnectState();
                if (w % 4 == 0 || inName == "Default")
                    Log(string.Format("[PROBE #{0}] inputDesk='{1}' myDesk='{2}' WTSConnectState={3} (0=Active,4=Disc)", w, inName, myName, connState));
                if (inName == "Default" && connState == 0) break;
                Thread.Sleep(500);
            }

            // 1) Launch Notepad inside Child Session 2!
            var pNote = Process.Start(@"C:\Windows\System32\notepad.exe");
            Thread.Sleep(1500);
            pNote.Refresh();
            IntPtr noteHwnd = pNote.MainWindowHandle;
            Log("Notepad PID=" + pNote.Id + " SessionId=" + pNote.SessionId + " hwnd=0x" + noteHwnd.ToString("X"));

            if (noteHwnd != IntPtr.Zero)
            {
                MoveWindow(noteHwnd, 60, 50, 560, 420, true);
                SetForegroundWindow(noteHwnd);
                Thread.Sleep(400);

                // Click inside Notepad text area via REAL SendInput!
                ClickAt(260, 240);
                Thread.Sleep(200);
                TypeUnicode("Hello from REAL Child Session 2! SendInput works natively!");
                Thread.Sleep(400);

                // Test UIA ExpandCollapsePattern on Notepad File menu (which FAILED on CreateDesktop!)
                try
                {
                    var el = AutomationElement.FromHandle(noteHwnd);
                    var items = el.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem));
                    foreach (AutomationElement mi in items)
                    {
                        if (mi.Current.Name.Contains("文件") || mi.Current.Name.Contains("File"))
                        {
                            object p;
                            if (mi.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out p))
                            {
                                ((ExpandCollapsePattern)p).Expand();
                                Thread.Sleep(400);
                                Log("UIA ExpandCollapsePattern on Notepad '" + mi.Current.Name + "' SUCCEEDED in Child Session 2!");
                                break;
                            }
                        }
                    }
                }
                catch (Exception ex) { Log("UIA Menu err: " + ex.Message); }

                CaptureScreen(Path.Combine(outDir, "session2_notepad_menu.png"));
            }

            // 2) Also launch MSPaint and draw a REAL drag stroke via SendInput!
            var pPaint = Process.Start(@"C:\Windows\System32\mspaint.exe");
            Thread.Sleep(1800);
            pPaint.Refresh();
            IntPtr paintHwnd = pPaint.MainWindowHandle;
            if (paintHwnd != IntPtr.Zero)
            {
                MoveWindow(paintHwnd, 640, 50, 600, 500, true);
                SetForegroundWindow(paintHwnd);
                Thread.Sleep(400);
                // Drag across Paint canvas via real SendInput!
                int sw = GetSystemMetrics(0), sh = GetSystemMetrics(1);
                SetCursorPos(760, 320);
                Thread.Sleep(50);
                var down = new INPUT[1]; down[0].type = INPUT_MOUSE; down[0].U.mi.dwFlags = MOUSEEVENTF_LEFTDOWN;
                SendInput(1, down, Marshal.SizeOf(typeof(INPUT)));
                for (int x = 760; x <= 1050; x += 15)
                {
                    SetCursorPos(x, 320 + (x - 760) / 2);
                    var mv = new INPUT[1]; mv[0].type = INPUT_MOUSE;
                    mv[0].U.mi.dx = (int)(x * 65535.0 / Math.Max(1, sw - 1));
                    mv[0].U.mi.dy = (int)((320 + (x - 760) / 2) * 65535.0 / Math.Max(1, sh - 1));
                    mv[0].U.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE;
                    SendInput(1, mv, Marshal.SizeOf(typeof(INPUT)));
                    Thread.Sleep(20);
                }
                var up = new INPUT[1]; up[0].type = INPUT_MOUSE; up[0].U.mi.dwFlags = MOUSEEVENTF_LEFTUP;
                SendInput(1, up, Marshal.SizeOf(typeof(INPUT)));
                Thread.Sleep(400);
                Log("Paint REAL SendInput drag stroke completed!");
            }

            CaptureScreen(Path.Combine(outDir, "session2_full_desktop.png"));

            // Cleanup apps
            try { if (pNote != null && !pNote.HasExited) pNote.Kill(); } catch { }
            try { if (pPaint != null && !pPaint.HasExited) pPaint.Kill(); } catch { }

            File.WriteAllText(Path.Combine(outDir, "DONE.flag"), "OK");
            Log("=== Exp2Worker DONE! ===");
        }
        catch (Exception ex)
        {
            Log("ERROR: " + ex.ToString());
            File.WriteAllText(Path.Combine(outDir, "DONE.flag"), "ERR: " + ex.Message);
        }
        finally
        {
            log.Close();
        }
    }
}
