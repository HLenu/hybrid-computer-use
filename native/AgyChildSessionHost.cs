using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

// Host-side controller for ChildSessionBackend (v2 — AV-Hardened + Live Preview Control Bar).
// Runs on Host WinSta0\Default:
//   - Background mode (default): invisible click-through window (Opacity=0.01, WS_EX_NOACTIVATE|WS_EX_TRANSPARENT) — zero focus steal.
//   - Preview mode: sleek top control bar with live status pill + Pause/Resume + Take Control/Return to AGY + Hide to Background.
//   - Zero-SYSTEM launch: writes session_boot.json (no password!) and lets the non-SYSTEM AtLogOn agent auto-bind; password read via stdin pipe.
class AgyPreviewForm : Form
{
    public bool AllowActivate = false;
    public bool AllowRealClose = false;
    public bool PreviewMode = false;
    public event Action HideRequested;

    protected override bool ShowWithoutActivation { get { return !AllowActivate; } }
    protected override CreateParams CreateParams
    {
        get
        {
            var cp = base.CreateParams;
            if (!PreviewMode)
            {
                cp.ExStyle |= 0x00000080 /* WS_EX_TOOLWINDOW */ | 0x08000000 /* WS_EX_NOACTIVATE */ | 0x00000020 /* WS_EX_TRANSPARENT */;
            }
            return cp;
        }
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (!AllowRealClose && e.CloseReason == CloseReason.UserClosing)
        {
            e.Cancel = true;
            if (HideRequested != null) HideRequested();
            return;
        }
        base.OnFormClosing(e);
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

class HostRdpSink : IMsTscAxEvents
{
    public volatile bool Connected, LoginComplete, Disconnected;
    public volatile int DiscReason;
    public void OnConnecting() { }
    public void OnConnected() { Connected = true; }
    public void OnLoginComplete() { LoginComplete = true; }
    public void OnDisconnected(int r) { Disconnected = true; DiscReason = r; }
    public void OnLogonError(int e) { }
}

class RdpAxHost : AxHost
{
    public RdpAxHost(string clsid) : base(clsid) { }
    public object Ocx { get { return this.GetOcx(); } }
}

class HostSharedState
{
    public volatile bool PreviewVisible = false;
    public volatile bool Interactive = false;
    public volatile bool AgentPaused = false;
    public volatile bool StopRequested = false;
    public volatile bool LogoffOnExit = true;
    public volatile int AgentPort = 0;
    public volatile string Token = "";
}

class AgyChildSessionHost
{
    const int GWL_EXSTYLE = -20;
    const int WS_EX_TRANSPARENT = 0x00000020;
    const int WS_EX_TOOLWINDOW = 0x00000080;
    const int WS_EX_NOACTIVATE = 0x08000000;
    const uint SWP_NOSIZE = 0x0001;
    const uint SWP_NOMOVE = 0x0002;
    const uint SWP_NOZORDER = 0x0004;
    const uint SWP_FRAMECHANGED = 0x0020;
    const uint MOVEFILE_REPLACE_EXISTING = 0x00000001;
    const uint MOVEFILE_WRITE_THROUGH = 0x00000008;

    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSIsChildSessionsEnabled(out bool enabled);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnableChildSessions(bool enable);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSLogoffSession(IntPtr hServer, uint SessionId, bool bWait);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnumerateSessions(IntPtr hServer, int Reserved, int Version, out IntPtr ppSessionInfo, out int pCount);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr pMemory);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool WTSQuerySessionInformation(IntPtr hServer, uint SessionId, int InfoClass, out IntPtr ppBuffer, out uint pBytesReturned);
    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("user32.dll", SetLastError = true)] static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool MoveFileEx(string lpExistingFileName, string lpNewFileName, uint dwFlags);

    [StructLayout(LayoutKind.Sequential)]
    struct WTS_SESSION_INFO { public uint SessionID; public IntPtr pWinStationName; public int State; }

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PutBstrFn(IntPtr pThis, [MarshalAs(UnmanagedType.BStr)] string val);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PutBoolFn(IntPtr pThis, [MarshalAs(UnmanagedType.VariantBool)] bool val);

    [ThreadStatic]
    static JavaScriptSerializer _tlsJson;
    static JavaScriptSerializer GetJson()
    {
        if (_tlsJson == null) _tlsJson = new JavaScriptSerializer();
        return _tlsJson;
    }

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

    static uint FindSessionIdForUser(string userName, bool activeOnly)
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
                if (activeOnly && info.State != 0 /* WTSActive */) continue;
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

    static void RunHidden(string exe, string args)
    {
        var psi = new ProcessStartInfo(exe, args) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true };
        using (var p = Process.Start(psi)) { p.StandardOutput.ReadToEnd(); p.StandardError.ReadToEnd(); p.WaitForExit(10000); }
    }

    static void SpawnAgentLegacy(uint sid, string binDir, int agentPort, string token, string logPath)
    {
        string launcher = Path.Combine(binDir, "AgySessionLauncher.exe");
        string agentExe = Path.Combine(binDir, "AgySessionAgent.exe");
        string taskName = "AgySpawnAgent_" + Process.GetCurrentProcess().Id;
        string tr = "\\\"" + launcher + "\\\" " + sid + " \\\"" + logPath + "\\\" \\\"" + agentExe + "\\\" " + agentPort + " " + token;
        RunHidden("schtasks.exe", "/Create /F /RU SYSTEM /SC ONCE /ST 00:00 /TN " + taskName + " /TR \"" + tr + "\"");
        RunHidden("schtasks.exe", "/Run /TN " + taskName);
        Thread.Sleep(700);
        RunHidden("schtasks.exe", "/Delete /F /TN " + taskName);
    }

    static bool SendAgentCommand(int port, string token, string method)
    {
        try
        {
            using (var c = new TcpClient())
            {
                var ar = c.BeginConnect(IPAddress.Loopback, port, null, null);
                if (!ar.AsyncWaitHandle.WaitOne(1200)) return false;
                c.EndConnect(ar);
                c.ReceiveTimeout = 2000;
                c.SendTimeout = 2000;
                using (var s = c.GetStream())
                using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                using (var r = new StreamReader(s, Encoding.UTF8))
                {
                    var req = new Dictionary<string, object>
                    {
                        { "token", token },
                        { "method", method },
                        { "params", new Dictionary<string, object>() }
                    };
                    w.WriteLine(GetJson().Serialize(req));
                    string line = r.ReadLine();
                    return !string.IsNullOrEmpty(line) && line.Contains("\"ok\":true");
                }
            }
        }
        catch { return false; }
    }

    static void WriteFileAtomic(string targetPath, string content)
    {
        string dir = Path.GetDirectoryName(targetPath);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
        string tmp = targetPath + "." + Process.GetCurrentProcess().Id + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            byte[] bytes = new UTF8Encoding(false).GetBytes(content);
            using (var fs = new FileStream(tmp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                fs.Write(bytes, 0, bytes.Length);
                fs.Flush(true);
            }
            if (!MoveFileEx(tmp, targetPath, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
            {
                throw new IOException("MoveFileEx failed for " + targetPath + " err=" + Marshal.GetLastWin32Error());
            }
        }
        catch
        {
            try { if (File.Exists(tmp)) File.Delete(tmp); } catch { }
            throw;
        }
    }

    static void WriteState(string stateFile, Dictionary<string, object> obj)
    {
        WriteFileAtomic(stateFile, GetJson().Serialize(obj));
    }

    static void WriteBootRendezvous(string bootFile, int agentPort, int controlPort, string token, string workspaceDir, string computerId)
    {
        var boot = new Dictionary<string, object>
        {
            { "computerId", computerId ?? "default" },
            { "agentPort", agentPort },
            { "controlPort", controlPort },
            { "token", token },
            { "nonce", Guid.NewGuid().ToString("N") },
            { "workspaceDir", workspaceDir ?? "" },
            { "updatedAtUtc", DateTime.UtcNow.ToString("o") }
        };
        WriteFileAtomic(bootFile, GetJson().Serialize(boot));
    }

    static Button MakeBarButton(string text, Color backColor)
    {
        var btn = new Button
        {
            Text = text,
            AutoSize = true,
            MinimumSize = new Size(92, 28),
            Height = 28,
            FlatStyle = FlatStyle.Flat,
            BackColor = backColor,
            ForeColor = Color.White,
            Font = new Font("Segoe UI", 8.5f, FontStyle.Bold),
            Margin = new Padding(6, 7, 0, 7),
            Cursor = Cursors.Hand
        };
        btn.FlatAppearance.BorderSize = 0;
        return btn;
    }

    [STAThread]
    static void Main(string[] args)
    {
        if (args.Length < 1) return;
        string cfgRaw = args[0] == "--stdin"
            ? Console.In.ReadToEnd()
            : File.ReadAllText(args[0], Encoding.UTF8);
        var cfg = GetJson().Deserialize<Dictionary<string, object>>(cfgRaw);

        string user = Convert.ToString(cfg["user"]);
        string pass = Convert.ToString(cfg["password"]);
        int width = Convert.ToInt32(cfg["width"]);
        int height = Convert.ToInt32(cfg["height"]);
        int agentPort = Convert.ToInt32(cfg["agentPort"]);
        int controlPort = Convert.ToInt32(cfg["controlPort"]);
        string token = Convert.ToString(cfg["token"]);
        string stateFile = Convert.ToString(cfg["stateFile"]);
        string binDir = Convert.ToString(cfg["binDir"]);
        string launchMode = cfg.ContainsKey("launchMode") ? Convert.ToString(cfg["launchMode"]) : "auto";
        string bootFile = cfg.ContainsKey("bootFile") ? Convert.ToString(cfg["bootFile"]) : "";
        string workspaceDir = cfg.ContainsKey("workspaceDir") ? Convert.ToString(cfg["workspaceDir"]) : "";
        string computerId = cfg.ContainsKey("computerId") ? Convert.ToString(cfg["computerId"]) : "default";
        bool logoffOnExit = !cfg.ContainsKey("logoffOnExit") || Convert.ToBoolean(cfg["logoffOnExit"]);

        var shared = new HostSharedState
        {
            AgentPort = agentPort,
            Token = token,
            LogoffOnExit = logoffOnExit
        };

        bool en;
        if (!WTSIsChildSessionsEnabled(out en) || !en) WTSEnableChildSessions(true);

        // Bind control listener BEFORE writing bootFile / stateFile to eliminate controlPort TOCTOU races!
        TcpListener ctrlListener;
        try
        {
            ctrlListener = new TcpListener(IPAddress.Loopback, controlPort);
            ctrlListener.Start();
        }
        catch (SocketException)
        {
            ctrlListener = new TcpListener(IPAddress.Loopback, 0);
            ctrlListener.Start();
            controlPort = ((IPEndPoint)ctrlListener.LocalEndpoint).Port;
        }

        // In zero-SYSTEM auto mode, write rendezvous file (NO password!) BEFORE connecting RDP
        if (launchMode == "auto" && !string.IsNullOrEmpty(bootFile))
        {
            WriteBootRendezvous(bootFile, shared.AgentPort, controlPort, shared.Token, workspaceDir, computerId);
        }

        // Check whether a warm disconnected session already exists for this user
        bool hadExistingSession = FindSessionIdForUser(user, false) != 0xFFFFFFFF;

        var form = new AgyPreviewForm
        {
            Text = "AGY 虚拟桌面 — Live Preview",
            FormBorderStyle = FormBorderStyle.None,
            ShowInTaskbar = false,
            StartPosition = FormStartPosition.Manual,
            Location = new Point(0, 0),
            Size = new Size(width, height),
            Opacity = 0.01,
            BackColor = Color.FromArgb(18, 22, 30)
        };

        // Top floating control bar (hidden in background mode, docked top in preview mode)
        var toolbar = new Panel
        {
            Dock = DockStyle.Top,
            Height = 42,
            BackColor = Color.FromArgb(24, 28, 36),
            Visible = false,
            Padding = new Padding(10, 0, 10, 0)
        };
        var statusLabel = new Label
        {
            Text = "● AGY 运行中 (只读观摩)",
            ForeColor = Color.FromArgb(46, 204, 113),
            Font = new Font("Segoe UI", 9.5f, FontStyle.Bold),
            AutoSize = true,
            Location = new Point(12, 12)
        };
        var btnFlow = new FlowLayoutPanel
        {
            Dock = DockStyle.Right,
            FlowDirection = FlowDirection.LeftToRight,
            WrapContents = false,
            AutoSize = true,
            BackColor = Color.Transparent
        };
        var btnPause = MakeBarButton("暂停 AGY", Color.FromArgb(217, 119, 6));
        var btnTakeControl = MakeBarButton("人工接管", Color.FromArgb(37, 99, 235));
        var btnHide = MakeBarButton("后台隐藏", Color.FromArgb(71, 85, 105));
        btnFlow.Controls.Add(btnPause);
        btnFlow.Controls.Add(btnTakeControl);
        btnFlow.Controls.Add(btnHide);
        toolbar.Controls.Add(statusLabel);
        toolbar.Controls.Add(btnFlow);

        var ax = new RdpAxHost("A0C63C30-F08D-4AB4-907C-34905D770C7D") { Dock = DockStyle.Fill };
        form.Controls.Add(ax);
        form.Controls.Add(toolbar);
        form.CreateControl();
        form.Show();

        object ocx = ax.Ocx;
        var sink = new HostRdpSink();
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
        rdp.ColorDepth = 32;

        dynamic adv = rdp.AdvancedSettings9;
        adv.EnableCredSspSupport = true;
        adv.AuthenticationLevel = 0;
        adv.RedirectClipboard = false;
        adv.SmartSizing = true;

        var ext = (IMsRdpExtendedSettings)ocx;
        object vTrue = true;
        object vFalse = false;
        ext.set_Property("ConnectToChildSession", ref vTrue);
        ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);

        uint childSid = 0xFFFFFFFF;

        Action refreshBarUi = () =>
        {
            if (shared.Interactive)
            {
                statusLabel.Text = "● 人工接管中 (Take Control)";
                statusLabel.ForeColor = Color.FromArgb(96, 165, 250);
                btnTakeControl.Text = "交回 AGY";
                btnTakeControl.BackColor = Color.FromArgb(22, 163, 74);
                btnPause.Text = "已暂停";
                btnPause.Enabled = false;
            }
            else if (shared.AgentPaused)
            {
                statusLabel.Text = "● AGY 已暂停";
                statusLabel.ForeColor = Color.FromArgb(251, 191, 36);
                btnTakeControl.Text = "人工接管";
                btnTakeControl.BackColor = Color.FromArgb(37, 99, 235);
                btnPause.Text = "继续 AGY";
                btnPause.Enabled = true;
            }
            else
            {
                statusLabel.Text = "● AGY 运行中 (只读观摩)";
                statusLabel.ForeColor = Color.FromArgb(46, 204, 113);
                btnTakeControl.Text = "人工接管";
                btnTakeControl.BackColor = Color.FromArgb(37, 99, 235);
                btnPause.Text = "暂停 AGY";
                btnPause.Enabled = true;
            }
        };

        Action<bool, bool, int, int, bool> applyPreviewState = (vis, inter, pw, ph, syncAgent) =>
        {
            bool wasInteractive = shared.Interactive;
            shared.PreviewVisible = vis;
            shared.Interactive = vis && inter;
            if (vis)
            {
                form.PreviewMode = true;
                form.AllowActivate = true;
                toolbar.Visible = true;
                form.FormBorderStyle = FormBorderStyle.Sizable;
                form.ShowInTaskbar = true;
                form.Size = new Size(pw, ph + toolbar.Height);
                if (form.Location.X == 0 && form.Location.Y == 0)
                    form.Location = new Point(80, 60);
                form.Opacity = 1.0;
                form.TopMost = true;
                // Read GWL_EXSTYLE AFTER FormBorderStyle/ShowInTaskbar have finished any RecreateHandle().
                int ex = GetWindowLong(form.Handle, GWL_EXSTYLE);
                SetWindowLong(form.Handle, GWL_EXSTYLE, ex & ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW));
                SetWindowPos(form.Handle, IntPtr.Zero, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED);

                if (shared.Interactive)
                {
                    if (syncAgent && !shared.AgentPaused)
                    {
                        if (SendAgentCommand(shared.AgentPort, shared.Token, "pause")) shared.AgentPaused = true;
                    }
                    ext.set_Property("IgnoreClientSideMouseInput", ref vFalse);
                    ax.Focus();
                }
                else
                {
                    ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);
                    if (syncAgent && shared.AgentPaused)
                    {
                        if (SendAgentCommand(shared.AgentPort, shared.Token, "resume")) shared.AgentPaused = false;
                    }
                }
                refreshBarUi();
            }
            else
            {
                // Returning to background always releases human Take Control cleanly
                if (wasInteractive && syncAgent && shared.AgentPaused)
                {
                    if (SendAgentCommand(shared.AgentPort, shared.Token, "resume")) shared.AgentPaused = false;
                }
                shared.Interactive = false;
                form.PreviewMode = false;
                form.AllowActivate = false;
                toolbar.Visible = false;
                form.TopMost = false;
                form.ShowInTaskbar = false;
                form.FormBorderStyle = FormBorderStyle.None;
                form.Location = new Point(0, 0);
                form.Size = new Size(width, height);
                form.Opacity = 0.01;
                // Read GWL_EXSTYLE AFTER FormBorderStyle/ShowInTaskbar have finished any RecreateHandle().
                int ex = GetWindowLong(form.Handle, GWL_EXSTYLE);
                SetWindowLong(form.Handle, GWL_EXSTYLE, ex | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW);
                SetWindowPos(form.Handle, IntPtr.Zero, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED);
                ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);
            }
        };

        btnPause.Click += (s, e) =>
        {
            if (shared.AgentPaused)
            {
                if (SendAgentCommand(shared.AgentPort, shared.Token, "resume")) shared.AgentPaused = false;
            }
            else
            {
                if (SendAgentCommand(shared.AgentPort, shared.Token, "pause")) shared.AgentPaused = true;
            }
            refreshBarUi();
        };

        btnTakeControl.Click += (s, e) =>
        {
            bool nextInter = !shared.Interactive;
            applyPreviewState(true, nextInter, form.Width, Math.Max(300, form.Height - toolbar.Height), true);
        };

        btnHide.Click += (s, e) => applyPreviewState(false, false, form.Width, form.Height, true);
        form.HideRequested += () => applyPreviewState(false, false, form.Width, form.Height, true);

        rdp.Connect();

        // Wait up to 45s for either LoginComplete (fresh login) OR Connected + Active session (fast warm reconnect!)
        var sw = Stopwatch.StartNew();
        bool reconnected = false;
        while (sw.ElapsedMilliseconds < 45000 && !sink.Disconnected)
        {
            Application.DoEvents();
            Thread.Sleep(50);
            if (sink.LoginComplete)
            {
                childSid = FindSessionIdForUser(user, false);
                if (childSid != 0xFFFFFFFF) break;
            }
            else if (sink.Connected && hadExistingSession)
            {
                childSid = FindSessionIdForUser(user, true);
                if (childSid != 0xFFFFFFFF) { reconnected = true; break; }
            }
        }

        if (childSid == 0xFFFFFFFF)
        {
            try { ctrlListener.Stop(); } catch { }
            WriteState(stateFile, new Dictionary<string, object>
            {
                { "status", "error" },
                { "error", "Failed to login Child Session. disconnected=" + sink.Disconnected + " reason=" + sink.DiscReason }
            });
            Environment.Exit(1);
        }

        string launchInfo = "auto_atlogon_zero_system";
        if (launchMode == "legacy")
        {
            string launchLog = stateFile + ".launcher.log";
            Thread.Sleep(2500);
            SpawnAgentLegacy(childSid, binDir, shared.AgentPort, shared.Token, launchLog);
            launchInfo = File.Exists(launchLog) ? File.ReadAllText(launchLog) : "no launcher log";
        }

        var ctrlThread = new Thread(() =>
        {
            var json = GetJson();
            while (!shared.StopRequested)
            {
                TcpClient c;
                try { c = ctrlListener.AcceptTcpClient(); }
                catch (SocketException) { if (shared.StopRequested) break; continue; }
                catch (ObjectDisposedException) { break; }

                try
                {
                    using (c)
                    {
                        c.NoDelay = true;
                        c.ReceiveTimeout = 10000;
                        c.SendTimeout = 10000;
                        using (var s = c.GetStream())
                        using (var r = new StreamReader(s, Encoding.UTF8))
                        using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                        {
                            string line = r.ReadLine();
                            if (string.IsNullOrWhiteSpace(line)) continue;
                            var resp = new Dictionary<string, object>();
                            try
                            {
                                var req = json.Deserialize<Dictionary<string, object>>(line);
                                if (req == null || Convert.ToString(req["token"]) != shared.Token)
                                    throw new UnauthorizedAccessException("bad token");
                                string m = Convert.ToString(req["method"]);
                                var p = req.ContainsKey("params") && req["params"] is Dictionary<string, object>
                                    ? (Dictionary<string, object>)req["params"]
                                    : new Dictionary<string, object>();
                                if (m == "status")
                                {
                                    resp["ok"] = true;
                                    resp["result"] = new Dictionary<string, object>
                                    {
                                        { "sessionId", (int)childSid },
                                        { "connected", !sink.Disconnected },
                                        { "reconnected", reconnected },
                                        { "previewVisible", shared.PreviewVisible },
                                        { "interactive", shared.Interactive },
                                        { "agentPaused", shared.AgentPaused }
                                    };
                                }
                                else if (m == "preview")
                                {
                                    bool vis = p.ContainsKey("visible") && Convert.ToBoolean(p["visible"]);
                                    bool inter = p.ContainsKey("interactive") && Convert.ToBoolean(p["interactive"]);
                                    int pw = p.ContainsKey("width") ? Convert.ToInt32(p["width"]) : 960;
                                    int ph = p.ContainsKey("height") ? Convert.ToInt32(p["height"]) : 600;
                                    bool syncAgent = !p.ContainsKey("syncAgent") || Convert.ToBoolean(p["syncAgent"]);
                                    form.Invoke((Action)(() => applyPreviewState(vis, inter, pw, ph, syncAgent)));
                                    resp["ok"] = true;
                                    resp["result"] = new Dictionary<string, object>
                                    {
                                        { "previewVisible", shared.PreviewVisible },
                                        { "interactive", shared.Interactive },
                                        { "agentPaused", shared.AgentPaused }
                                    };
                                }
                                else if (m == "updateAgent")
                                {
                                    int newPort = p.ContainsKey("agentPort") ? Convert.ToInt32(p["agentPort"]) : shared.AgentPort;
                                    string newTok = p.ContainsKey("token") ? Convert.ToString(p["token"]) : shared.Token;
                                    string newWs = p.ContainsKey("workspaceDir") ? Convert.ToString(p["workspaceDir"]) : workspaceDir;
                                    shared.AgentPort = newPort;
                                    shared.Token = newTok;
                                    workspaceDir = newWs;
                                    if (launchMode == "auto" && !string.IsNullOrEmpty(bootFile))
                                        WriteBootRendezvous(bootFile, newPort, controlPort, newTok, workspaceDir, computerId);
                                    resp["ok"] = true;
                                    resp["result"] = new Dictionary<string, object> { { "agentPort", newPort } };
                                }
                                else if (m == "stop")
                                {
                                    if (p.ContainsKey("logoff")) shared.LogoffOnExit = Convert.ToBoolean(p["logoff"]);
                                    resp["ok"] = true;
                                    resp["result"] = new Dictionary<string, object> { { "stopping", true }, { "logoff", shared.LogoffOnExit } };
                                    // Flush ACK before signaling STA exit so caller reliably receives the reply.
                                    w.WriteLine(json.Serialize(resp));
                                    shared.StopRequested = true;
                                    continue;
                                }
                                else throw new NotSupportedException("Unknown control method: " + m);
                            }
                            catch (Exception ex) { resp["ok"] = false; resp["error"] = ex.Message; }
                            w.WriteLine(json.Serialize(resp));
                        }
                    }
                }
                catch (IOException) { }
                catch (SocketException) { }
                catch (ObjectDisposedException) { }
            }
            try { ctrlListener.Stop(); } catch { }
        });
        ctrlThread.IsBackground = true;
        ctrlThread.Start();

        WriteState(stateFile, new Dictionary<string, object>
        {
            { "status", "ready" },
            { "sessionId", (int)childSid },
            { "hostPid", Process.GetCurrentProcess().Id },
            { "agentPort", shared.AgentPort },
            { "controlPort", controlPort },
            { "launchMode", launchMode },
            { "reconnected", reconnected },
            { "launcher", launchInfo }
        });

        while (!shared.StopRequested && !sink.Disconnected)
        {
            Application.DoEvents();
            Thread.Sleep(50);
        }

        shared.StopRequested = true;
        // Hard 5s teardown watchdog: never let rdp.Disconnect(), WTSLogoffSession, or AxHost form.Close() wedge exit.
        var exitWatchdog = new Thread(() =>
        {
            Thread.Sleep(5000);
            Environment.Exit(0);
        });
        exitWatchdog.IsBackground = true;
        exitWatchdog.Start();

        try { ctrlListener.Stop(); } catch { }
        try { if ((short)rdp.Connected != 0) rdp.Disconnect(); } catch { }
        var discSw = Stopwatch.StartNew();
        while (!sink.Disconnected && discSw.ElapsedMilliseconds < 2000)
        {
            Application.DoEvents();
            Thread.Sleep(50);
        }
        if (shared.LogoffOnExit && childSid != 0xFFFFFFFF && childSid > 1)
        {
            WTSLogoffSession(IntPtr.Zero, childSid, false);
            Thread.Sleep(200);
        }
        form.AllowRealClose = true;
        form.Close();
        Environment.Exit(0);
    }
}
