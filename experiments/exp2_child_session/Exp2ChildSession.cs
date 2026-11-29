using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

// IMsRdpExtendedSettings: {302D8188-0052-4807-806A-362B628F9AC5}
[ComImport]
[Guid("302D8188-0052-4807-806A-362B628F9AC5")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMsRdpExtendedSettings
{
    void set_Property(
        [MarshalAs(UnmanagedType.BStr)] string propertyName,
        [In] ref object pVariant);

    void get_Property(
        [MarshalAs(UnmanagedType.BStr)] string propertyName,
        out object pVariant);
}

class RdpHostControl : AxHost
{
    // MsTscAx.MsTscAx.11: {A0C63C30-F08D-4AB4-907C-34905D770C7D}
    // MsTscAx.MsTscAx.9:  {A3BC03A0-041D-42E3-AD22-882B7865C9C5}
    public RdpHostControl(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2ChildSession
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSIsChildSessionsEnabled(out bool enabled);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSEnableChildSessions(bool enable);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSGetChildSessionId(out uint sessionId);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr OpenDesktop(string lpszDesktop, uint dwFlags, bool fInherit, uint dwDesiredAccess);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    static string ProbeHostDesktop()
    {
        string res = "";
        var t = new Thread(() =>
        {
            IntPtr hDef = OpenDesktop("Default", 0, false, 0x01FF);
            if (hDef == IntPtr.Zero) { res = "OpenDesktop err=" + Marshal.GetLastWin32Error(); return; }
            SetThreadDesktop(hDef);
            IntPtr fg = GetForegroundWindow();
            var sb = new StringBuilder(128);
            if (fg != IntPtr.Zero) GetWindowText(fg, sb, 128);
            res = "fg=0x" + fg.ToString("X") + "('" + sb + "')";
            CloseDesktop(hDef);
        });
        t.Start();
        t.Join(3000);
        return res;
    }

    static string RunCmd(string exe, string args)
    {
        var psi = new ProcessStartInfo(exe, args) { RedirectStandardOutput = true, RedirectStandardError = true, UseShellExecute = false, CreateNoWindow = true };
        using (var p = Process.Start(psi))
        {
            string o = p.StandardOutput.ReadToEnd() + p.StandardError.ReadToEnd();
            p.WaitForExit(5000);
            return o.Trim();
        }
    }

    [STAThread]
    static void Main(string[] args)
    {
        Console.WriteLine("[HOST BEFORE] " + ProbeHostDesktop());
        Console.WriteLine("[QWINSTA BEFORE]\n" + RunCmd("qwinsta.exe", ""));

        bool wasEnabled;
        WTSIsChildSessionsEnabled(out wasEnabled);
        Console.WriteLine("[WTS] WTSIsChildSessionsEnabled before=" + wasEnabled);

        if (!wasEnabled)
        {
            bool enOk = WTSEnableChildSessions(true);
            int enErr = Marshal.GetLastWin32Error();
            Console.WriteLine("[WTS] WTSEnableChildSessions(true) -> ok=" + enOk + " err=" + enErr);
            WTSIsChildSessionsEnabled(out wasEnabled);
            Console.WriteLine("[WTS] WTSIsChildSessionsEnabled after=" + wasEnabled);
        }

        // Check TermService
        Console.WriteLine("[SVC] TermService status: " + RunCmd("sc.exe", "query TermService"));

        // Host MsTscAx in a hidden/non-activating WinForms window
        // Note: we run on our current desktop (which is already hidden exebox or offscreen)
        var form = new Form();
        form.FormBorderStyle = FormBorderStyle.None;
        form.ShowInTaskbar = false;
        form.StartPosition = FormStartPosition.Manual;
        form.Location = new System.Drawing.Point(-32000, -32000);
        form.Size = new System.Drawing.Size(1280, 800);

        // Try MsTscAx.11 ({A0C63C30-F08D-4AB4-907C-34905D770C7D}) or MsTscAx.9 ({A3BC03A0-041D-42E3-AD22-882B7865C9C5})
        string clsid = args.Length > 0 ? args[0] : "A0C63C30-F08D-4AB4-907C-34905D770C7D";
        Console.WriteLine("[AX] Creating RdpHostControl CLSID={" + clsid + "}");
        var ax = new RdpHostControl(clsid);
        ax.Dock = DockStyle.Fill;
        form.Controls.Add(ax);
        form.CreateControl();
        // Force handle creation & show offscreen without stealing focus
        form.Show();

        var sw = Stopwatch.StartNew();
        try
        {
            object ocx = ax.Ocx;
            Console.WriteLine("[AX] GetOcx OK: " + ocx.GetType().FullName);

            dynamic rdp = ocx;
            rdp.Server = "localhost";
            rdp.DesktopWidth = 1280;
            rdp.DesktopHeight = 800;
            rdp.ColorDepth = 32;

            // Set EnableCredSspSupport via AdvancedSettings
            try
            {
                dynamic adv = rdp.AdvancedSettings9;
                adv.EnableCredSspSupport = true;
                adv.AuthenticationLevel = 0;
                adv.SmartSizing = false;
                adv.RedirectClipboard = false;
                Console.WriteLine("[AX] AdvancedSettings9 configured.");
            }
            catch (Exception ex) { Console.WriteLine("[AX] AdvancedSettings9 warn: " + ex.Message); }

            // Set ConnectToChildSession via IMsRdpExtendedSettings
            var ext = (IMsRdpExtendedSettings)ocx;
            object valTrue = true;
            ext.set_Property("ConnectToChildSession", ref valTrue);
            Console.WriteLine("[AX] ConnectToChildSession=true set via IMsRdpExtendedSettings!");

            // Connect!
            Console.WriteLine("[AX] Calling rdp.Connect()...");
            rdp.Connect();

            // Pump WinForms message loop for up to 15 seconds while polling WTSGetChildSessionId & Connected state
            uint childSid = 0xFFFFFFFF;
            bool connected = false;
            for (int i = 0; i < 150; i++)
            {
                Application.DoEvents();
                Thread.Sleep(100);
                short state = 0;
                try { state = (short)rdp.Connected; } catch { }
                uint sid;
                bool hasSid = WTSGetChildSessionId(out sid);
                if (i % 10 == 0 || (hasSid && sid != 0xFFFFFFFF) || state == 1)
                {
                    Console.WriteLine(string.Format("[T+{0:0.0}s] rdp.Connected={1} WTSGetChildSessionId(ok={2}, sid={3})", sw.Elapsed.TotalSeconds, state, hasSid, sid));
                }
                if (hasSid && sid != 0xFFFFFFFF && state == 1)
                {
                    childSid = sid;
                    connected = true;
                    break;
                }
            }

            Console.WriteLine("[RESULT] connected=" + connected + " childSid=" + childSid + " elapsed=" + sw.Elapsed.TotalSeconds.ToString("0.00") + "s");
            Console.WriteLine("[QWINSTA DURING]\n" + RunCmd("qwinsta.exe", ""));
            Console.WriteLine("[HOST DURING] " + ProbeHostDesktop());

            if (connected)
            {
                // Wait 2 more seconds for session desktop init, then check processes in child session
                for (int i = 0; i < 20; i++) { Application.DoEvents(); Thread.Sleep(100); }
                Console.WriteLine("[PROCS IN CHILD SESSION " + childSid + "]");
                foreach (var p in Process.GetProcesses())
                {
                    try { if (p.SessionId == (int)childSid) Console.WriteLine("  PID=" + p.Id + " " + p.ProcessName); } catch { }
                }

                // Disconnect cleanly
                Console.WriteLine("[AX] Disconnecting...");
                rdp.Disconnect();
                for (int i = 0; i < 20; i++) { Application.DoEvents(); Thread.Sleep(100); }
            }
            else
            {
                try
                {
                    int extReason = (int)rdp.ExtendedDisconnectReason;
                    Console.WriteLine("[AX] ExtendedDisconnectReason=" + extReason);
                }
                catch { }
            }
        }
        catch (Exception ex)
        {
            Console.WriteLine("[ERROR] " + ex.ToString());
        }
        finally
        {
            form.Close();
            form.Dispose();
            Console.WriteLine("[QWINSTA AFTER]\n" + RunCmd("qwinsta.exe", ""));
            Console.WriteLine("[HOST AFTER] " + ProbeHostDesktop());
        }
    }
}
