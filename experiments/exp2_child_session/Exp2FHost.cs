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
    public bool LoginComplete;
    public bool Disconnected;
    public void OnConnecting() { Console.WriteLine("[EVT] OnConnecting"); }
    public void OnConnected() { Console.WriteLine("[EVT] OnConnected"); }
    public void OnLoginComplete() { Console.WriteLine("[EVT] OnLoginComplete!"); LoginComplete = true; }
    public void OnDisconnected(int r) { Console.WriteLine("[EVT] OnDisconnected=" + r); Disconnected = true; }
}

class RdpHost : AxHost
{
    public RdpHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2FHost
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

    [STAThread]
    static void Main(string[] args)
    {
        string workerExe = @"<REPO_ROOT>\experiments\exp2_child_session\Exp2Worker.exe";
        string doneFlag = @"<REPO_ROOT>\experiments\exp2_child_session\out\DONE.flag";
        if (File.Exists(doneFlag)) File.Delete(doneFlag);

        bool useStartProgram = args.Length > 0 && args[0] == "startprog";
        Console.WriteLine("[HOST BEFORE] " + ProbeHostDefault());
        Console.WriteLine("[MODE] useStartProgram=" + useStartProgram);

        var wd = new Thread(() => { Thread.Sleep(25000); Console.WriteLine("[WATCHDOG] 25s exit"); Environment.Exit(2); });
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

        if (useStartProgram)
        {
            rdp.SecuredSettings3.StartProgram = workerExe;
            rdp.SecuredSettings3.WorkDir = Path.GetDirectoryName(workerExe);
        }

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        ext.set_Property("DisableCredentialsDelegation", ref vTrue);
        // Also test read-only / no client mouse interference!
        ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);

        var sw = Stopwatch.StartNew();
        rdp.Connect();

        uint childSid = 0xFFFFFFFF;
        bool spawnedViaTask = false;
        long totalSessionMemMb = 0;

        for (int i = 0; i < 200; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.Disconnected) break;

            uint sid;
            if (childSid == 0xFFFFFFFF && WTSGetChildSessionId(out sid) && sid != 0xFFFFFFFF)
            {
                childSid = sid;
                Console.WriteLine(string.Format("[T+{0:0.00}s] ChildSessionId={1} LoginComplete={2}", sw.Elapsed.TotalSeconds, childSid, sink.LoginComplete));
            }

            if (sink.LoginComplete && childSid != 0xFFFFFFFF && !useStartProgram && !spawnedViaTask)
            {
                spawnedViaTask = true;
                Console.WriteLine(string.Format("[T+{0:0.00}s] LoginComplete! Listing Session {1} procs & spawning Exp2Worker into Session {1}...", sw.Elapsed.TotalSeconds, childSid));
                long bytes = 0;
                int count = 0;
                foreach (var p in Process.GetProcesses())
                {
                    try
                    {
                        if (p.SessionId == (int)childSid)
                        {
                            count++;
                            bytes += p.WorkingSet64;
                            Console.WriteLine("  [S" + childSid + "] PID=" + p.Id + " " + p.ProcessName + " (" + (p.WorkingSet64 / 1048576) + " MB)");
                        }
                    }
                    catch { }
                }
                totalSessionMemMb = bytes / 1048576;
                Console.WriteLine("  [S" + childSid + " TOTAL] " + count + " procs, " + totalSessionMemMb + " MB WorkingSet");

                // Launch a tiny LocalSystem helper via Task Scheduler? No, wait: first test if StartProgram worked!
                // Here just break if not useStartProgram
                break;
            }

            if (File.Exists(doneFlag))
            {
                Console.WriteLine(string.Format("[T+{0:0.00}s] Worker DONE.flag detected: {1}", sw.Elapsed.TotalSeconds, File.ReadAllText(doneFlag)));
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
