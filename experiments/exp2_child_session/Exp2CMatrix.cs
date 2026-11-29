using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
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

// IMsRdpClientNonScriptable5 inherits NonScriptable4..1; let's check PromptForCredentials / ClearTextPassword via AdvancedSettings2/NonScriptable!
[ComImport]
[Guid("2F079C4C-87B2-4AFD-97AB-20CDB43038AE")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMsRdpClientNonScriptable3_Stub { }

class RdpHostControl : AxHost
{
    public RdpHostControl(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2CMatrix
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSGetChildSessionId(out uint sessionId);

    [STAThread]
    static void Main(string[] args)
    {
        string server = args.Length > 0 ? args[0] : "localhost";
        string user = (args.Length > 1 && args[1] != "__EMPTY__") ? args[1] : "";
        string pass = args.Length > 2 ? (args[2] == "__EMPTY__" ? "" : args[2]) : "__NONE__";
        bool credSsp = args.Length > 3 ? (args[3] == "1") : true;
        int authLevel = args.Length > 4 ? int.Parse(args[4]) : 0;
        string clsid = args.Length > 5 ? args[5] : "A0C63C30-F08D-4AB4-907C-34905D770C7D"; // MsTscAx.11

        Console.WriteLine(string.Format("[TEST] server={0} user={1} hasPass={2} credSsp={3} authLevel={4}", server, user, pass != "__NONE__", credSsp, authLevel));

        var watchdog = new Thread(() =>
        {
            Thread.Sleep(8000);
            Console.WriteLine("[WATCHDOG] 8s timeout");
            Environment.Exit(2);
        });
        watchdog.IsBackground = true;
        watchdog.Start();

        var form = new Form
        {
            FormBorderStyle = FormBorderStyle.None,
            ShowInTaskbar = false,
            StartPosition = FormStartPosition.Manual,
            Location = new System.Drawing.Point(-32000, -32000),
            Size = new System.Drawing.Size(1280, 800)
        };
        var ax = new RdpHostControl(clsid);
        ax.Dock = DockStyle.Fill;
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        object ocx = ax.Ocx;
        dynamic rdp = ocx;
        rdp.Server = server;
        if (!string.IsNullOrEmpty(user))
        {
            rdp.UserName = user;
            rdp.Domain = Environment.MachineName;
        }
        rdp.DesktopWidth = 1280;
        rdp.DesktopHeight = 800;
        rdp.ColorDepth = 32;

        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = credSsp;
        adv.AuthenticationLevel = authLevel;
        adv.NegotiateSecurityLayer = true;
        adv.RedirectClipboard = false;
        if (pass != "__NONE__")
        {
            adv.ClearTextPassword = pass;
        }

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        object checkVal;
        ext.get_Property("ConnectToChildSession", out checkVal);
        Console.WriteLine("[EXT] ConnectToChildSession readback=" + checkVal);

        var sw = Stopwatch.StartNew();
        try
        {
            rdp.Connect();
        }
        catch (Exception ex)
        {
            Console.WriteLine("[CONNECT THROW] " + ex.Message);
            Environment.Exit(3);
        }

        for (int i = 0; i < 60; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            short st = (short)rdp.Connected;
            uint sid;
            bool okSid = WTSGetChildSessionId(out sid);
            if (st == 1 && okSid && sid != 0xFFFFFFFF)
            {
                Console.WriteLine("[SUCCESS!] ChildSessionId=" + sid + " Connected=1 in " + sw.Elapsed.TotalSeconds.ToString("0.00") + "s");
                Thread.Sleep(1000);
                rdp.Disconnect();
                Environment.Exit(0);
            }
            if (st == 0 && i > 2)
            {
                int er = 0;
                try { er = (int)rdp.ExtendedDisconnectReason; } catch { }
                Console.WriteLine("[DISCONNECTED] t=" + sw.Elapsed.TotalSeconds.ToString("0.0") + "s extReason=" + er);
                Environment.Exit(1);
            }
        }
        Console.WriteLine("[TIMEOUT_LOOP] Connected=" + rdp.Connected + " extReason=" + rdp.ExtendedDisconnectReason);
        Environment.Exit(2);
    }
}
