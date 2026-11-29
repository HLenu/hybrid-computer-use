using System;
using System.Diagnostics;
using System.Drawing;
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
    public bool Disconnected = false;
    public int DiscReason = 0;
    public void OnConnecting() { Console.WriteLine("[EVT] OnConnecting"); }
    public void OnConnected() { Console.WriteLine("[EVT] OnConnected"); }
    public void OnLoginComplete() { Console.WriteLine("[EVT] OnLoginComplete"); }
    public void OnDisconnected(int r) { Console.WriteLine("[EVT] OnDisconnected reason=" + r + " (0x" + r.ToString("X") + ")"); Disconnected = true; DiscReason = r; }
    public void OnFatalError(int e) { Console.WriteLine("[EVT] OnFatalError code=" + e); }
    public void OnWarning(int w) { Console.WriteLine("[EVT] OnWarning code=" + w); }
    public void OnAuthenticationWarningDisplayed() { Console.WriteLine("[EVT] OnAuthWarningDisplayed"); }
    public void OnAuthenticationWarningDismissed() { Console.WriteLine("[EVT] OnAuthWarningDismissed"); }
    public void OnLogonError(int e) { Console.WriteLine("[EVT] OnLogonError err=" + e + " (0x" + e.ToString("X") + ")"); }
}

class RdpHostControl : AxHost
{
    public RdpHostControl(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2EExactError
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSGetChildSessionId(out uint sessionId);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PutBoolFn(IntPtr pThis, [MarshalAs(UnmanagedType.VariantBool)] bool val);

    static int CallVtablePutBool(object ocx, Guid iid, int vtableByteOffset, bool val)
    {
        IntPtr pUnk = Marshal.GetIUnknownForObject(ocx);
        IntPtr pIf = IntPtr.Zero;
        try
        {
            int hr = Marshal.QueryInterface(pUnk, ref iid, out pIf);
            if (hr != 0) return hr;
            IntPtr vtbl = Marshal.ReadIntPtr(pIf);
            IntPtr fnPtr = Marshal.ReadIntPtr(vtbl, vtableByteOffset);
            var fn = (PutBoolFn)Marshal.GetDelegateForFunctionPointer(fnPtr, typeof(PutBoolFn));
            return fn(pIf, val);
        }
        finally
        {
            if (pIf != IntPtr.Zero) Marshal.Release(pIf);
            if (pUnk != IntPtr.Zero) Marshal.Release(pUnk);
        }
    }

    [STAThread]
    static void Main(string[] args)
    {
        bool disableDeleg = args.Length > 0 && args[0] == "1";
        string propName = args.Length > 1 ? args[1] : "ConnectToChildSession";
        Console.WriteLine("[CFG] prop=" + propName + " disableDeleg=" + disableDeleg);

        var wd = new Thread(() => { Thread.Sleep(7000); Console.WriteLine("[WATCHDOG] 7s exit"); Environment.Exit(2); });
        wd.IsBackground = true; wd.Start();

        var form = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, StartPosition = FormStartPosition.Manual, Location = new Point(-32000, -32000), Size = new Size(1280, 800) };
        var ax = new RdpHostControl("A0C63C30-F08D-4AB4-907C-34905D770C7D") { Dock = DockStyle.Fill };
        form.Controls.Add(ax);
        form.CreateControl();
        form.Show();

        object ocx = ax.Ocx;
        var sink = new RdpEventSink();
        var cpc = (System.Runtime.InteropServices.ComTypes.IConnectionPointContainer)ocx;
        Guid evIid = new Guid("336D5562-EFA8-482E-8CB3-C5C0FC7A7DB6");
        System.Runtime.InteropServices.ComTypes.IConnectionPoint cp;
        cpc.FindConnectionPoint(ref evIid, out cp);
        int cookie; cp.Advise(sink, out cookie);

        // Call NonScriptable3/4/5 vtable slots directly (exact offsets from TypeLib!)
        // NonScriptable3 {b3378d90-0728-45c7-8ed7-b6159fb92219}: off=152 PromptForCredentials, off=184 EnableCredSspSupport
        // NonScriptable4 {f50fa8aa-1c7d-4f59-b15c-a90cacae1fcb}: off=376 PromptForCredsOnClient
        // NonScriptable5 {4f6996d5-d7b1-412c-b0ff-063718566907}: off=504 AllowPromptingForCredentials
        Console.WriteLine("  put_PromptForCredentials(false) hr=0x" + CallVtablePutBool(ocx, new Guid("b3378d90-0728-45c7-8ed7-b6159fb92219"), 152, false).ToString("X8"));
        Console.WriteLine("  put_EnableCredSspSupport(true)  hr=0x" + CallVtablePutBool(ocx, new Guid("b3378d90-0728-45c7-8ed7-b6159fb92219"), 184, true).ToString("X8"));
        Console.WriteLine("  put_PromptForCredsOnClient(false) hr=0x" + CallVtablePutBool(ocx, new Guid("f50fa8aa-1c7d-4f59-b15c-a90cacae1fcb"), 376, false).ToString("X8"));
        Console.WriteLine("  put_AllowPromptingForCredentials(false) hr=0x" + CallVtablePutBool(ocx, new Guid("4f6996d5-d7b1-412c-b0ff-063718566907"), 504, false).ToString("X8"));

        dynamic rdp = ocx;
        rdp.Server = "localhost";
        rdp.DesktopWidth = 1280;
        rdp.DesktopHeight = 800;
        rdp.ColorDepth = 32;
        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = true;
        adv.AuthenticationLevel = 0;

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property(propName, ref vTrue);
        if (disableDeleg)
        {
            ext.set_Property("DisableCredentialsDelegation", ref vTrue);
        }

        Console.WriteLine("[AX] Connecting...");
        rdp.Connect();

        for (int i = 0; i < 55; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.Disconnected)
            {
                int er = (int)rdp.ExtendedDisconnectReason;
                string desc = "";
                try { desc = rdp.GetErrorDescription((uint)sink.DiscReason, (uint)er); } catch { }
                Console.WriteLine("[EXACT ERROR] discReason=" + sink.DiscReason + " extReason=" + er + " desc='" + desc + "'");
                Environment.Exit(1);
            }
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
        Environment.Exit(2);
    }
}
