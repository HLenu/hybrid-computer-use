using System;
using System.Diagnostics;
using System.Drawing;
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
}

class Sink : IMsTscAxEvents
{
    public bool Connected, LoginComplete, Disconnected;
    public void OnConnecting() { Console.WriteLine("[EVT] OnConnecting"); }
    public void OnConnected() { Console.WriteLine("[EVT] OnConnected"); Connected = true; }
    public void OnLoginComplete() { Console.WriteLine("[EVT] OnLoginComplete"); LoginComplete = true; }
    public void OnDisconnected(int r) { Console.WriteLine("[EVT] OnDisconnected=" + r); Disconnected = true; }
}

class RdpHost : AxHost
{
    public RdpHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2GFullProof
{
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSGetChildSessionId(out uint sid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr OpenDesktop(string n, uint f, bool i, uint a);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr h);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool GetCursorPos(out Point pt);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder sb, int n);

    static string ProbeHostDefault()
    {
        string r = "";
        var t = new Thread(() =>
        {
            IntPtr d = OpenDesktop("Default", 0, false, 0x01FF);
            SetThreadDesktop(d);
            IntPtr fg = GetForegroundWindow();
            Point pt; GetCursorPos(out pt);
            var sb = new StringBuilder(128);
            if (fg != IntPtr.Zero) GetWindowText(fg, sb, 128);
            r = "fg=0x" + fg.ToString("X") + "('" + sb + "') cursor=(" + pt.X + "," + pt.Y + ")";
            CloseDesktop(d);
        });
        t.Start(); t.Join(3000);
        return r;
    }

    static void RunHidden(string exe, string args)
    {
        var psi = new ProcessStartInfo(exe, args) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true };
        using (var p = Process.Start(psi))
        {
            p.StandardOutput.ReadToEnd();
            p.StandardError.ReadToEnd();
            p.WaitForExit(10000);
        }
    }

    static void SpawnInSessionViaSystemTask(uint sid, string exePath)
    {
        string launcher = @"<REPO_ROOT>\experiments\exp2_child_session\SessionLauncher.exe";
        string taskName = "AgyExp2SpawnOnce";
        string tr = "\\\"" + launcher + "\\\" " + sid + " \\\"" + exePath + "\\\"";
        RunHidden("schtasks.exe", "/Create /F /RU SYSTEM /SC ONCE /ST 00:00 /TN " + taskName + " /TR \"" + tr + "\"");
        RunHidden("schtasks.exe", "/Run /TN " + taskName);
        Thread.Sleep(800);
        RunHidden("schtasks.exe", "/Delete /F /TN " + taskName);
    }

    [STAThread]
    static void Main()
    {
        string outDir = @"<REPO_ROOT>\experiments\exp2_child_session\out";
        Directory.CreateDirectory(outDir);
        string doneFlag = Path.Combine(outDir, "DONE.flag");
        string workerExe = @"<REPO_ROOT>\experiments\exp2_child_session\Exp2Worker.exe";
        if (File.Exists(doneFlag)) File.Delete(doneFlag);

        Console.WriteLine("[HOST BEFORE] " + ProbeHostDefault());

        var wd = new Thread(() => { Thread.Sleep(30000); Console.WriteLine("[WATCHDOG] 30s exit"); Environment.Exit(2); });
        wd.IsBackground = true; wd.Start();

        var form = new Form
        {
            FormBorderStyle = FormBorderStyle.None,
            ShowInTaskbar = false,
            StartPosition = FormStartPosition.Manual,
            Location = new Point(-32000, -32000),
            Size = new Size(1280, 800)
        };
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

        dynamic rdp = ocx;
        rdp.Server = "localhost";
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
        ext.set_Property("DisableCredentialsDelegation", ref vTrue);
        ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);

        var sw = Stopwatch.StartNew();
        rdp.Connect();

        uint childSid = 0xFFFFFFFF;
        bool spawned = false;

        for (int i = 0; i < 250; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.Disconnected) break;

            uint sid;
            if (childSid == 0xFFFFFFFF && WTSGetChildSessionId(out sid) && sid != 0xFFFFFFFF)
            {
                childSid = sid;
                Console.WriteLine(string.Format("[T+{0:0.00}s] ChildSessionId={1}", sw.Elapsed.TotalSeconds, childSid));
            }

            // Wait until explorer.exe or dwm.exe is running inside childSid (or 2.5s after Connected)
            if (childSid != 0xFFFFFFFF && sink.Connected && !spawned && sw.Elapsed.TotalSeconds >= 3.5)
            {
                spawned = true;
                long bytes = 0; int cnt = 0;
                Console.WriteLine("[SESSION " + childSid + " PROCESSES BEFORE WORKER]");
                foreach (var p in Process.GetProcesses())
                {
                    try
                    {
                        if (p.SessionId == (int)childSid)
                        {
                            cnt++; bytes += p.WorkingSet64;
                            Console.WriteLine("  PID=" + p.Id + " " + p.ProcessName + " (" + (p.WorkingSet64 / 1048576) + " MB)");
                        }
                    }
                    catch { }
                }
                Console.WriteLine("  TOTAL: " + cnt + " procs, " + (bytes / 1048576) + " MB WorkingSet");
                Console.WriteLine("[SPAWN] Launching Exp2Worker.exe inside Session " + childSid + "...");
                SpawnInSessionViaSystemTask(childSid, workerExe);
                string llog = Path.Combine(outDir, "launcher.log");
                if (File.Exists(llog)) Console.WriteLine("[LAUNCHER] " + File.ReadAllText(llog));
            }

            if (File.Exists(doneFlag))
            {
                Console.WriteLine(string.Format("[T+{0:0.00}s] WORKER DONE: {1}", sw.Elapsed.TotalSeconds, File.ReadAllText(doneFlag)));
                break;
            }
        }

        Console.WriteLine("[HOST AFTER]  " + ProbeHostDefault());
        try { if ((short)rdp.Connected != 0) rdp.Disconnect(); } catch { }
        for (int i = 0; i < 10; i++) { Application.DoEvents(); Thread.Sleep(100); }
        form.Close();
        Environment.Exit(0);
    }
}
