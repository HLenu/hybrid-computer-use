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

// IMsTscAxEvents dispinterface: {336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6}
[ComImport]
[Guid("336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6")]
[InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
public interface IMsTscAxEvents
{
    [DispId(1)] void OnConnecting();
    [DispId(2)] void OnConnected();
    [DispId(3)] void OnLoginComplete();
    [DispId(4)] void OnDisconnected(int discReason);
    [DispId(10)] void OnFatalError(int errorCode);
    [DispId(11)] void OnWarning(int warningCode);
    [DispId(15)] void OnAuthenticationWarningDisplayed();
    [DispId(16)] void OnAuthenticationWarningDismissed();
    [DispId(18)] void OnLogonError(int lError);
}

class RdpEventSink : IMsTscAxEvents
{
    public void OnConnecting() { Console.WriteLine("[EVT] OnConnecting"); }
    public void OnConnected() { Console.WriteLine("[EVT] OnConnected"); }
    public void OnLoginComplete() { Console.WriteLine("[EVT] OnLoginComplete"); }
    public void OnDisconnected(int r) { Console.WriteLine("[EVT] OnDisconnected reason=" + r); }
    public void OnFatalError(int e) { Console.WriteLine("[EVT] OnFatalError code=" + e); }
    public void OnWarning(int w) { Console.WriteLine("[EVT] OnWarning code=" + w); }
    public void OnAuthenticationWarningDisplayed() { Console.WriteLine("[EVT] OnAuthenticationWarningDisplayed"); }
    public void OnAuthenticationWarningDismissed() { Console.WriteLine("[EVT] OnAuthenticationWarningDismissed"); }
    public void OnLogonError(int e) { Console.WriteLine("[EVT] OnLogonError err=" + e); }
}

class RdpHostControl : AxHost
{
    public RdpHostControl(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2DEvents
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSGetChildSessionId(out uint sessionId);

    [STAThread]
    static void Main(string[] args)
    {
        bool credSsp = args.Length > 0 ? args[0] == "1" : true;
        bool negSec = args.Length > 1 ? args[1] == "1" : false;
        string clsid = args.Length > 2 ? args[2] : "A0C63C30-F08D-4AB4-907C-34905D770C7D";

        var wd = new Thread(() => { Thread.Sleep(9000); Console.WriteLine("[WATCHDOG] 9s exit"); Environment.Exit(2); });
        wd.IsBackground = true; wd.Start();

        var form = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, StartPosition = FormStartPosition.Manual, Location = new Point(-32000, -32000), Size = new Size(1280, 800) };
        var ax = new RdpHostControl(clsid) { Dock = DockStyle.Fill };
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        object ocx = ax.Ocx;
        // Hook COM connection point for IMsTscAxEvents!
        var cpc = ocx as System.Runtime.InteropServices.ComTypes.IConnectionPointContainer;
        if (cpc != null)
        {
            Guid iid = new Guid("336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6");
            System.Runtime.InteropServices.ComTypes.IConnectionPoint cp;
            cpc.FindConnectionPoint(ref iid, out cp);
            int cookie;
            cp.Advise(new RdpEventSink(), out cookie);
            Console.WriteLine("[EVT] Event sink attached cookie=" + cookie);
        }

        dynamic rdp = ocx;
        rdp.Server = "localhost";
        rdp.DesktopWidth = 1280;
        rdp.DesktopHeight = 800;
        rdp.ColorDepth = 32;

        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = credSsp;
        adv.NegotiateSecurityLayer = negSec;
        adv.AuthenticationLevel = 0;

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property("ConnectToChildSession", ref vTrue);

        Console.WriteLine("[AX] Connect(credSsp=" + credSsp + ", negSec=" + negSec + ")...");
        try { rdp.Connect(); }
        catch (Exception ex) { Console.WriteLine("[THROW] " + ex.Message); Environment.Exit(3); }

        for (int i = 0; i < 70; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            uint sid;
            if (WTSGetChildSessionId(out sid) && sid != 0xFFFFFFFF && (short)rdp.Connected == 1)
            {
                Console.WriteLine("[SUCCESS!] ChildSessionId=" + sid);
                Thread.Sleep(1000);
                rdp.Disconnect();
                Environment.Exit(0);
            }
        }
        Console.WriteLine("[END] Connected=" + rdp.Connected + " extReason=" + rdp.ExtendedDisconnectReason);
        Environment.Exit(1);
    }
}
