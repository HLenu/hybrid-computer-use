using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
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
}

class Sink : IMsTscAxEvents
{
    public bool Connected, LoginComplete, Disconnected;
    public void OnConnecting() { Console.WriteLine("[EVT] OnConnecting"); }
    public void OnConnected() { Console.WriteLine("[EVT] OnConnected"); Connected = true; }
    public void OnLoginComplete() { Console.WriteLine("[EVT] OnLoginComplete!"); LoginComplete = true; }
    public void OnDisconnected(int r) { Console.WriteLine("[EVT] OnDisconnected=" + r); Disconnected = true; }
}

class RdpHost : AxHost
{
    public RdpHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class Exp2HSeeCanvas
{
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSGetChildSessionId(out uint sid);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string win);

    static void CaptureForm(Form f, string path)
    {
        using (var bmp = new Bitmap(f.Width, f.Height, PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(bmp))
        {
            IntPtr hdc = g.GetHdc();
            PrintWindow(f.Handle, hdc, 2);
            g.ReleaseHdc(hdc);
            bmp.Save(path, ImageFormat.Png);
            Console.WriteLine("[CAP] Saved " + Path.GetFileName(path));
        }
    }

    static string RunQwin()
    {
        var psi = new ProcessStartInfo("qwinsta.exe", "") { RedirectStandardOutput = true, UseShellExecute = false, CreateNoWindow = true };
        using (var p = Process.Start(psi)) { string s = p.StandardOutput.ReadToEnd(); p.WaitForExit(3000); return s.Trim(); }
    }

    [STAThread]
    static void Main()
    {
        string outDir = @"<REPO_ROOT>\experiments\exp2_child_session\out";
        Directory.CreateDirectory(outDir);

        var wd = new Thread(() => { Thread.Sleep(15000); Console.WriteLine("[WATCHDOG] 15s"); Environment.Exit(2); });
        wd.IsBackground = true; wd.Start();

        // Keep form at (0,0) on our ALREADY-HIDDEN exebox desktop so PrintWindow captures cleanly without showing on host Default!
        var form = new Form
        {
            FormBorderStyle = FormBorderStyle.None,
            ShowInTaskbar = false,
            StartPosition = FormStartPosition.Manual,
            Location = new Point(0, 0),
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

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        ext.set_Property("DisableCredentialsDelegation", ref vTrue);

        rdp.Connect();
        for (int i = 0; i < 45; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.Disconnected) break;
        }
        uint sid; WTSGetChildSessionId(out sid);
        Console.WriteLine("[STATE] Connected=" + sink.Connected + " LoginComplete=" + sink.LoginComplete + " ChildSid=" + sid);
        Console.WriteLine("[QWINSTA]\n" + RunQwin());
        CaptureForm(form, Path.Combine(outDir, "canvas_after_connect.png"));

        // Try sending Enter key via IMsRdpClientNonScriptable::SendKeys or PostMessage to input child!
        // Let's also see what happens after 3 more seconds
        try
        {
            // Send Enter scancode (0x1C) via PostMessage to inner IHWindowClass
            IntPtr uiMain = FindWindowEx(ax.Handle, IntPtr.Zero, "UIMainClass", null);
            IntPtr uiCont = uiMain != IntPtr.Zero ? FindWindowEx(uiMain, IntPtr.Zero, "UIContainerClass", null) : IntPtr.Zero;
            IntPtr ihWnd = uiCont != IntPtr.Zero ? FindWindowEx(uiCont, IntPtr.Zero, "IHWindowClass", null) : IntPtr.Zero;
            Console.WriteLine("[HWND] uiMain=0x" + uiMain.ToString("X") + " uiCont=0x" + uiCont.ToString("X") + " ihWnd=0x" + ihWnd.ToString("X"));
            if (ihWnd != IntPtr.Zero)
            {
                PostMessage(ihWnd, 0x0100, (IntPtr)0x0D, (IntPtr)0x001C0001); // WM_KEYDOWN VK_RETURN
                PostMessage(ihWnd, 0x0101, (IntPtr)0x0D, unchecked((IntPtr)0xC01C0001)); // WM_KEYUP
                Console.WriteLine("[KEY] Sent VK_RETURN to IHWindowClass!");
            }
        }
        catch (Exception ex) { Console.WriteLine("[KEY ERR] " + ex.Message); }

        for (int i = 0; i < 45; i++)
        {
            Application.DoEvents();
            Thread.Sleep(100);
            if (sink.LoginComplete || sink.Disconnected) break;
        }
        Console.WriteLine("[STATE2] Connected=" + sink.Connected + " LoginComplete=" + sink.LoginComplete);
        Console.WriteLine("[QWINSTA2]\n" + RunQwin());
        CaptureForm(form, Path.Combine(outDir, "canvas_after_enter.png"));

        try { if ((short)rdp.Connected != 0) rdp.Disconnect(); } catch { }
        for (int i = 0; i < 10; i++) { Application.DoEvents(); Thread.Sleep(100); }
        Environment.Exit(0);
    }
}
