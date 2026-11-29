using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

// Runs INSIDE target Session as SYSTEM (only for diagnostic probe!) OR spawns user worker.
class SessionDiag
{
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr OpenInputDesktop(uint dwFlags, bool fInherit, uint dwDesiredAccess);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern bool GetUserObjectInformation(IntPtr hObj, int nIndex, byte[] pvInfo, int nLength, out int lpnLengthNeeded);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("gdi32.dll")] static extern bool BitBlt(IntPtr dst, int xd, int yd, int w, int h, IntPtr src, int xs, int ys, int rop);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();

    static string GetName(IntPtr h)
    {
        if (h == IntPtr.Zero) return "<NULL err=" + Marshal.GetLastWin32Error() + ">";
        byte[] b = new byte[256]; int n;
        if (GetUserObjectInformation(h, 2, b, b.Length, out n))
            return Encoding.Unicode.GetString(b, 0, Math.Max(0, n - 2));
        return "<err=" + Marshal.GetLastWin32Error() + ">";
    }

    static void Main(string[] args)
    {
        SetProcessDPIAware();
        string outDir = @"<REPO_ROOT>\experiments\exp2_child_session\out";
        Directory.CreateDirectory(outDir);
        string logPath = Path.Combine(outDir, "sys_diag.log");
        using (var sw = new StreamWriter(logPath, false, Encoding.UTF8))
        {
            sw.WriteLine("SessionDiag PID=" + Process.GetCurrentProcess().Id + " SessionId=" + Process.GetCurrentProcess().SessionId + " User=" + Environment.UserName);
            IntPtr hIn = OpenInputDesktop(0, false, 0x01FF);
            string name = GetName(hIn);
            sw.WriteLine("OpenInputDesktop(SYSTEM) = '" + name + "' handle=0x" + hIn.ToString("X"));
            if (hIn != IntPtr.Zero)
            {
                bool st = SetThreadDesktop(hIn);
                sw.WriteLine("SetThreadDesktop(inputDesk) = " + st + " err=" + Marshal.GetLastWin32Error());
                int w = Math.Max(1, GetSystemMetrics(0)), h = Math.Max(1, GetSystemMetrics(1));
                using (var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
                using (var g = Graphics.FromImage(bmp))
                {
                    IntPtr hdcSrc = GetDC(IntPtr.Zero);
                    IntPtr hdcDst = g.GetHdc();
                    bool ok = BitBlt(hdcDst, 0, 0, w, h, hdcSrc, 0, 0, 0x00CC0020);
                    g.ReleaseHdc(hdcDst);
                    ReleaseDC(IntPtr.Zero, hdcSrc);
                    bmp.Save(Path.Combine(outDir, "sys_input_desk.png"), ImageFormat.Png);
                    sw.WriteLine("SYSTEM BitBlt(" + w + "x" + h + ") ok=" + ok);
                }
                CloseDesktop(hIn);
            }
        }
    }
}
