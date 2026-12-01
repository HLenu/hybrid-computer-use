using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

// Host-side controller for ChildSessionBackend (v0.4.0 — AV-Hardened + Quiesced Take Control + Split Control Token).
// Runs on Host WinSta0\Default:
//   - Background mode (default): invisible click-through window (Opacity=0.01, WS_EX_NOACTIVATE|WS_EX_TRANSPARENT) — zero focus steal.
//   - Preview mode: sleek top control bar with live status pill + Pause/Resume + Take Control/Return to AGY + Hide to Background.
//   - Quiesced Take Control: acquires an agent takeover lease and waits for active GUI inputs to drain BEFORE enabling human mouse/keyboard input.
//   - Zero-SYSTEM launch: writes ACL-hardened session_boot.json (no password, no host control token!) and accepts nonce-bound agentReady port registration.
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
    public readonly object TransitionLock = new object();
    public readonly object BootLock = new object();
    public volatile bool PreviewVisible = false;
    public volatile bool Interactive = false;
    public volatile bool AgentPaused = false;
    public volatile bool ManualPaused = false;
    public volatile bool TransitionInProgress = false;
    public volatile bool StopRequested = false;
    public volatile bool LogoffOnExit = true;
    public volatile bool AgentReady = false;
    public volatile bool Reconnected = false;
    public volatile int ChildSessionId = -1;
    public volatile int AgentPort = 0;
    public volatile string AgentToken = "";
    public volatile string ControlToken = "";
    public volatile string PendingBootNonce = "";
    public volatile string AcceptedBootNonce = "";
    public volatile int AcceptedAgentPort = 0;
    public volatile string TakeoverLeaseId = "";
    public volatile string LastUiError = "";
    public long LastHumanActivityUtcTicks = 0;
    public long TransitionSeq = 0;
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
    const int ERROR_SHARING_VIOLATION = 32;
    const int MAX_RPC_LINE_CHARS = 1024 * 1024; // 1 MB cap for host control RPC
    const int MAX_CONCURRENT_CONNS = 32;
    const int AUTH_FIRST_FRAME_MS = 5000;
    const int IDLE_KEEPALIVE_MS = 30000;
    const int MAX_FRAME_DEADLINE_MS = 15000;
    static int _activeControlConns = 0;

    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSIsChildSessionsEnabled(out bool enabled);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnableChildSessions(bool enable);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSLogoffSession(IntPtr hServer, uint SessionId, bool bWait);
    [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSGetChildSessionId(out uint sessionId);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr pMemory);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool WTSQuerySessionInformation(IntPtr hServer, uint SessionId, int InfoClass, out IntPtr ppBuffer, out uint pBytesReturned);
    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("user32.dll", SetLastError = true)] static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool MoveFileEx(string lpExistingFileName, string lpNewFileName, uint dwFlags);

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

    static bool FixedTimeEquals(string a, string b)
    {
        if (a == null || b == null) return false;
        int diff = a.Length ^ b.Length;
        int len = Math.Min(a.Length, b.Length);
        for (int i = 0; i < len; i++) diff |= a[i] ^ b[i];
        return diff == 0;
    }

    static string ReadBoundedLine(TcpClient client, StreamReader reader, int maxChars, int idleTimeoutMs, int frameDeadlineMs)
    {
        client.ReceiveTimeout = idleTimeoutMs;
        int ch = reader.Read();
        if (ch == -1) return null;
        if (ch == '\n') return "";

        var sw = Stopwatch.StartNew();
        var sb = new StringBuilder(256);
        int wireChars = 1;
        if (wireChars > maxChars) throw new InvalidOperationException("Control RPC line exceeded max length.");
        if (ch != '\r') sb.Append((char)ch);

        try
        {
            while (true)
            {
                int remMs = frameDeadlineMs - (int)sw.ElapsedMilliseconds;
                if (remMs <= 0) throw new TimeoutException("Control RPC frame exceeded deadline.");
                client.ReceiveTimeout = remMs;
                ch = reader.Read();
                if (ch == -1) break;
                if (ch == '\n') break;
                wireChars++;
                if (wireChars > maxChars) throw new InvalidOperationException("Control RPC line exceeded max length.");
                if (ch != '\r') sb.Append((char)ch);
            }
        }
        finally
        {
            try { client.ReceiveTimeout = idleTimeoutMs; } catch { }
        }
        return sb.ToString();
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

    static string QuerySessionString(uint sessionId, int infoClass)
    {
        IntPtr buffer;
        uint length;
        if (!WTSQuerySessionInformation(IntPtr.Zero, sessionId, infoClass, out buffer, out length))
            return "";
        try { return Marshal.PtrToStringUni(buffer) ?? ""; }
        finally { WTSFreeMemory(buffer); }
    }

    static uint FindChildSessionForUser(string user)
    {
        uint sessionId;
        if (!WTSGetChildSessionId(out sessionId) || sessionId == 0 || sessionId == uint.MaxValue)
            return uint.MaxValue;
        using (var process = Process.GetCurrentProcess())
            if (sessionId == (uint)process.SessionId) return uint.MaxValue;

        if (string.Equals(QuerySessionString(sessionId, 5), user, StringComparison.OrdinalIgnoreCase)
            && string.Equals(QuerySessionString(sessionId, 7), Environment.MachineName, StringComparison.OrdinalIgnoreCase))
            return sessionId;
        return uint.MaxValue;
    }

    static string ControlProof(string token, int port, string nonce)
    {
        string message = "agy-control-v1|" + port.ToString(CultureInfo.InvariantCulture) + "|" + nonce;
        using (var hmac = new HMACSHA256(Encoding.UTF8.GetBytes(token)))
            return BitConverter.ToString(hmac.ComputeHash(Encoding.ASCII.GetBytes(message))).Replace("-", "").ToLowerInvariant();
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

    static Dictionary<string, object> SendAgentRpc(
        int port,
        string token,
        string method,
        Dictionary<string, object> paramDict,
        int timeoutMs,
        out string errorMessage)
    {
        errorMessage = null;
        if (port <= 0 || string.IsNullOrEmpty(token))
        {
            errorMessage = "Agent endpoint is not ready yet (port=" + port + ").";
            return null;
        }
        try
        {
            using (var c = new TcpClient())
            {
                var ar = c.BeginConnect(IPAddress.Loopback, port, null, null);
                int connectWait = Math.Min(1500, Math.Max(300, timeoutMs));
                if (!ar.AsyncWaitHandle.WaitOne(connectWait))
                {
                    errorMessage = "Timed out connecting to agent on port " + port;
                    return null;
                }
                c.EndConnect(ar);
                c.NoDelay = true;
                c.ReceiveTimeout = Math.Max(500, timeoutMs);
                c.SendTimeout = Math.Min(2000, Math.Max(500, timeoutMs));
                using (var s = c.GetStream())
                using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                using (var r = new StreamReader(s, Encoding.UTF8))
                {
                    var req = new Dictionary<string, object>
                    {
                        { "token", token },
                        { "method", method },
                        { "params", paramDict ?? new Dictionary<string, object>() }
                    };
                    w.WriteLine(GetJson().Serialize(req));
                    int respTimeout = Math.Max(500, timeoutMs);
                    string line = ReadBoundedLine(c, r, MAX_RPC_LINE_CHARS, respTimeout, respTimeout);
                    if (string.IsNullOrWhiteSpace(line))
                    {
                        errorMessage = "Empty response from agent for method '" + method + "'";
                        return null;
                    }
                    var resp = GetJson().Deserialize<Dictionary<string, object>>(line);
                    if (resp == null || !resp.ContainsKey("ok") || !Convert.ToBoolean(resp["ok"]))
                    {
                        errorMessage = resp != null && resp.ContainsKey("error")
                            ? Convert.ToString(resp["error"])
                            : "Agent rejected '" + method + "'";
                        return null;
                    }
                    return resp.ContainsKey("result") && resp["result"] is Dictionary<string, object>
                        ? (Dictionary<string, object>)resp["result"]
                        : new Dictionary<string, object>();
                }
            }
        }
        catch (Exception ex)
        {
            errorMessage = ex.Message;
            return null;
        }
    }

    static FileSecurity BuildBootFileSecurity(string agentUser)
    {
        var fs = new FileSecurity();
        fs.SetAccessRuleProtection(true, false);
        fs.AddAccessRule(new FileSystemAccessRule(
            new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
            FileSystemRights.FullControl, AccessControlType.Allow));
        fs.AddAccessRule(new FileSystemAccessRule(
            new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null),
            FileSystemRights.FullControl, AccessControlType.Allow));
        using (var id = WindowsIdentity.GetCurrent())
        {
            if (id != null && id.User != null)
            {
                fs.AddAccessRule(new FileSystemAccessRule(
                    id.User, FileSystemRights.FullControl, AccessControlType.Allow));
            }
        }
        if (!string.IsNullOrEmpty(agentUser))
        {
            try
            {
                string account = agentUser.Contains("\\") ? agentUser : (Environment.MachineName + "\\" + agentUser);
                fs.AddAccessRule(new FileSystemAccessRule(
                    account, FileSystemRights.Read, AccessControlType.Allow));
            }
            catch { }
        }
        return fs;
    }

    static void WriteFileAtomic(string targetPath, string content, FileSecurity explicitAcl = null)
    {
        string dir = Path.GetDirectoryName(targetPath);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
        string tmp = targetPath + "." + Process.GetCurrentProcess().Id + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            byte[] bytes = new UTF8Encoding(false).GetBytes(content);
            if (explicitAcl != null)
            {
                using (var fs = new FileStream(
                    tmp,
                    FileMode.CreateNew,
                    FileSystemRights.Read | FileSystemRights.Write | FileSystemRights.Delete | FileSystemRights.ChangePermissions | FileSystemRights.ReadPermissions,
                    FileShare.None,
                    4096,
                    FileOptions.None,
                    explicitAcl))
                {
                    fs.Write(bytes, 0, bytes.Length);
                    fs.Flush(true);
                }
            }
            else
            {
                using (var fs = new FileStream(tmp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    fs.Write(bytes, 0, bytes.Length);
                    fs.Flush(true);
                }
            }

            int lastErr = 0;
            for (int attempt = 0; attempt < 6; attempt++)
            {
                if (MoveFileEx(tmp, targetPath, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
                    return;
                lastErr = Marshal.GetLastWin32Error();
                if (lastErr != ERROR_SHARING_VIOLATION) break;
                Thread.Sleep(50);
            }
            throw new IOException("MoveFileEx failed for " + targetPath + " err=" + lastErr);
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

    static string WriteBootRendezvous(
        string bootFile,
        int agentPort,
        int controlPort,
        string agentToken,
        string workspaceDir,
        string computerId,
        string agentUser)
    {
        string nonce = Guid.NewGuid().ToString("N");
        var boot = new Dictionary<string, object>
        {
            { "computerId", computerId ?? "default" },
            { "agentPort", agentPort },
            { "controlPort", controlPort },
            { "token", agentToken },
            { "nonce", nonce },
            { "workspaceDir", workspaceDir ?? "" },
            { "updatedAtUtc", DateTime.UtcNow.ToString("o") }
        };
        FileSecurity acl = null;
        try { acl = BuildBootFileSecurity(agentUser); } catch { acl = null; }
        WriteFileAtomic(bootFile, GetJson().Serialize(boot), acl);
        return nonce;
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
        string agentToken = Convert.ToString(cfg["token"]);
        string controlToken = cfg.ContainsKey("controlToken") && cfg["controlToken"] != null && !string.IsNullOrEmpty(Convert.ToString(cfg["controlToken"]))
            ? Convert.ToString(cfg["controlToken"])
            : "";
        if (string.IsNullOrEmpty(agentToken) || string.IsNullOrEmpty(controlToken) || FixedTimeEquals(agentToken, controlToken))
            throw new ArgumentException("Distinct agent and host control tokens are required.");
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
            AgentToken = agentToken,
            ControlToken = controlToken,
            LogoffOnExit = logoffOnExit,
            AgentReady = (launchMode != "auto" && agentPort > 0)
        };

        bool en;
        if (!WTSIsChildSessionsEnabled(out en) || !en) WTSEnableChildSessions(true);

        // Bind control listener exclusively BEFORE writing bootFile / stateFile to eliminate controlPort TOCTOU races.
        TcpListener ctrlListener;
        try
        {
            ctrlListener = new TcpListener(IPAddress.Loopback, controlPort > 0 ? controlPort : 0);
            ctrlListener.Server.ExclusiveAddressUse = true;
            ctrlListener.Start();
        }
        catch (SocketException)
        {
            ctrlListener = new TcpListener(IPAddress.Loopback, 0);
            ctrlListener.Server.ExclusiveAddressUse = true;
            ctrlListener.Start();
        }
        controlPort = ((IPEndPoint)ctrlListener.LocalEndpoint).Port;

        // Check whether a warm disconnected session already exists for this user
        bool hadExistingSession = FindChildSessionForUser(user) != 0xFFFFFFFF;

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

        Action refreshBarUi = () =>
        {
            if (form.IsDisposed) return;
            if (!string.IsNullOrEmpty(shared.LastUiError))
            {
                statusLabel.Text = "● " + shared.LastUiError;
                statusLabel.ForeColor = Color.FromArgb(248, 113, 113);
            }
            else if (shared.Interactive)
            {
                statusLabel.Text = "● 人工接管中 (Take Control)";
                statusLabel.ForeColor = Color.FromArgb(96, 165, 250);
            }
            else if (shared.AgentPaused)
            {
                statusLabel.Text = "● AGY 已暂停";
                statusLabel.ForeColor = Color.FromArgb(251, 191, 36);
            }
            else
            {
                statusLabel.Text = "● AGY 运行中 (只读观摩)";
                statusLabel.ForeColor = Color.FromArgb(46, 204, 113);
            }

            if (shared.Interactive)
            {
                btnTakeControl.Text = "交回 AGY";
                btnTakeControl.BackColor = Color.FromArgb(22, 163, 74);
                btnPause.Text = "已暂停";
                btnPause.Enabled = false;
            }
            else if (shared.AgentPaused)
            {
                btnTakeControl.Text = "人工接管";
                btnTakeControl.BackColor = Color.FromArgb(37, 99, 235);
                btnPause.Text = "继续 AGY";
                btnPause.Enabled = true;
            }
            else
            {
                btnTakeControl.Text = "人工接管";
                btnTakeControl.BackColor = Color.FromArgb(37, 99, 235);
                btnPause.Text = "暂停 AGY";
                btnPause.Enabled = true;
            }
        };

        // STA-only fast UI/COM commit helper (zero blocking socket I/O on STA thread!)
        Action<bool, bool, int, int> commitPreviewUiOnSta = (vis, inter, pw, ph) =>
        {
            if (form.IsDisposed) return;
            shared.PreviewVisible = vis;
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
                int ex = GetWindowLong(form.Handle, GWL_EXSTYLE);
                SetWindowLong(form.Handle, GWL_EXSTYLE, ex & ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW));
                SetWindowPos(form.Handle, IntPtr.Zero, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED);

                if (inter)
                {
                    ext.set_Property("IgnoreClientSideMouseInput", ref vFalse);
                    shared.Interactive = true;
                    Interlocked.Exchange(ref shared.LastHumanActivityUtcTicks, DateTime.UtcNow.Ticks);
                    ax.Focus();
                }
                else
                {
                    ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);
                    if (shared.Interactive)
                        Interlocked.Exchange(ref shared.LastHumanActivityUtcTicks, DateTime.UtcNow.Ticks);
                    shared.Interactive = false;
                }
                refreshBarUi();
            }
            else
            {
                ext.set_Property("IgnoreClientSideMouseInput", ref vTrue);
                if (shared.Interactive)
                    Interlocked.Exchange(ref shared.LastHumanActivityUtcTicks, DateTime.UtcNow.Ticks);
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
                int ex = GetWindowLong(form.Handle, GWL_EXSTYLE);
                SetWindowLong(form.Handle, GWL_EXSTYLE, ex | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW);
                SetWindowPos(form.Handle, IntPtr.Zero, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED);
            }
        };

        // Worker-thread transition coordinator: guarantees pause+quiesce BEFORE opening human input,
        // and blocks human input BEFORE resuming agent! Never runs blocking socket I/O on STA thread.
        Action<bool, bool, int, int, bool, bool> runPreviewTransition = (vis, inter, pw, ph, syncAgent, throwOnError) =>
        {
            lock (shared.TransitionLock)
            {
                shared.TransitionInProgress = true;
                long mySeq = Interlocked.Increment(ref shared.TransitionSeq);
                try
                {
                    bool wantInteractive = vis && inter;
                    bool wasInteractive = shared.Interactive;
                    string prevLease = shared.TakeoverLeaseId;
                    shared.LastUiError = "";

                    if (wantInteractive)
                    {
                        if (sink.Disconnected || shared.StopRequested)
                            throw new InvalidOperationException("Cannot enable Take Control: Child Session is disconnected.");
                        if (!syncAgent)
                            throw new InvalidOperationException("Interactive Take Control requires agent synchronization (syncAgent=true).");

                        string leaseToUse = !string.IsNullOrEmpty(prevLease) ? prevLease : Guid.NewGuid().ToString("N");
                        // Record pending lease BEFORE calling pause so any timeout/failure or subsequent hide tracks and releases it.
                        shared.TakeoverLeaseId = leaseToUse;
                        string err;
                        var pauseRes = SendAgentRpc(
                            shared.AgentPort,
                            shared.AgentToken,
                            "pause",
                            new Dictionary<string, object>
                            {
                                { "waitForIdleMs", 3000 },
                                { "takeoverLease", leaseToUse }
                            },
                            4500,
                            out err);
                        bool pausedOk = pauseRes != null && pauseRes.ContainsKey("paused") && Convert.ToBoolean(pauseRes["paused"]);
                        bool quiescedOk = pauseRes != null && (!pauseRes.ContainsKey("inputQuiesced") || Convert.ToBoolean(pauseRes["inputQuiesced"]));
                        if (!pausedOk || !quiescedOk)
                        {
                            string reason = !pausedOk
                                ? ("Agent pause failed: " + (err ?? "unknown error"))
                                : "Agent active GUI input did not quiesce before Take Control timeout.";
                            // Release the pending lease on the agent while keeping preview strictly read-only.
                            string relErr;
                            var relRes = SendAgentRpc(
                                shared.AgentPort,
                                shared.AgentToken,
                                "resume",
                                new Dictionary<string, object> { { "releaseTakeoverLease", leaseToUse } },
                                2000,
                                out relErr);
                            if (relRes != null)
                            {
                                shared.TakeoverLeaseId = "";
                                shared.AgentPaused = relRes.ContainsKey("paused") && Convert.ToBoolean(relRes["paused"]);
                            }
                            shared.LastUiError = "接管失败: " + reason;
                            // Still show read-only preview if requested, NEVER enable interactive!
                            form.Invoke((Action)(() => commitPreviewUiOnSta(vis, false, pw, ph)));
                            if (throwOnError) throw new InvalidOperationException(reason);
                            return;
                        }
                        shared.AgentPaused = true;
                        if (Interlocked.Read(ref shared.TransitionSeq) != mySeq || sink.Disconnected || shared.StopRequested)
                        {
                            string relErr;
                            var relRes = SendAgentRpc(
                                shared.AgentPort,
                                shared.AgentToken,
                                "resume",
                                new Dictionary<string, object> { { "releaseTakeoverLease", leaseToUse } },
                                2000,
                                out relErr);
                            if (relRes != null)
                            {
                                shared.TakeoverLeaseId = "";
                                shared.AgentPaused = relRes.ContainsKey("paused") && Convert.ToBoolean(relRes["paused"]);
                            }
                            return;
                        }
                        form.Invoke((Action)(() => commitPreviewUiOnSta(true, true, pw, ph)));
                    }
                    else
                    {
                        // FIRST disable human mouse input on STA before releasing takeover lease / resuming agent!
                        form.Invoke((Action)(() => commitPreviewUiOnSta(vis, false, pw, ph)));

                        if (syncAgent && (wasInteractive || !string.IsNullOrEmpty(prevLease) || (vis && shared.AgentPaused && !shared.ManualPaused)))
                        {
                            var resumeParams = new Dictionary<string, object>();
                            if (!string.IsNullOrEmpty(prevLease))
                                resumeParams["releaseTakeoverLease"] = prevLease;
                            string err;
                            var resRes = SendAgentRpc(shared.AgentPort, shared.AgentToken, "resume", resumeParams, 2500, out err);
                            if (resRes != null)
                            {
                                shared.TakeoverLeaseId = "";
                                shared.AgentPaused = resRes.ContainsKey("paused") && Convert.ToBoolean(resRes["paused"]);
                            }
                            else
                            {
                                // Keep lease cleared locally only if release succeeded; surface status cleanly.
                                shared.LastUiError = "恢复代理失败: " + (err ?? "unknown error");
                            }
                            if (vis) form.Invoke((Action)(() => refreshBarUi()));
                        }
                    }
                }
                finally
                {
                    shared.TransitionInProgress = false;
                }
            }
        };

        btnPause.Click += (s, e) =>
        {
            ThreadPool.QueueUserWorkItem(_ =>
            {
                lock (shared.TransitionLock)
                {
                    if (shared.Interactive) return;
                    shared.LastUiError = "";
                    string err;
                    if (shared.AgentPaused)
                    {
                        var r = SendAgentRpc(shared.AgentPort, shared.AgentToken, "resume", new Dictionary<string, object>(), 2500, out err);
                        if (r != null)
                        {
                            shared.ManualPaused = false;
                            shared.AgentPaused = r.ContainsKey("paused") && Convert.ToBoolean(r["paused"]);
                        }
                        else shared.LastUiError = "继续失败: " + (err ?? "error");
                    }
                    else
                    {
                        var r = SendAgentRpc(shared.AgentPort, shared.AgentToken, "pause", new Dictionary<string, object> { { "waitForIdleMs", 3000 } }, 4500, out err);
                        if (r != null && r.ContainsKey("paused") && Convert.ToBoolean(r["paused"]))
                        {
                            shared.ManualPaused = true;
                            shared.AgentPaused = true;
                        }
                        else shared.LastUiError = "暂停失败: " + (err ?? "error");
                    }
                    try { form.BeginInvoke((Action)(() => refreshBarUi())); } catch { }
                }
            });
        };

        btnTakeControl.Click += (s, e) =>
        {
            bool nextInter = !shared.Interactive;
            int pw = form.Width;
            int ph = Math.Max(300, form.Height - toolbar.Height);
            ThreadPool.QueueUserWorkItem(_ =>
            {
                try { runPreviewTransition(true, nextInter, pw, ph, true, false); } catch { }
            });
        };

        Action triggerHide = () =>
        {
            int pw = form.Width;
            int ph = form.Height;
            ThreadPool.QueueUserWorkItem(_ =>
            {
                try { runPreviewTransition(false, false, pw, ph, true, false); } catch { }
            });
        };
        btnHide.Click += (s, e) => triggerHide();
        form.HideRequested += () => triggerHide();

        // Start control listener thread BEFORE writing bootFile so agentReady registrations are accepted immediately!
        Action<TcpClient> handleControlClient = (c) =>
        {
            try
            {
                using (c)
                {
                    c.NoDelay = true;
                    c.ReceiveTimeout = AUTH_FIRST_FRAME_MS;
                    c.SendTimeout = 10000;
                    using (var s = c.GetStream())
                    using (var r = new StreamReader(s, Encoding.UTF8))
                    using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                    {
                        var json = GetJson();
                        bool authenticated = false;
                        bool challenged = false;
                        string line;
                        while (!shared.StopRequested && (line = ReadBoundedLine(c, r, MAX_RPC_LINE_CHARS, authenticated ? IDLE_KEEPALIVE_MS : AUTH_FIRST_FRAME_MS, MAX_FRAME_DEADLINE_MS)) != null)
                        {
                            if (string.IsNullOrWhiteSpace(line)) continue;
                            var resp = new Dictionary<string, object>();
                            bool closeAfterReply = false;
                            try
                            {
                                var req = json.Deserialize<Dictionary<string, object>>(line);
                                if (req == null) throw new ArgumentException("Empty JSON object.");
                                string reqTok = req.ContainsKey("token") ? Convert.ToString(req["token"]) : "";
                                string m = req.ContainsKey("method") ? Convert.ToString(req["method"]) : "";
                                var p = req.ContainsKey("params") && req["params"] is Dictionary<string, object>
                                    ? (Dictionary<string, object>)req["params"]
                                    : new Dictionary<string, object>();

                                if (m == "authenticate" && !challenged)
                                {
                                    string nonce = p.ContainsKey("nonce") ? p["nonce"] as string : null;
                                    if (nonce == null || nonce.Length != 64 ||
                                        Array.Exists(nonce.ToCharArray(), c0 => !((c0 >= '0' && c0 <= '9') || (c0 >= 'a' && c0 <= 'f'))))
                                        throw new UnauthorizedAccessException("Invalid control challenge.");
                                    challenged = true;
                                    resp["ok"] = true;
                                    resp["result"] = new Dictionary<string, object>
                                    {
                                        { "proof", ControlProof(shared.ControlToken, controlPort, nonce) }
                                    };
                                }
                                else if (m == "agentReady")
                                {
                                    // Least-privilege registration endpoint: accepts ONLY agentToken + exact pending nonce,
                                    // and atomically pins the first accepted port (allowing only identical retries).
                                    closeAfterReply = true;
                                    string nonce = p.ContainsKey("nonce") ? Convert.ToString(p["nonce"]) : "";
                                    int reportedPort = p.ContainsKey("agentPort") ? Convert.ToInt32(p["agentPort"]) : 0;
                                    if (reportedPort <= 0 || reportedPort > 65535)
                                        throw new ArgumentOutOfRangeException("agentPort");
                                    if (string.IsNullOrEmpty(nonce))
                                        throw new UnauthorizedAccessException("stale or invalid boot nonce");
                                    int reportedSession = p.ContainsKey("sessionId") ? Convert.ToInt32(p["sessionId"]) : -1;
                                    uint expectedSession = FindChildSessionForUser(user);
                                    if (reportedSession <= 0 || (uint)reportedSession != expectedSession)
                                        throw new UnauthorizedAccessException("unexpected Child Session");
                                    lock (shared.BootLock)
                                    {
                                        if (!FixedTimeEquals(reqTok, shared.AgentToken))
                                            throw new UnauthorizedAccessException("bad agent token");
                                        if (!string.IsNullOrEmpty(shared.PendingBootNonce) && FixedTimeEquals(nonce, shared.PendingBootNonce))
                                        {
                                            shared.AcceptedBootNonce = nonce;
                                            shared.AcceptedAgentPort = reportedPort;
                                            shared.PendingBootNonce = "";
                                            shared.AgentPort = reportedPort;
                                            shared.AgentReady = true;
                                        }
                                        else if (!string.IsNullOrEmpty(shared.AcceptedBootNonce) && FixedTimeEquals(nonce, shared.AcceptedBootNonce))
                                        {
                                            if (reportedPort != shared.AcceptedAgentPort)
                                                throw new UnauthorizedAccessException("boot nonce already bound to a different agentPort");
                                        }
                                        else
                                        {
                                            throw new UnauthorizedAccessException("stale or invalid boot nonce");
                                        }
                                    }
                                    authenticated = true;
                                    resp["ok"] = true;
                                    resp["result"] = new Dictionary<string, object>
                                    {
                                        { "agentPort", reportedPort },
                                        { "accepted", true }
                                    };
                                    closeAfterReply = true;
                                }
                                else
                                {
                                    // All host control commands require the host-only ControlToken!
                                    if (!challenged || !FixedTimeEquals(reqTok, shared.ControlToken))
                                    {
                                        closeAfterReply = !authenticated;
                                        throw new UnauthorizedAccessException("bad control token");
                                    }
                                    authenticated = true;

                                    if (m == "status")
                                    {
                                        long ticks = Interlocked.Read(ref shared.LastHumanActivityUtcTicks);
                                        double humanAgeSec = ticks > 0
                                            ? Math.Round(Math.Max(0.0, (DateTime.UtcNow - new DateTime(ticks, DateTimeKind.Utc)).TotalSeconds), 3)
                                            : -1.0;
                                        resp["ok"] = true;
                                        resp["result"] = new Dictionary<string, object>
                                        {
                                            { "sessionId", shared.ChildSessionId },
                                            { "connected", !sink.Disconnected },
                                            { "reconnected", shared.Reconnected },
                                            { "previewVisible", shared.PreviewVisible },
                                            { "interactive", shared.Interactive },
                                            { "agentPaused", shared.AgentPaused },
                                            { "manualPaused", shared.ManualPaused },
                                            { "transitionInProgress", shared.TransitionInProgress },
                                            { "agentPort", shared.AgentPort },
                                            { "agentReady", shared.AgentReady },
                                            { "lastHumanActivityAgeSec", humanAgeSec }
                                        };
                                    }
                                    else if (m == "preview")
                                    {
                                        bool vis = p.ContainsKey("visible") && Convert.ToBoolean(p["visible"]);
                                        bool inter = p.ContainsKey("interactive") && Convert.ToBoolean(p["interactive"]);
                                        int pw = p.ContainsKey("width") ? Convert.ToInt32(p["width"]) : 960;
                                        int ph = p.ContainsKey("height") ? Convert.ToInt32(p["height"]) : 600;
                                        bool syncAgent = !p.ContainsKey("syncAgent") || Convert.ToBoolean(p["syncAgent"]);
                                        runPreviewTransition(vis, inter, pw, ph, syncAgent, true);
                                        resp["ok"] = true;
                                        resp["result"] = new Dictionary<string, object>
                                        {
                                            { "previewVisible", shared.PreviewVisible },
                                            { "interactive", shared.Interactive },
                                            { "agentPaused", shared.AgentPaused },
                                            { "manualPaused", shared.ManualPaused }
                                        };
                                    }
                                    else if (m == "updateAgent")
                                    {
                                        int newPort = p.ContainsKey("agentPort") ? Convert.ToInt32(p["agentPort"]) : 0;
                                        string newTok = p.ContainsKey("token") ? Convert.ToString(p["token"]) : shared.AgentToken;
                                        if (string.IsNullOrEmpty(newTok) || FixedTimeEquals(newTok, shared.ControlToken))
                                            throw new ArgumentException("Agent token must differ from the host control token.");
                                        string newWs = p.ContainsKey("workspaceDir") ? Convert.ToString(p["workspaceDir"]) : workspaceDir;
                                        lock (shared.BootLock)
                                        {
                                            shared.AgentPort = newPort;
                                            shared.AgentToken = newTok;
                                            shared.AgentReady = false;
                                            shared.AcceptedBootNonce = "";
                                            shared.AcceptedAgentPort = 0;
                                            workspaceDir = newWs;
                                            if (launchMode == "auto" && !string.IsNullOrEmpty(bootFile))
                                                shared.PendingBootNonce = WriteBootRendezvous(bootFile, newPort, controlPort, newTok, workspaceDir, computerId, user);
                                        }
                                        resp["ok"] = true;
                                        resp["result"] = new Dictionary<string, object> { { "agentPort", newPort } };
                                    }
                                    else if (m == "stop")
                                    {
                                        bool ifNotTakeover = p.ContainsKey("ifNotTakeover") && Convert.ToBoolean(p["ifNotTakeover"]);
                                        bool aborted = false;
                                        string abortReason = "";
                                        lock (shared.TransitionLock)
                                        {
                                            if (ifNotTakeover && (shared.Interactive || !string.IsNullOrEmpty(shared.TakeoverLeaseId) || (shared.PreviewVisible && shared.AgentPaused)))
                                            {
                                                aborted = true;
                                                abortReason = (shared.Interactive || !string.IsNullOrEmpty(shared.TakeoverLeaseId))
                                                    ? "human_take_control"
                                                    : "preview_paused";
                                            }
                                            else
                                            {
                                                if (p.ContainsKey("logoff")) shared.LogoffOnExit = Convert.ToBoolean(p["logoff"]);
                                                shared.StopRequested = true;
                                            }
                                        }
                                        resp["ok"] = true;
                                        if (aborted)
                                        {
                                            resp["result"] = new Dictionary<string, object>
                                            {
                                                { "stopping", false },
                                                { "aborted", true },
                                                { "reason", abortReason }
                                            };
                                        }
                                        else
                                        {
                                            resp["result"] = new Dictionary<string, object> { { "stopping", true }, { "logoff", shared.LogoffOnExit } };
                                            w.WriteLine(json.Serialize(resp));
                                            break;
                                        }
                                    }
                                    else throw new NotSupportedException("Unknown control method: " + m);
                                }
                            }
                            catch (Exception ex) { resp["ok"] = false; resp["error"] = ex.Message; }
                            w.WriteLine(json.Serialize(resp));
                            if (closeAfterReply) break;
                        }
                    }
                }
            }
            catch (IOException) { }
            catch (SocketException) { }
            catch (ObjectDisposedException) { }
            catch (TimeoutException) { }
            catch { }
            finally
            {
                Interlocked.Decrement(ref _activeControlConns);
            }
        };

        var ctrlThread = new Thread(() =>
        {
            while (!shared.StopRequested)
            {
                TcpClient c;
                try { c = ctrlListener.AcceptTcpClient(); }
                catch (SocketException) { if (shared.StopRequested) break; continue; }
                catch (ObjectDisposedException) { break; }
                if (Interlocked.Increment(ref _activeControlConns) > MAX_CONCURRENT_CONNS)
                {
                    Interlocked.Decrement(ref _activeControlConns);
                    try { c.Close(); } catch { }
                    continue;
                }
                if (!ThreadPool.QueueUserWorkItem(_ => handleControlClient(c)))
                {
                    Interlocked.Decrement(ref _activeControlConns);
                    try { c.Close(); } catch { }
                }
            }
            try { ctrlListener.Stop(); } catch { }
        });
        ctrlThread.IsBackground = true;
        ctrlThread.Start();

        // In zero-SYSTEM auto mode, write ACL-protected rendezvous file (NO password, NO host control token!) BEFORE connecting RDP
        if (launchMode == "auto" && !string.IsNullOrEmpty(bootFile))
        {
            lock (shared.BootLock)
            {
                shared.AcceptedBootNonce = "";
                shared.AcceptedAgentPort = 0;
                shared.PendingBootNonce = WriteBootRendezvous(bootFile, shared.AgentPort, controlPort, shared.AgentToken, workspaceDir, computerId, user);
            }
        }

        rdp.Connect();

        // Wait up to 45s for either LoginComplete (fresh login) OR Connected + Active session (fast warm reconnect!)
        uint childSid = 0xFFFFFFFF;
        var sw = Stopwatch.StartNew();
        bool reconnected = false;
        while (sw.ElapsedMilliseconds < 45000 && !sink.Disconnected)
        {
            Application.DoEvents();
            Thread.Sleep(50);
            if (sink.LoginComplete)
            {
                childSid = FindChildSessionForUser(user);
                if (childSid != 0xFFFFFFFF) break;
            }
            else if (sink.Connected && hadExistingSession)
            {
                childSid = FindChildSessionForUser(user);
                if (childSid != 0xFFFFFFFF) { reconnected = true; break; }
            }
        }

        if (childSid == 0xFFFFFFFF)
        {
            shared.StopRequested = true;
            try { ctrlListener.Stop(); } catch { }
            WriteState(stateFile, new Dictionary<string, object>
            {
                { "status", "error" },
                { "error", "Failed to login Child Session. disconnected=" + sink.Disconnected + " reason=" + sink.DiscReason }
            });
            Environment.Exit(1);
        }

        shared.ChildSessionId = (int)childSid;
        shared.Reconnected = reconnected;

        string launchInfo = "auto_atlogon_zero_system";
        if (launchMode == "legacy")
        {
            string launchLog = stateFile + ".launcher.log";
            Thread.Sleep(2500);
            SpawnAgentLegacy(childSid, binDir, shared.AgentPort, shared.AgentToken, launchLog);
            launchInfo = File.Exists(launchLog) ? File.ReadAllText(launchLog) : "no launcher log";
        }

        WriteState(stateFile, new Dictionary<string, object>
        {
            { "status", "ready" },
            { "sessionId", (int)childSid },
            { "hostPid", Process.GetCurrentProcess().Id },
            { "agentPort", shared.AgentPort },
            { "agentReady", shared.AgentReady },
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
        if (shared.LogoffOnExit && childSid != uint.MaxValue && childSid > 1 && childSid == FindChildSessionForUser(user))
        {
            WTSLogoffSession(IntPtr.Zero, childSid, false);
            Thread.Sleep(200);
        }
        form.AllowRealClose = true;
        form.Close();
        Environment.Exit(0);
    }
}
