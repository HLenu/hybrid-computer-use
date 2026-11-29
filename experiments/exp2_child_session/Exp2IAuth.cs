using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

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
    public void OnConnecting() { Console.WriteLine("[EVT] OnConnecting"); }
    public void OnConnected() { Console.WriteLine("[EVT] OnConnected"); Connected = true; }
    public void OnLoginComplete() { Console.WriteLine("[EVT] OnLoginComplete!"); LoginComplete = true; }
    public void OnDisconnected(int r) { Console.WriteLine("[EVT] OnDisconnected=" + r); Disconnected = true; DiscReason = r; }
    public void OnLogonError(int e) { Console.WriteLine("[EVT] OnLogonError=" + e); }
}

class RdpHost : AxHost
{
    public RdpHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2IAuth
{
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSGetChildSessionId(out uint sid);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSLogoffSession(IntPtr hServer, uint SessionId, bool bWait);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnumerateSessions(IntPtr hServer, int Reserved, int Version, out IntPtr ppSessionInfo, out int pCount);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr pMemory);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool WTSQuerySessionInformation(IntPtr hServer, uint SessionId, int InfoClass, out IntPtr ppBuffer, out uint pBytesReturned);

    [StructLayout(LayoutKind.Sequential)]
    struct WTS_SESSION_INFO { public uint SessionID; public IntPtr pWinStationName; public int State; }

    static uint FindSessionIdForUser(string userName)
    {
        uint childSid;
        if (WTSGetChildSessionId(out childSid) && childSid != 0xFFFFFFFF && childSid > 1)
        {
            // Verify user matches or has processes
            IntPtr buf; uint len;
            if (WTSQuerySessionInformation(IntPtr.Zero, childSid, 5 /*WTSUserName*/, out buf, out len))
            {
                string u = Marshal.PtrToStringUni(buf);
                WTSFreeMemory(buf);
                if (string.Equals(u, userName, StringComparison.OrdinalIgnoreCase)) return childSid;
            }
        }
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
        // IMsTscNonScriptable {c1e6743a-41c1-4a74-832a-0dd06c1c7a0e}, slot 0 = off 24 = put_ClearTextPassword
        Guid iid = new Guid("c1e6743a-41c1-4a74-832a-0dd06c1c7a0e");
        IntPtr pUnk = Marshal.GetIUnknownForObject(ocx);
        IntPtr pIf = IntPtr.Zero;
        try
        {
            int hr = Marshal.QueryInterface(pUnk, ref iid, out pIf);
            if (hr != 0) return hr;
            IntPtr vtbl = Marshal.ReadIntPtr(pIf);
            var fn = (PutBstrFn)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(vtbl, 24), typeof(PutBstrFn));
            return fn(pIf, pass);
        }
        finally
        {
            if (pIf != IntPtr.Zero) Marshal.Release(pIf);
            if (pUnk != IntPtr.Zero) Marshal.Release(pUnk);
        }
    }

    static int CallPutBool(object ocx, Guid iid, int off, bool val)
    {
        IntPtr pUnk = Marshal.GetIUnknownForObject(ocx);
        IntPtr pIf = IntPtr.Zero;
        try
        {
            int hr = Marshal.QueryInterface(pUnk, ref iid, out pIf);
            if (hr != 0) return hr;
            IntPtr vtbl = Marshal.ReadIntPtr(pIf);
            var fn = (PutBoolFn)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(vtbl, off), typeof(PutBoolFn));
            return fn(pIf, val);
        }
        finally
        {
            if (pIf != IntPtr.Zero) Marshal.Release(pIf);
            if (pUnk != IntPtr.Zero) Marshal.Release(pUnk);
        }
    }

    static void RunHidden(string exe, string args)
    {
        var psi = new ProcessStartInfo(exe, args) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true };
        using (var p = Process.Start(psi)) { p.StandardOutput.ReadToEnd(); p.StandardError.ReadToEnd(); p.WaitForExit(10000); }
    }

    [STAThread]
    static void Main(string[] args)
    {
        string user = args.Length > 0 && args[0] != "__NONE__" ? args[0] : "";
        string pass = args.Length > 1 ? (args[1] == "__EMPTY__" ? "" : args[1]) : "__NONE__";
        bool disableDeleg = args.Length > 2 && args[2] == "1";
        bool spawnWorker = args.Length > 3 && args[3] == "1";
        Console.WriteLine(string.Format("[CFG] user='{0}' hasPass={1} disableDeleg={2} spawnWorker={3}", user, pass != "__NONE__", disableDeleg, spawnWorker));

        var wd = new Thread(() => { Thread.Sleep(45000); Console.WriteLine("[WATCHDOG] 45s"); Environment.Exit(2); });
        wd.IsBackground = true; wd.Start();

        var form = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, StartPosition = FormStartPosition.Manual, Location = new Point(0, 0), Size = new Size(1280, 800) };
        var ax = new RdpHost("A0C63C30-F08D-4AB4-907C-34905D770C7D") { Dock = DockStyle.Fill };
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        object ocx = ax.Ocx;
        var sink = new Sink();
        var cpc = (System.Runtime.InteropServices.ComTypes.IConnectionPointContainer)ocx;
        Guid evIid = new Guid("336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6");
        System.Runtime.InteropServices.ComTypes.IConnectionPoint cp;
        cpc.FindConnectionPoint(ref evIid, out cp);
        int cookie; cp.Advise(sink, out cookie);

        CallPutBool(ocx, new Guid("b3378d90-0728-45c7-8ed7-b6159fb92219"), 152, false); // PromptForCredentials
        CallPutBool(ocx, new Guid("b3378d90-0728-45c7-8ed7-b6159fb92219"), 184, true);  // EnableCredSspSupport
        CallPutBool(ocx, new Guid("f50fa8aa-1c7d-4f59-b15c-a90cacae1fcb"), 376, false); // PromptForCredsOnClient
        CallPutBool(ocx, new Guid("4f6996d5-d7b1-412c-b0ff-063718566907"), 504, false); // AllowPromptingForCredentials

        dynamic rdp = ocx;
        rdp.Server = "localhost";
        if (!string.IsNullOrEmpty(user))
        {
            rdp.UserName = user;
            rdp.Domain = Environment.MachineName;
        }
        if (pass != "__NONE__")
        {
            int hr = SetClearTextPassword(ocx, pass);
            Console.WriteLine("[PASS] put_ClearTextPassword hr=0x" + hr.ToString("X8"));
        }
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
        if (disableDeleg) ext.set_Property("DisableCredentialsDelegation", ref vTrue);

        var sw = Stopwatch.StartNew();
        rdp.Connect();

        uint childSid = 0xFFFFFFFF;
        bool workerStarted = false;
        string outDir = @"<REPO_ROOT>\experiments\exp2_child_session\out";
        string doneFlag = Path.Combine(outDir, "DONE.flag");
        if (File.Exists(doneFlag)) File.Delete(doneFlag);

        for (int i = 0; i < 400; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.Disconnected) break;
            uint sid;
            if (childSid == 0xFFFFFFFF && WTSGetChildSessionId(out sid) && sid != 0xFFFFFFFF)
            {
                childSid = sid;
                Console.WriteLine(string.Format("[T+{0:0.00}s] ChildSid={1}", sw.Elapsed.TotalSeconds, childSid));
            }
            if (!sink.LoginComplete && i > 0 && i % 50 == 0)
            {
                Console.WriteLine(string.Format("[T+{0:0.0}s] Waiting for LoginComplete... Connected={1} ChildSid={2}", sw.Elapsed.TotalSeconds, sink.Connected, childSid));
            }
            if (sink.LoginComplete)
            {
                if (!workerStarted)
                {
                    uint realSid = FindSessionIdForUser(user);
                    if (realSid == 0xFFFFFFFF)
                    {
                        Thread.Sleep(200);
                        continue;
                    }
                    childSid = realSid;
                    Console.WriteLine(string.Format("[T+{0:0.00}s] *** LOGIN COMPLETE IN REAL SESSION {1} (user={2}) ***", sw.Elapsed.TotalSeconds, childSid, user));
                    if (!spawnWorker) break;
                    workerStarted = true;
                    Thread.Sleep(2000); // wait for shell/desktop init
                    long mem = 0; int cnt = 0;
                    foreach (var p in Process.GetProcesses())
                    {
                        try { if (p.SessionId == (int)childSid) { cnt++; mem += p.WorkingSet64; Console.WriteLine("  [S" + childSid + "] " + p.ProcessName + " (" + (p.WorkingSet64 / 1048576) + "MB)"); } } catch { }
                    }
                    Console.WriteLine("  [S" + childSid + " TOTAL] " + cnt + " procs, " + (mem / 1048576) + " MB");
                    string launcher = @"<REPO_ROOT>\experiments\exp2_child_session\SessionLauncher.exe";
                    string worker = @"<REPO_ROOT>\experiments\exp2_child_session\Exp2Worker.exe";
                    string tr = "\\\"" + launcher + "\\\" " + childSid + " \\\"" + worker + "\\\"";
                    RunHidden("schtasks.exe", "/Create /F /RU SYSTEM /SC ONCE /ST 00:00 /TN AgyExp2I /TR \"" + tr + "\"");
                    RunHidden("schtasks.exe", "/Run /TN AgyExp2I");
                    Thread.Sleep(800);
                    RunHidden("schtasks.exe", "/Delete /F /TN AgyExp2I");
                    string llog = Path.Combine(outDir, "launcher.log");
                    if (File.Exists(llog)) Console.WriteLine("[LAUNCHER] " + File.ReadAllText(llog));
                }
            }
            if (workerStarted && File.Exists(doneFlag))
            {
                Console.WriteLine(string.Format("[T+{0:0.00}s] WORKER FINISHED: {1}", sw.Elapsed.TotalSeconds, File.ReadAllText(doneFlag)));
                break;
            }
        }

        try { if ((short)rdp.Connected != 0) rdp.Disconnect(); } catch { }
        for (int i = 0; i < 10; i++) { Application.DoEvents(); Thread.Sleep(100); }
        if (childSid != 0xFFFFFFFF && childSid > 1)
        {
            bool lo = WTSLogoffSession(IntPtr.Zero, childSid, true);
            Console.WriteLine("[CLEANUP] WTSLogoffSession(" + childSid + ") -> " + lo);
        }
        Environment.Exit(sink.LoginComplete ? 0 : 1);
    }
}
