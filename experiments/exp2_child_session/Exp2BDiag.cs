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

class RdpHostControl : AxHost
{
    public RdpHostControl(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2BDiag
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSGetChildSessionId(out uint sessionId);

    [STAThread]
    static void Main(string[] args)
    {
        bool credSsp = args.Length > 0 && args[0] == "credssp";
        bool noPrompt = !(args.Length > 1 && args[1] == "prompt");
        string clsid = args.Length > 2 ? args[2] : "A0C63C30-F08D-4AB4-907C-34905D770C7D"; // MsTscAx.11

        Console.WriteLine("[CFG] credSsp=" + credSsp + " noPrompt=" + noPrompt + " clsid=" + clsid);

        // Hard watchdog so we NEVER hang on a hidden modal dialog!
        var watchdog = new Thread(() =>
        {
            Thread.Sleep(12000);
            Console.WriteLine("[WATCHDOG] Timed out at 12s (likely modal dialog). Exiting forcefully.");
            Environment.Exit(2);
        });
        watchdog.IsBackground = true;
        watchdog.Start();

        var form = new Form();
        form.FormBorderStyle = FormBorderStyle.None;
        form.ShowInTaskbar = false;
        form.StartPosition = FormStartPosition.Manual;
        form.Location = new System.Drawing.Point(-32000, -32000);
        form.Size = new System.Drawing.Size(1280, 800);

        var ax = new RdpHostControl(clsid);
        ax.Dock = DockStyle.Fill;
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        var sw = Stopwatch.StartNew();
        object ocx = ax.Ocx;
        dynamic rdp = ocx;
        rdp.Server = "localhost";
        rdp.DesktopWidth = 1280;
        rdp.DesktopHeight = 800;
        rdp.ColorDepth = 32;

        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = credSsp;
        adv.AuthenticationLevel = 0;
        adv.NegotiateSecurityLayer = true;
        adv.RedirectClipboard = false;
        if (noPrompt)
        {
            try { adv.EnableAutoReconnect = false; } catch { }
            try { rdp.SecuredSettings3.StartProgram = ""; } catch { }
        }

        // Disable credential prompt via ExtendedSettings if available
        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        object vFalse = false;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        if (noPrompt)
        {
            try { ext.set_Property("AllowPromptingForCredentials", ref vFalse); Console.WriteLine("[EXT] AllowPromptingForCredentials=false"); }
            catch (Exception ex) { Console.WriteLine("[EXT] AllowPromptingForCredentials err: " + ex.Message); }
            try { ext.set_Property("DisableCredentialsDelegation", ref vFalse); } catch { }
        }

        Console.WriteLine("[AX] Connecting...");
        rdp.Connect();

        short lastState = -1;
        for (int i = 0; i < 100; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            short st = (short)rdp.Connected;
            uint sid;
            bool okSid = WTSGetChildSessionId(out sid);
            if (st != lastState || (okSid && sid != 0xFFFFFFFF) || i % 15 == 0)
            {
                int extReason = 0;
                try { extReason = (int)rdp.ExtendedDisconnectReason; } catch { }
                Console.WriteLine(string.Format("[T+{0:0.0}s] Connected={1} extReason={2} childSid(ok={3},sid={4})", sw.Elapsed.TotalSeconds, st, extReason, okSid, sid));
                lastState = st;
            }
            if (st == 0 && i > 3)
            {
                Console.WriteLine("[DONE] Disconnected early! extReason=" + rdp.ExtendedDisconnectReason);
                break;
            }
            if (st == 1 && okSid && sid != 0xFFFFFFFF)
            {
                Console.WriteLine("[SUCCESS!] CHILD SESSION CONNECTED! SessionId=" + sid + " in " + sw.Elapsed.TotalSeconds.ToString("0.00") + "s");
                Thread.Sleep(1500);
                rdp.Disconnect();
                break;
            }
        }
        Environment.Exit(0);
    }
}
