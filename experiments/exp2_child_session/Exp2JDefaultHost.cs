using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

class NoActivateOffscreenForm : Form
{
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams
    {
        get
        {
            var cp = base.CreateParams;
            cp.ExStyle |= 0x00000080 /* WS_EX_TOOLWINDOW */ | 0x08000000 /* WS_EX_NOACTIVATE */ | 0x00000020 /* WS_EX_TRANSPARENT */;
            return cp;
        }
    }
}

[ComImport]
[Guid("302D8188-0052-4807-806A-362B628F9AC5")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMsRdpExtendedSettings
{
    void set_Property([MarshalAs(UnmanagedType.BStr)] string propertyName, [In] ref object pVariant);
    void get_Property([MarshalAs(UnmanagedType.BStr)] string propertyName, out object pVariant);
}

[ComImport]
[Guid("336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6")]
[InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
public interface IMsTscAxEvents
{
    [DispId(1)] void OnConnecting();
    [DispId(2)] void OnConnected();
    [DispId(3)] void OnLoginComplete();
    [DispId(4)] void OnDisconnected(int discReason);
    [DispId(18)] void OnLogonError(int lError);
}

class Sink : IMsTscAxEvents
{
    public bool Connected, LoginComplete, Disconnected;
    public int DiscReason;
    public void OnConnecting() { Exp2JDefaultHost.Log("[EVT] OnConnecting"); }
    public void OnConnected() { Exp2JDefaultHost.Log("[EVT] OnConnected"); Connected = true; }
    public void OnLoginComplete() { Exp2JDefaultHost.Log("[EVT] OnLoginComplete!"); LoginComplete = true; }
    public void OnDisconnected(int r) { Exp2JDefaultHost.Log("[EVT] OnDisconnected=" + r); Disconnected = true; DiscReason = r; }
    public void OnLogonError(int e) { Exp2JDefaultHost.Log("[EVT] OnLogonError=" + e); }
}

class RdpHost : AxHost
{
    public RdpHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2JDefaultHost
{
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSGetChildSessionId(out uint sid);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSLogoffSession(IntPtr hServer, uint SessionId, bool bWait);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnumerateSessions(IntPtr hServer, int Reserved, int Version, out IntPtr ppSessionInfo, out int pCount);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr pMemory);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool WTSQuerySessionInformation(IntPtr hServer, uint SessionId, int InfoClass, out IntPtr ppBuffer, out uint pBytesReturned);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool GetCursorPos(out Point pt);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder sb, int n);

    [StructLayout(LayoutKind.Sequential)]
    struct WTS_SESSION_INFO { public uint SessionID; public IntPtr pWinStationName; public int State; }

    static StreamWriter _log;
    public static void Log(string s)
    {
        string line = "[" + DateTime.Now.ToString("HH:mm:ss.fff") + "] " + s;
        Console.WriteLine(line);
        if (_log != null) { _log.WriteLine(line); _log.Flush(); }
    }

    static string ProbeHost()
    {
        IntPtr fg = GetForegroundWindow();
        Point pt; GetCursorPos(out pt);
        var sb = new StringBuilder(128);
        if (fg != IntPtr.Zero) GetWindowText(fg, sb, 128);
        return "fg=0x" + fg.ToString("X") + "('" + sb + "') cursor=(" + pt.X + "," + pt.Y + ")";
    }

    static uint FindSessionIdForUser(string userName)
    {
        IntPtr pInfo; int count;
        if (WTSEnumerateSessions(IntPtr.Zero, 0, 1, out pInfo, out count))
        {
            int stride = Marshal.SizeOf(typeof(WTS_SESSION_INFO));
            for (int i = 0; i < count; i++)
            {
                var info = (WTS_SESSION_INFO)Marshal.PtrToStructure(IntPtr.Add(pInfo, i * stride), typeof(WTS_SESSION_INFO));
                if (info.SessionID <= 1) continue;
                IntPtr buf; uint len;
                if (WTSQuerySessionInformation(IntPtr.Zero, info.SessionID, 5, out buf, out len))
                {
                    string u = Marshal.PtrToStringUni(buf);
                    WTSFreeMemory(buf);
                    if (string.Equals(u, userName, StringComparison.OrdinalIgnoreCase))
                    {
                        WTSFreeMemory(pInfo);
                        return info.SessionID;
                    }
                }
            }
            WTSFreeMemory(pInfo);
        }
        return 0xFFFFFFFF;
    }

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PutBstrFn(IntPtr pThis, [MarshalAs(UnmanagedType.BStr)] string val);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PutBoolFn(IntPtr pThis, [MarshalAs(UnmanagedType.VariantBool)] bool val);

    static int SetClearTextPassword(object ocx, string pass)
    {
        Guid iid = new Guid("c1e6743a-41c1-4a74-832a-0dd06c1c7a0e");
        IntPtr pUnk = Marshal.GetIUnknownForObject(ocx), pIf = IntPtr.Zero;
        try
        {
            int hr = Marshal.QueryInterface(pUnk, ref iid, out pIf);
            if (hr != 0) return hr;
            var fn = (PutBstrFn)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(Marshal.ReadIntPtr(pIf), 24), typeof(PutBstrFn));
            return fn(pIf, pass);
        }
        finally { if (pIf != IntPtr.Zero) Marshal.Release(pIf); if (pUnk != IntPtr.Zero) Marshal.Release(pUnk); }
    }

    static int CallPutBool(object ocx, Guid iid, int off, bool val)
    {
        IntPtr pUnk = Marshal.GetIUnknownForObject(ocx), pIf = IntPtr.Zero;
        try
        {
            int hr = Marshal.QueryInterface(pUnk, ref iid, out pIf);
            if (hr != 0) return hr;
            var fn = (PutBoolFn)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(Marshal.ReadIntPtr(pIf), off), typeof(PutBoolFn));
            return fn(pIf, val);
        }
        finally { if (pIf != IntPtr.Zero) Marshal.Release(pIf); if (pUnk != IntPtr.Zero) Marshal.Release(pUnk); }
    }

    static void RunHidden(string exe, string args)
    {
        var psi = new ProcessStartInfo(exe, args) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true };
        using (var p = Process.Start(psi)) { p.StandardOutput.ReadToEnd(); p.StandardError.ReadToEnd(); p.WaitForExit(10000); }
    }

    [STAThread]
    static void Main(string[] args)
    {
        string outDir = @"<REPO_ROOT>\experiments\exp2_child_session\out";
        Directory.CreateDirectory(outDir);
        _log = new StreamWriter(Path.Combine(outDir, "host_default.log"), false, Encoding.UTF8);

        string user = args[0];
        string pass = args[1];
        string doneFlag = Path.Combine(outDir, "DONE.flag");
        string hostDone = Path.Combine(outDir, "HOST_DONE.flag");
        if (File.Exists(doneFlag)) File.Delete(doneFlag);
        if (File.Exists(hostDone)) File.Delete(hostDone);

        Log("[HOST BEFORE] " + ProbeHost());

        var wd = new Thread(() => { Thread.Sleep(85000); Log("[WATCHDOG] 85s"); File.WriteAllText(hostDone, "TIMEOUT"); Environment.Exit(2); });
        wd.IsBackground = true; wd.Start();

        // Invisible, click-through, non-activating layered window on WinSta0\Default at (0,0) (so DWM/MsTscAx never considers it offscreen!)
        var form = new NoActivateOffscreenForm
        {
            FormBorderStyle = FormBorderStyle.None,
            ShowInTaskbar = false,
            StartPosition = FormStartPosition.Manual,
            Location = new Point(0, 0),
            Size = new Size(1280, 800),
            Opacity = 0.01
        };
        var ax = new RdpHost("A0C63C30-F08D-4AB4-907C-34905D770C7D") { Dock = DockStyle.Fill };
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        Log("[HOST AFTER FORM.SHOW] " + ProbeHost());

        object ocx = ax.Ocx;
        var sink = new Sink();
        var cpc = (System.Runtime.InteropServices.ComTypes.IConnectionPointContainer)ocx;
        Guid evIid = new Guid("336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6");
        System.Runtime.InteropServices.ComTypes.IConnectionPoint cp;
        cpc.FindConnectionPoint(ref evIid, out cp);
        int cookie; cp.Advise(sink, out cookie);

        CallPutBool(ocx, new Guid("b3378d90-0728-45c7-8ed7-b6159fb92219"), 152, false);
        CallPutBool(ocx, new Guid("b3378d90-0728-45c7-8ed7-b6159fb92219"), 184, true);
        CallPutBool(ocx, new Guid("f50fa8aa-1c7d-4f59-b15c-a90cacae1fcb"), 376, false);
        CallPutBool(ocx, new Guid("4f6996d5-d7b1-412c-b0ff-063718566907"), 504, false);

        dynamic rdp = ocx;
        rdp.Server = "localhost";
        rdp.UserName = user;
        rdp.Domain = Environment.MachineName;
        SetClearTextPassword(ocx, pass);
        rdp.DesktopWidth = 1280;
        rdp.DesktopHeight = 800;
        rdp.ColorDepth = 32;
        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = true;
        adv.AuthenticationLevel = 0;
        adv.RedirectClipboard = false;

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);

        var sw = Stopwatch.StartNew();
        rdp.Connect();

        uint childSid = 0xFFFFFFFF;
        bool workerStarted = false;

        for (int i = 0; i < 800; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.Disconnected) break;
            if (sink.LoginComplete && !workerStarted)
            {
                uint realSid = FindSessionIdForUser(user);
                if (realSid == 0xFFFFFFFF) continue;
                childSid = realSid;
                workerStarted = true;
                Log(string.Format("[T+{0:0.00}s] LOGIN COMPLETE in Session {1}! Spawning Exp2Worker...", sw.Elapsed.TotalSeconds, childSid));
                Thread.Sleep(2000);
                string launcher = @"<REPO_ROOT>\experiments\exp2_child_session\SessionLauncher.exe";
                string diag = @"<REPO_ROOT>\experiments\exp2_child_session\SessionDiag.exe";
                string worker = @"<REPO_ROOT>\experiments\exp2_child_session\Exp2Worker.exe";

                string trDiag = "\\\"" + launcher + "\\\" " + childSid + " \\\"" + diag + "\\\" --system";
                RunHidden("schtasks.exe", "/Create /F /RU SYSTEM /SC ONCE /ST 00:00 /TN AgyExp2JDiag /TR \"" + trDiag + "\"");
                RunHidden("schtasks.exe", "/Run /TN AgyExp2JDiag");
                Thread.Sleep(1500);
                RunHidden("schtasks.exe", "/Delete /F /TN AgyExp2JDiag");

                string tr = "\\\"" + launcher + "\\\" " + childSid + " \\\"" + worker + "\\\"";
                RunHidden("schtasks.exe", "/Create /F /RU SYSTEM /SC ONCE /ST 00:00 /TN AgyExp2J /TR \"" + tr + "\"");
                RunHidden("schtasks.exe", "/Run /TN AgyExp2J");
                Thread.Sleep(800);
                RunHidden("schtasks.exe", "/Delete /F /TN AgyExp2J");
                string llog = Path.Combine(outDir, "launcher.log");
                if (File.Exists(llog)) Log("[LAUNCHER] " + File.ReadAllText(llog));
            }
            if (workerStarted && File.Exists(doneFlag))
            {
                Log(string.Format("[T+{0:0.00}s] WORKER DONE: {1}", sw.Elapsed.TotalSeconds, File.ReadAllText(doneFlag)));
                break;
            }
        }

        Log("[HOST AFTER] " + ProbeHost());
        try { if ((short)rdp.Connected != 0) rdp.Disconnect(); } catch { }
        for (int i = 0; i < 10; i++) { Application.DoEvents(); Thread.Sleep(100); }
        if (childSid != 0xFFFFFFFF && childSid > 1)
        {
            bool lo = WTSLogoffSession(IntPtr.Zero, childSid, true);
            Log("[CLEANUP] WTSLogoffSession(" + childSid + ") -> " + lo);
        }
        File.WriteAllText(hostDone, sink.LoginComplete ? "OK" : "FAIL");
        _log.Close();
        Environment.Exit(0);
    }
}
