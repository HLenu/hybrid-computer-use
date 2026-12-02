using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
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

class PocSink : IMsTscAxEvents
{
    public volatile bool Connected, LoginComplete, Disconnected;
    public volatile int DiscReason, LogonErr;
    public void OnConnecting() { }
    public void OnConnected() { Connected = true; }
    public void OnLoginComplete() { LoginComplete = true; }
    public void OnDisconnected(int r) { Disconnected = true; DiscReason = r; }
    public void OnLogonError(int e) { LogonErr = e; }
}

class PocAxHost : AxHost
{
    public PocAxHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class PocForm : Form
{
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams
    {
        get
        {
            var cp = base.CreateParams;
            cp.ExStyle |= 0x00000080 | 0x08000000 | 0x00000020;
            return cp;
        }
    }
}

class MinimalChildPocHost
{
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSIsChildSessionsEnabled(out bool enabled);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnableChildSessions(bool enable);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnumerateSessions(IntPtr hServer, int Reserved, int Version, out IntPtr ppSessionInfo, out int pCount);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr pMemory);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool WTSQuerySessionInformation(IntPtr hServer, uint SessionId, int InfoClass, out IntPtr ppBuffer, out uint pBytesReturned);
    [StructLayout(LayoutKind.Sequential)] struct WTS_SESSION_INFO { public uint SessionID; public IntPtr pWinStationName; public int State; }
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int PutBstrFn(IntPtr pThis, [MarshalAs(UnmanagedType.BStr)] string val);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int PutBoolFn(IntPtr pThis, [MarshalAs(UnmanagedType.VariantBool)] bool val);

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

    static uint FindSessionIdForUser(string userName)
    {
        IntPtr pInfo; int count;
        if (!WTSEnumerateSessions(IntPtr.Zero, 0, 1, out pInfo, out count)) return 0xFFFFFFFF;
        int stride = Marshal.SizeOf(typeof(WTS_SESSION_INFO));
        try
        {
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
                        return info.SessionID;
                }
            }
        }
        finally { WTSFreeMemory(pInfo); }
        return 0xFFFFFFFF;
    }

    static void WriteBootFile(string bootFile, int controlPort, string token, string workspaceDir, string agentUser)
    {
        var json = new JavaScriptSerializer();
        var obj = new Dictionary<string, object>
        {
            { "computerId", "poc_minimal" },
            { "agentPort", 0 },
            { "controlPort", controlPort },
            { "token", token },
            { "nonce", Guid.NewGuid().ToString("N") },
            { "workspaceDir", workspaceDir },
            { "updatedAtUtc", DateTime.UtcNow.ToString("o") }
        };
        string tmp = bootFile + "." + Guid.NewGuid().ToString("N") + ".tmp";
        var fs = new FileSecurity();
        fs.SetAccessRuleProtection(true, false);
        fs.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null), FileSystemRights.FullControl, AccessControlType.Allow));
        fs.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null), FileSystemRights.FullControl, AccessControlType.Allow));
        using (var id = WindowsIdentity.GetCurrent())
            if (id != null && id.User != null)
                fs.AddAccessRule(new FileSystemAccessRule(id.User, FileSystemRights.FullControl, AccessControlType.Allow));
        fs.AddAccessRule(new FileSystemAccessRule(Environment.MachineName + "\\" + agentUser, FileSystemRights.Read, AccessControlType.Allow));
        using (var stream = File.Create(tmp, 4096, FileOptions.None, fs))
        using (var sw = new StreamWriter(stream, new UTF8Encoding(false)))
            sw.Write(json.Serialize(obj));
        if (File.Exists(bootFile)) File.Delete(bootFile);
        File.Move(tmp, bootFile);
    }

    [STAThread]
    static void Main(string[] args)
    {
        var json = new JavaScriptSerializer();
        var cfg = json.Deserialize<Dictionary<string, object>>(Console.In.ReadToEnd());
        string user = Convert.ToString(cfg["user"]);
        string pass = Convert.ToString(cfg["password"]);
        int width = Convert.ToInt32(cfg["width"]);
        int height = Convert.ToInt32(cfg["height"]);
        int colorDepth = cfg.ContainsKey("colorDepth") ? Convert.ToInt32(cfg["colorDepth"]) : 32;
        bool rdpSlim = cfg.ContainsKey("rdpSlim") && Convert.ToBoolean(cfg["rdpSlim"]);
        string startProgram = cfg.ContainsKey("startProgram") ? Convert.ToString(cfg["startProgram"]) : "";
        string bootFile = Convert.ToString(cfg["bootFile"]);
        string workspaceDir = Convert.ToString(cfg["workspaceDir"]);
        string token = Convert.ToString(cfg["token"]);
        string stateFile = Convert.ToString(cfg["stateFile"]);
        string stopFile = Convert.ToString(cfg["stopFile"]);

        bool en;
        if (!WTSIsChildSessionsEnabled(out en) || !en) WTSEnableChildSessions(true);

        var ctrlListener = new TcpListener(IPAddress.Loopback, 0);
        ctrlListener.Server.ExclusiveAddressUse = true;
        ctrlListener.Start();
        int controlPort = ((IPEndPoint)ctrlListener.LocalEndpoint).Port;
        int agentPort = 0;
        bool stopFlag = false;

        var ctrlThread = new Thread(() =>
        {
            while (!stopFlag)
            {
                try
                {
                    using (var c = ctrlListener.AcceptTcpClient())
                    using (var s = c.GetStream())
                    using (var r = new StreamReader(s, Encoding.UTF8))
                    using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                    {
                        string line = r.ReadLine();
                        if (string.IsNullOrEmpty(line)) continue;
                        var req = json.Deserialize<Dictionary<string, object>>(line);
                        if (req == null || !req.ContainsKey("token") || !string.Equals(Convert.ToString(req["token"]), token, StringComparison.Ordinal))
                        {
                            w.WriteLine("{\"ok\":false,\"error\":\"unauthorized\"}");
                            continue;
                        }
                        var p = req.ContainsKey("params") ? (Dictionary<string, object>)req["params"] : new Dictionary<string, object>();
                        if (Convert.ToString(req["method"]) == "agentReady")
                        {
                            agentPort = Convert.ToInt32(p["agentPort"]);
                            w.WriteLine("{\"ok\":true,\"result\":{\"accepted\":true}}");
                        }
                        else
                        {
                            w.WriteLine("{\"ok\":true,\"result\":{\"agentPort\":" + agentPort + "}}");
                        }
                    }
                }
                catch { if (stopFlag) break; }
            }
        });
        ctrlThread.IsBackground = true;
        ctrlThread.Start();

        var form = new PocForm
        {
            FormBorderStyle = FormBorderStyle.None,
            ShowInTaskbar = false,
            Location = new Point(0, 0),
            Size = new Size(width, height),
            Opacity = 0.01
        };
        var ax = new PocAxHost("A0C63C30-F08D-4AB4-907C-34905D770C7D") { Dock = DockStyle.Fill };
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        object ocx = ax.Ocx;
        var sink = new PocSink();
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
        rdp.DesktopWidth = width;
        rdp.DesktopHeight = height;
        rdp.ColorDepth = colorDepth;

        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = true;
        adv.AuthenticationLevel = 0;
        adv.RedirectClipboard = false;
        adv.SmartSizing = true;

        var slimNotes = new List<string>();
        if (rdpSlim)
        {
            // Disable wallpaper(0x1), fullwindowdrag(0x2), menuanim(0x4), theming(0x8), cursorshadow(0x20), font smoothing(0), desktop composition kept for DWM BitBlt
            try { adv.PerformanceFlags = 0x01 | 0x02 | 0x04 | 0x08 | 0x20; slimNotes.Add("PerfFlags=0x2F"); } catch (Exception ex) { slimNotes.Add("PerfFlagsErr:" + ex.Message); }
            try { adv.RedirectDrives = false; slimNotes.Add("RedirectDrives=false"); } catch { }
            try { adv.RedirectPrinters = false; slimNotes.Add("RedirectPrinters=false"); } catch { }
            try { adv.RedirectPorts = false; slimNotes.Add("RedirectPorts=false"); } catch { }
            try { adv.RedirectSmartCards = false; slimNotes.Add("RedirectSmartCards=false"); } catch { }
            try { adv.RedirectPOSDevices = false; slimNotes.Add("RedirectPOSDevices=false"); } catch { }
            try { adv.AudioRedirectionMode = 2; slimNotes.Add("AudioMode=2"); } catch { }
            try { adv.BitmapPeristence = 0; slimNotes.Add("BitmapPersistence=0"); } catch { }
            try { adv.DisableRdpdr = 1; slimNotes.Add("DisableRdpdr=1"); } catch { }
        }

        string startProgramNote = "none";
        if (!string.IsNullOrEmpty(startProgram))
        {
            try
            {
                dynamic sec = rdp.SecuredSettings2;
                sec.StartProgram = startProgram;
                startProgramNote = "SecuredSettings2.StartProgram=" + startProgram;
            }
            catch (Exception ex)
            {
                startProgramNote = "StartProgramErr:" + ex.Message;
            }
        }

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);

        WriteBootFile(bootFile, controlPort, token, workspaceDir, user);

        var sw = Stopwatch.StartNew();
        rdp.Connect();
        uint sid = 0xFFFFFFFF;
        while (sw.ElapsedMilliseconds < 40000 && !sink.Disconnected)
        {
            Application.DoEvents();
            Thread.Sleep(50);
            if (sink.LoginComplete)
            {
                sid = FindSessionIdForUser(user);
                if (sid != 0xFFFFFFFF) break;
            }
        }

        // Wait up to 12s for agentReady callback
        var swAgent = Stopwatch.StartNew();
        while (swAgent.ElapsedMilliseconds < 12000 && agentPort == 0 && !sink.Disconnected)
        {
            Application.DoEvents();
            Thread.Sleep(50);
        }

        var state = new Dictionary<string, object>
        {
            { "status", sid != 0xFFFFFFFF ? "ready" : "error" },
            { "sessionId", sid != 0xFFFFFFFF ? (int)sid : -1 },
            { "hostPid", Process.GetCurrentProcess().Id },
            { "agentPort", agentPort },
            { "controlPort", controlPort },
            { "loginElapsedSec", Math.Round(sw.Elapsed.TotalSeconds, 2) },
            { "disconnected", sink.Disconnected },
            { "discReason", sink.DiscReason },
            { "slimNotes", slimNotes },
            { "startProgramNote", startProgramNote }
        };
        File.WriteAllText(stateFile, json.Serialize(state), new UTF8Encoding(false));

        while (!stopFlag && !sink.Disconnected && !File.Exists(stopFile))
        {
            Application.DoEvents();
            Thread.Sleep(50);
        }

        stopFlag = true;
        try { ctrlListener.Stop(); } catch { }
        try { if (!sink.Disconnected) rdp.Disconnect(); } catch { }
        try { form.Close(); } catch { }
    }
}
