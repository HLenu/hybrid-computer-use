using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

// Phase 0 Empirical Capture Benchmark: BitBlt vs DXGI Desktop Duplication (IDXGIOutput1::DuplicateOutput)
// Zero external dependencies; verified x64 COM vtable slot indices against Windows SDK 10.0.26100.0 headers.
// Runs both on Host Session 1 and INSIDE Child Session N!
class DxgiVsBitBltBench
{
    const uint DXGI_ERROR_NOT_FOUND = 0x887A0002;
    const uint DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027;
    const uint DXGI_ERROR_ACCESS_LOST = 0x887A0026;
    const uint D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20;
    const uint D3D11_SDK_VERSION = 7;
    const uint D3D11_USAGE_STAGING = 3;
    const uint D3D11_CPU_ACCESS_READ = 0x20000;
    const uint D3D11_MAP_READ = 1;

    static readonly Guid IID_IDXGIFactory1 = new Guid("770aae78-f26f-4dba-a829-253c83d1b387");
    static readonly Guid IID_IDXGIOutput1 = new Guid("00cddea8-939b-4b83-a340-a685226666cc");
    static readonly Guid IID_ID3D11Texture2D = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");

    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    struct LUID { public uint LowPart; public int HighPart; }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct DXGI_ADAPTER_DESC1
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Description;
        public uint VendorId, DeviceId, SubSysId, Revision;
        public UIntPtr DedicatedVideoMemory, DedicatedSystemMemory, SharedSystemMemory;
        public LUID AdapterLuid;
        public uint Flags;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct DXGI_OUTPUT_DESC
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string DeviceName;
        public RECT DesktopCoordinates;
        public int AttachedToDesktop;
        public int Rotation;
        public IntPtr Monitor;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    struct DXGI_OUTDUPL_POINTER_POSITION { public POINT Position; public int Visible; }

    [StructLayout(LayoutKind.Sequential)]
    struct DXGI_OUTDUPL_FRAME_INFO
    {
        public long LastPresentTime;
        public long LastMouseUpdateTime;
        public uint AccumulatedFrames;
        public int RectsCoalesced;
        public int ProtectedContentMaskedOut;
        public DXGI_OUTDUPL_POINTER_POSITION PointerPosition;
        public uint TotalMetadataBufferSize;
        public uint PointerShapeBufferSize;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct DXGI_SAMPLE_DESC { public uint Count, Quality; }

    [StructLayout(LayoutKind.Sequential)]
    struct D3D11_TEXTURE2D_DESC
    {
        public uint Width, Height, MipLevels, ArraySize, Format;
        public DXGI_SAMPLE_DESC SampleDesc;
        public uint Usage, BindFlags, CPUAccessFlags, MiscFlags;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct D3D11_MAPPED_SUBRESOURCE
    {
        public IntPtr pData;
        public uint RowPitch;
        public uint DepthPitch;
    }

    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("gdi32.dll")] static extern bool BitBlt(IntPtr hdcDest, int xd, int yd, int w, int h, IntPtr hdcSrc, int xs, int ys, int rop);
    [DllImport("user32.dll")] static extern IntPtr MonitorFromPoint(POINT pt, uint dwFlags);
    [DllImport("shcore.dll")] static extern int GetDpiForMonitor(IntPtr hmonitor, int dpiType, out uint dpiX, out uint dpiY);
    [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid riid, out IntPtr ppFactory);
    [DllImport("d3d11.dll")]
    static extern int D3D11CreateDevice(
        IntPtr pAdapter, int driverType, IntPtr software, uint flags,
        [In] uint[] pFeatureLevels, uint featureLevels, uint sdkVersion,
        out IntPtr ppDevice, out uint pFeatureLevel, out IntPtr ppImmediateContext);

    // Verified x64 COM vtable delegates (SDK 10.0.26100.0)
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int EnumAdapters1Fn(IntPtr self, uint adapter, out IntPtr ppAdapter);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int GetAdapterDesc1Fn(IntPtr self, IntPtr pDesc);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int EnumOutputsFn(IntPtr self, uint output, out IntPtr ppOutput);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int GetOutputDescFn(IntPtr self, IntPtr pDesc);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int DuplicateOutputFn(IntPtr self, IntPtr pDevice, out IntPtr ppDupl);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int AcquireNextFrameFn(IntPtr self, uint timeoutMs, out DXGI_OUTDUPL_FRAME_INFO info, out IntPtr ppRes);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int ReleaseFrameFn(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int CreateTexture2DFn(IntPtr self, ref D3D11_TEXTURE2D_DESC desc, IntPtr initData, out IntPtr ppTex);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate void GetTex2DDescFn(IntPtr self, out D3D11_TEXTURE2D_DESC desc);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate void CopyResourceFn(IntPtr self, IntPtr dst, IntPtr src);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int MapFn(IntPtr self, IntPtr res, uint subres, uint mapType, uint mapFlags, out D3D11_MAPPED_SUBRESOURCE mapped);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate void UnmapFn(IntPtr self, IntPtr res, uint subres);

    static T GetVtbl<T>(IntPtr comPtr, int slot) where T : class
    {
        IntPtr vtbl = Marshal.ReadIntPtr(comPtr);
        IntPtr fn = Marshal.ReadIntPtr(vtbl, slot * IntPtr.Size);
        return (T)(object)Marshal.GetDelegateForFunctionPointer(fn, typeof(T));
    }

    static void SafeRelease(ref IntPtr p)
    {
        if (p != IntPtr.Zero) { Marshal.Release(p); p = IntPtr.Zero; }
    }

    static Dictionary<string, object> Summarize(List<double> xs)
    {
        if (xs.Count == 0) return new Dictionary<string, object> { { "n", 0 } };
        var s = xs.OrderBy(v => v).ToList();
        return new Dictionary<string, object>
        {
            { "n", s.Count },
            { "minMs", Math.Round(s[0], 3) },
            { "p50Ms", Math.Round(s[s.Count / 2], 3) },
            { "p95Ms", Math.Round(s[Math.Min(s.Count - 1, (int)(s.Count * 0.95))], 3) },
            { "meanMs", Math.Round(s.Average(), 3) },
            { "maxMs", Math.Round(s[s.Count - 1], 3) }
        };
    }

    static Dictionary<string, object> PixelIntegrity(Bitmap bmp)
    {
        var rect = new Rectangle(0, 0, bmp.Width, bmp.Height);
        var bd = bmp.LockBits(rect, ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        try
        {
            int stride = bd.Stride;
            byte[] row = new byte[stride];
            long nonZero = 0, total = 0;
            ulong hash = 14695981039346656037UL;
            for (int y = 0; y < bmp.Height; y += 4)
            {
                Marshal.Copy(IntPtr.Add(bd.Scan0, y * stride), row, 0, stride);
                for (int x = 0; x < bmp.Width; x += 4)
                {
                    int off = x * 4;
                    byte b = row[off], g = row[off + 1], r = row[off + 2];
                    total++;
                    if (r != 0 || g != 0 || b != 0) nonZero++;
                    hash ^= (ulong)((r << 16) | (g << 8) | b);
                    hash *= 1099511628211UL;
                }
            }
            return new Dictionary<string, object>
            {
                { "width", bmp.Width },
                { "height", bmp.Height },
                { "nonZeroRatio", total > 0 ? Math.Round((double)nonZero / total, 4) : 0.0 },
                { "sampleHash", hash.ToString("X16") }
            };
        }
        finally { bmp.UnlockBits(bd); }
    }

    static ImageCodecInfo GetJpegCodec()
    {
        return ImageCodecInfo.GetImageEncoders().First(c => c.FormatID == ImageFormat.Jpeg.Guid);
    }

    static Dictionary<string, object> BenchEncoders(Bitmap bmp, int runs)
    {
        var pngMs = new List<double>();
        var jpgMs = new List<double>();
        var b64PngMs = new List<double>();
        int pngBytes = 0, jpgBytes = 0;

        var jpgCodec = GetJpegCodec();
        var jpgParams = new EncoderParameters(1);
        jpgParams.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, 85L);

        for (int i = 0; i < runs; i++)
        {
            var sw = Stopwatch.StartNew();
            byte[] pngArr;
            using (var ms = new MemoryStream())
            {
                bmp.Save(ms, ImageFormat.Png);
                pngArr = ms.ToArray();
            }
            pngMs.Add(sw.Elapsed.TotalMilliseconds);
            pngBytes = pngArr.Length;

            var swB = Stopwatch.StartNew();
            string b64 = Convert.ToBase64String(pngArr);
            b64PngMs.Add(swB.Elapsed.TotalMilliseconds);
            if (b64.Length == 0) throw new Exception("empty b64");

            var swJ = Stopwatch.StartNew();
            using (var ms = new MemoryStream())
            {
                bmp.Save(ms, jpgCodec, jpgParams);
                jpgBytes = (int)ms.Length;
            }
            jpgMs.Add(swJ.Elapsed.TotalMilliseconds);
        }

        return new Dictionary<string, object>
        {
            { "pngBytes", pngBytes },
            { "jpgQ85Bytes", jpgBytes },
            { "pngEncode", Summarize(pngMs) },
            { "base64Png", Summarize(b64PngMs) },
            { "jpgQ85Encode", Summarize(jpgMs) }
        };
    }

    static Form StartAnimForm(out Thread uiThread, out ManualResetEventSlim ready, out Action stopAnim)
    {
        Form holder = null;
        var ev = new ManualResetEventSlim(false);
        ready = ev;
        System.Windows.Forms.Timer timer = null;
        var t = new Thread(() =>
        {
            var f = new Form
            {
                Text = "DXGI_BENCH_ANIM",
                Width = 640,
                Height = 360,
                StartPosition = FormStartPosition.Manual,
                Location = new Point(40, 40),
                TopMost = true
            };
            int tick = 0;
            timer = new System.Windows.Forms.Timer { Interval = 16 };
            timer.Tick += (s, e) =>
            {
                tick++;
                f.BackColor = Color.FromArgb((tick * 19) % 255, (tick * 37) % 255, (tick * 61) % 255);
                f.Text = "DXGI_BENCH_ANIM #" + tick;
            };
            f.Shown += (s, e) => { timer.Start(); holder = f; ev.Set(); };
            Application.Run(f);
        });
        t.SetApartmentState(ApartmentState.STA);
        t.IsBackground = true;
        t.Start();
        uiThread = t;
        ev.Wait(5000);
        stopAnim = () =>
        {
            if (holder != null && !holder.IsDisposed)
            {
                try { holder.Invoke((Action)(() => { if (timer != null) timer.Stop(); holder.Close(); })); } catch { }
            }
        };
        return holder;
    }

    static double ProcWsMB() { using (var p = Process.GetCurrentProcess()) return Math.Round(p.WorkingSet64 / 1048576.0, 2); }
    static double ProcPrivMB() { using (var p = Process.GetCurrentProcess()) return Math.Round(p.PrivateMemorySize64 / 1048576.0, 2); }

    static int Main(string[] args)
    {
        try { return RunMain(args); }
        catch (Exception ex)
        {
            Console.Error.WriteLine("FATAL: " + ex.GetType().FullName + ": " + ex.Message);
            Console.Error.WriteLine(ex.StackTrace);
            return 2;
        }
    }

    static int RunMain(string[] args)
    {
        bool pmv2 = false;
        try { pmv2 = SetProcessDpiAwarenessContext((IntPtr)(-4)); } catch { }
        if (!pmv2) SetProcessDPIAware();

        int frames = 30;
        bool animate = true;
        string outPath = "";
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--frames" && i + 1 < args.Length) frames = int.Parse(args[++i]);
            else if (args[i] == "--animate" && i + 1 < args.Length) animate = args[++i] != "0";
            else if (args[i] == "--out" && i + 1 < args.Length) outPath = args[++i];
        }

        uint dpiX = 96, dpiY = 96;
        try
        {
            IntPtr mon = MonitorFromPoint(new POINT { X = 0, Y = 0 }, 1);
            GetDpiForMonitor(mon, 0, out dpiX, out dpiY);
        }
        catch { }

        var report = new Dictionary<string, object>();
        report["sessionId"] = Process.GetCurrentProcess().SessionId;
        report["user"] = Environment.UserName;
        report["dpiAwareness"] = pmv2 ? "PER_MONITOR_AWARE_V2" : "SYSTEM_DPI_AWARE";
        report["primaryDpi"] = new Dictionary<string, object> { { "x", dpiX }, { "y", dpiY }, { "scalePct", Math.Round(dpiX * 100.0 / 96.0, 1) } };
        report["screen"] = new Dictionary<string, int>
        {
            { "cxScreen", GetSystemMetrics(0) },
            { "cyScreen", GetSystemMetrics(1) },
            { "xVirtual", GetSystemMetrics(76) },
            { "yVirtual", GetSystemMetrics(77) },
            { "cxVirtual", GetSystemMetrics(78) },
            { "cyVirtual", GetSystemMetrics(79) }
        };
        report["memBeforeMB"] = new Dictionary<string, double> { { "ws", ProcWsMB() }, { "priv", ProcPrivMB() } };

        // 1. Enumerate DXGI adapters and outputs
        var adaptersList = new List<Dictionary<string, object>>();
        Guid factoryIid = IID_IDXGIFactory1;
        IntPtr pFactory = IntPtr.Zero;
        int hrFactory = CreateDXGIFactory1(ref factoryIid, out pFactory);
        report["createFactoryHr"] = "0x" + hrFactory.ToString("X8");

        IntPtr chosenAdapter = IntPtr.Zero;
        IntPtr chosenOutput = IntPtr.Zero;
        string chosenDesc = "";

        if (hrFactory == 0 && pFactory != IntPtr.Zero)
        {
            var enumAdapters1 = GetVtbl<EnumAdapters1Fn>(pFactory, 12);
            for (uint ai = 0; ; ai++)
            {
                IntPtr pAdapter;
                int hrA = enumAdapters1(pFactory, ai, out pAdapter);
                if (unchecked((uint)hrA) == DXGI_ERROR_NOT_FOUND || hrA < 0) break;

                var getDesc1 = GetVtbl<GetAdapterDesc1Fn>(pAdapter, 10);
                IntPtr adBuf = Marshal.AllocHGlobal(512);
                DXGI_ADAPTER_DESC1 ad;
                try
                {
                    getDesc1(pAdapter, adBuf);
                    ad = (DXGI_ADAPTER_DESC1)Marshal.PtrToStructure(adBuf, typeof(DXGI_ADAPTER_DESC1));
                }
                finally { Marshal.FreeHGlobal(adBuf); }

                var outs = new List<Dictionary<string, object>>();
                var enumOutputs = GetVtbl<EnumOutputsFn>(pAdapter, 7);
                for (uint oi = 0; ; oi++)
                {
                    IntPtr pOut;
                    int hrO = enumOutputs(pAdapter, oi, out pOut);
                    if (unchecked((uint)hrO) == DXGI_ERROR_NOT_FOUND || hrO < 0) break;

                    var getODesc = GetVtbl<GetOutputDescFn>(pOut, 7);
                    IntPtr odBuf = Marshal.AllocHGlobal(256);
                    DXGI_OUTPUT_DESC od;
                    try
                    {
                        getODesc(pOut, odBuf);
                        od = (DXGI_OUTPUT_DESC)Marshal.PtrToStructure(odBuf, typeof(DXGI_OUTPUT_DESC));
                    }
                    finally { Marshal.FreeHGlobal(odBuf); }
                    outs.Add(new Dictionary<string, object>
                    {
                        { "index", oi },
                        { "deviceName", od.DeviceName },
                        { "attachedToDesktop", od.AttachedToDesktop != 0 },
                        { "rect", new Dictionary<string, int> {
                            { "left", od.DesktopCoordinates.Left }, { "top", od.DesktopCoordinates.Top },
                            { "width", od.DesktopCoordinates.Right - od.DesktopCoordinates.Left },
                            { "height", od.DesktopCoordinates.Bottom - od.DesktopCoordinates.Top }
                        }}
                    });
                    if (chosenOutput == IntPtr.Zero && od.AttachedToDesktop != 0)
                    {
                        chosenAdapter = pAdapter; Marshal.AddRef(chosenAdapter);
                        chosenOutput = pOut; Marshal.AddRef(chosenOutput);
                        chosenDesc = ad.Description + " / " + od.DeviceName;
                    }
                    SafeRelease(ref pOut);
                }

                adaptersList.Add(new Dictionary<string, object>
                {
                    { "index", ai },
                    { "description", ad.Description },
                    { "vendorId", "0x" + ad.VendorId.ToString("X4") },
                    { "deviceId", "0x" + ad.DeviceId.ToString("X4") },
                    { "dedicatedVramMB", Math.Round(ad.DedicatedVideoMemory.ToUInt64() / 1048576.0, 1) },
                    { "sharedSysMemMB", Math.Round(ad.SharedSystemMemory.ToUInt64() / 1048576.0, 1) },
                    { "flags", ad.Flags },
                    { "outputs", outs }
                });
                SafeRelease(ref pAdapter);
            }
        }
        report["adapters"] = adaptersList;
        report["chosenOutput"] = chosenDesc;

        // 2. BitBlt Benchmark (static + dynamic)
        int sw = Math.Max(1, GetSystemMetrics(0));
        int sh = Math.Max(1, GetSystemMetrics(1));
        var bitbltMs = new List<double>();
        Dictionary<string, object> bitbltIntegrity = null;
        Dictionary<string, object> bitbltEncoders = null;

        Action stopAnim = null;
        Thread animThread = null;
        ManualResetEventSlim animReady = null;
        if (animate) StartAnimForm(out animThread, out animReady, out stopAnim);
        Thread.Sleep(150);

        using (var bmp = new Bitmap(sw, sh, PixelFormat.Format32bppArgb))
        {
            for (int i = 0; i < frames; i++)
            {
                var st = Stopwatch.StartNew();
                using (var g = Graphics.FromImage(bmp))
                {
                    IntPtr hdcSrc = GetDC(IntPtr.Zero);
                    IntPtr hdcDst = g.GetHdc();
                    bool ok = BitBlt(hdcDst, 0, 0, sw, sh, hdcSrc, 0, 0, 0x00CC0020);
                    g.ReleaseHdc(hdcDst);
                    ReleaseDC(IntPtr.Zero, hdcSrc);
                    if (!ok) throw new Exception("BitBlt failed");
                }
                bitbltMs.Add(st.Elapsed.TotalMilliseconds);
            }
            bitbltIntegrity = PixelIntegrity(bmp);
            bitbltEncoders = BenchEncoders(bmp, 10);
        }

        report["bitblt"] = new Dictionary<string, object>
        {
            { "rawCapture", Summarize(bitbltMs) },
            { "pixelIntegrity", bitbltIntegrity },
            { "encoders", bitbltEncoders }
        };

        // 3. DXGI Desktop Duplication Benchmark
        var dxgiRes = new Dictionary<string, object>();
        IntPtr pDev = IntPtr.Zero, pCtx = IntPtr.Zero, pOut1 = IntPtr.Zero, pDupl = IntPtr.Zero, pStaging = IntPtr.Zero;
        try
        {
            if (chosenAdapter == IntPtr.Zero || chosenOutput == IntPtr.Zero)
            {
                dxgiRes["supported"] = false;
                dxgiRes["reason"] = "No attached DXGI output found in this session";
            }
            else
            {
                var swInit = Stopwatch.StartNew();
                uint[] fls = new uint[] { 0xb100, 0xb000, 0xa100, 0xa000 };
                uint fl;
                int hrDev = D3D11CreateDevice(chosenAdapter, 0 /* UNKNOWN */, IntPtr.Zero, D3D11_CREATE_DEVICE_BGRA_SUPPORT, fls, (uint)fls.Length, D3D11_SDK_VERSION, out pDev, out fl, out pCtx);
                dxgiRes["d3d11CreateDeviceHr"] = "0x" + hrDev.ToString("X8");
                dxgiRes["featureLevel"] = "0x" + fl.ToString("X");

                if (hrDev == 0)
                {
                    Guid o1 = IID_IDXGIOutput1;
                    int hrQi = Marshal.QueryInterface(chosenOutput, ref o1, out pOut1);
                    dxgiRes["qiOutput1Hr"] = "0x" + hrQi.ToString("X8");
                    if (hrQi == 0)
                    {
                        var dupFn = GetVtbl<DuplicateOutputFn>(pOut1, 22);
                        int hrDup = dupFn(pOut1, pDev, out pDupl);
                        dxgiRes["duplicateOutputHr"] = "0x" + hrDup.ToString("X8");
                        dxgiRes["initMs"] = Math.Round(swInit.Elapsed.TotalMilliseconds, 2);
                        dxgiRes["supported"] = (hrDup == 0 && pDupl != IntPtr.Zero);
                    }
                }
            }

            report["memAfterDxgiInitMB"] = new Dictionary<string, double> { { "ws", ProcWsMB() }, { "priv", ProcPrivMB() } };

            if (dxgiRes.ContainsKey("supported") && (bool)dxgiRes["supported"])
            {
                var acquireFn = GetVtbl<AcquireNextFrameFn>(pDupl, 8);
                var releaseFn = GetVtbl<ReleaseFrameFn>(pDupl, 14);
                var createTexFn = GetVtbl<CreateTexture2DFn>(pDev, 5);
                var copyResFn = GetVtbl<CopyResourceFn>(pCtx, 47);
                var mapFn = GetVtbl<MapFn>(pCtx, 14);
                var unmapFn = GetVtbl<UnmapFn>(pCtx, 15);

                var dxgiDynMs = new List<double>();
                int dynTimeouts = 0;
                int dynAcquired = 0;
                int totalAccumFrames = 0;
                int dirtyMetaBytes = 0;
                Bitmap lastDxgiBmp = null;

                // Dynamic capture phase (while animation form repaints at ~60Hz)
                for (int i = 0; i < frames; i++)
                {
                    var st = Stopwatch.StartNew();
                    DXGI_OUTDUPL_FRAME_INFO fi;
                    IntPtr pRes;
                    int hrAcq = acquireFn(pDupl, 100, out fi, out pRes);
                    if (unchecked((uint)hrAcq) == DXGI_ERROR_WAIT_TIMEOUT)
                    {
                        dynTimeouts++;
                        continue;
                    }
                    if (hrAcq < 0)
                    {
                        dxgiRes["acquireErrorHr"] = "0x" + hrAcq.ToString("X8");
                        break;
                    }
                    try
                    {
                        dynAcquired++;
                        totalAccumFrames += (int)fi.AccumulatedFrames;
                        dirtyMetaBytes += (int)fi.TotalMetadataBufferSize;

                        Guid texIid = IID_ID3D11Texture2D;
                        IntPtr pTex;
                        int hrT = Marshal.QueryInterface(pRes, ref texIid, out pTex);
                        if (hrT != 0) throw new Exception("QI Texture2D failed 0x" + hrT.ToString("X8"));
                        try
                        {
                            var getTexDesc = GetVtbl<GetTex2DDescFn>(pTex, 10);
                            D3D11_TEXTURE2D_DESC td;
                            getTexDesc(pTex, out td);

                            if (pStaging == IntPtr.Zero)
                            {
                                var sd = new D3D11_TEXTURE2D_DESC
                                {
                                    Width = td.Width, Height = td.Height, MipLevels = 1, ArraySize = 1,
                                    Format = td.Format, SampleDesc = new DXGI_SAMPLE_DESC { Count = 1, Quality = 0 },
                                    Usage = D3D11_USAGE_STAGING, BindFlags = 0, CPUAccessFlags = D3D11_CPU_ACCESS_READ, MiscFlags = 0
                                };
                                int hrS = createTexFn(pDev, ref sd, IntPtr.Zero, out pStaging);
                                if (hrS != 0) throw new Exception("CreateTexture2D staging failed 0x" + hrS.ToString("X8"));
                            }

                            copyResFn(pCtx, pStaging, pTex);
                            D3D11_MAPPED_SUBRESOURCE mapped;
                            int hrM = mapFn(pCtx, pStaging, 0, D3D11_MAP_READ, 0, out mapped);
                            if (hrM != 0) throw new Exception("Map staging failed 0x" + hrM.ToString("X8"));
                            try
                            {
                                int w = (int)td.Width, h = (int)td.Height;
                                if (lastDxgiBmp == null || lastDxgiBmp.Width != w || lastDxgiBmp.Height != h)
                                {
                                    if (lastDxgiBmp != null) lastDxgiBmp.Dispose();
                                    lastDxgiBmp = new Bitmap(w, h, PixelFormat.Format32bppArgb);
                                }
                                var bd = lastDxgiBmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.WriteOnly, PixelFormat.Format32bppArgb);
                                try
                                {
                                    int copyBytes = Math.Min(bd.Stride, (int)mapped.RowPitch);
                                    byte[] line = new byte[copyBytes];
                                    for (int y = 0; y < h; y++)
                                    {
                                        Marshal.Copy(IntPtr.Add(mapped.pData, y * (int)mapped.RowPitch), line, 0, copyBytes);
                                        Marshal.Copy(line, 0, IntPtr.Add(bd.Scan0, y * bd.Stride), copyBytes);
                                    }
                                }
                                finally { lastDxgiBmp.UnlockBits(bd); }
                            }
                            finally { unmapFn(pCtx, pStaging, 0); }
                        }
                        finally { SafeRelease(ref pTex); }
                    }
                    finally
                    {
                        SafeRelease(ref pRes);
                        releaseFn(pDupl);
                    }
                    dxgiDynMs.Add(st.Elapsed.TotalMilliseconds);
                }

                // Stop animation form and run 10-frame STATIC desktop test (measures on-demand zero-copy skip!)
                if (stopAnim != null) { stopAnim(); stopAnim = null; Thread.Sleep(400); }
                // Drain 1 frame after form close
                {
                    DXGI_OUTDUPL_FRAME_INFO fiD; IntPtr pRD;
                    if (acquireFn(pDupl, 50, out fiD, out pRD) == 0) { SafeRelease(ref pRD); releaseFn(pDupl); }
                }
                int staticTimeouts = 0, staticAcquired = 0;
                var staticMs = new List<double>();
                for (int i = 0; i < 10; i++)
                {
                    var st = Stopwatch.StartNew();
                    DXGI_OUTDUPL_FRAME_INFO fi; IntPtr pRes;
                    int hrAcq = acquireFn(pDupl, 50, out fi, out pRes);
                    staticMs.Add(st.Elapsed.TotalMilliseconds);
                    if (unchecked((uint)hrAcq) == DXGI_ERROR_WAIT_TIMEOUT) staticTimeouts++;
                    else if (hrAcq == 0) { staticAcquired++; SafeRelease(ref pRes); releaseFn(pDupl); }
                }

                dxgiRes["dynamicCapture"] = Summarize(dxgiDynMs);
                dxgiRes["dynamicAcquired"] = dynAcquired;
                dxgiRes["dynamicTimeouts"] = dynTimeouts;
                dxgiRes["dynamicAvgDirtyMetaBytes"] = dynAcquired > 0 ? dirtyMetaBytes / dynAcquired : 0;
                dxgiRes["staticPhase"] = new Dictionary<string, object>
                {
                    { "attempts", 10 },
                    { "skippedUnchangedTimeouts", staticTimeouts },
                    { "acquired", staticAcquired },
                    { "timing", Summarize(staticMs) }
                };
                if (lastDxgiBmp != null)
                {
                    dxgiRes["pixelIntegrity"] = PixelIntegrity(lastDxgiBmp);
                    dxgiRes["encoders"] = BenchEncoders(lastDxgiBmp, 10);
                    lastDxgiBmp.Dispose();
                }
            }
        }
        catch (Exception ex)
        {
            dxgiRes["exception"] = ex.GetType().Name + ": " + ex.Message;
        }
        finally
        {
            if (stopAnim != null) stopAnim();
            SafeRelease(ref pStaging);
            SafeRelease(ref pDupl);
            SafeRelease(ref pOut1);
            SafeRelease(ref pCtx);
            SafeRelease(ref pDev);
            SafeRelease(ref chosenOutput);
            SafeRelease(ref chosenAdapter);
            SafeRelease(ref pFactory);
        }

        report["dxgi"] = dxgiRes;
        report["memAfterBenchMB"] = new Dictionary<string, double> { { "ws", ProcWsMB() }, { "priv", ProcPrivMB() } };

        var json = new JavaScriptSerializer { MaxJsonLength = 16 * 1024 * 1024 }.Serialize(report);
        if (!string.IsNullOrEmpty(outPath))
        {
            string dir = Path.GetDirectoryName(Path.GetFullPath(outPath));
            if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
            File.WriteAllText(outPath, json, new UTF8Encoding(false));
        }
        Console.WriteLine(json);
        return 0;
    }
}
