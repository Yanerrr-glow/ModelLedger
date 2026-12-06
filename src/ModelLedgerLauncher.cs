using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

internal static class ModelLedgerLauncher
{
    private const uint TokenQuery = 0x0008;
    private const int TokenIntegrityLevel = 25;
    private const uint MediumIntegrityRid = 0x2000;

    [DllImport("user32.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int MessageBoxW(IntPtr window, string text, string title, uint type);

    [DllImport("kernel32.dll")]
    private static extern bool AttachConsole(uint processId);

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);

    [DllImport("advapi32.dll")]
    private static extern bool OpenProcessToken(IntPtr process, uint desiredAccess, out IntPtr token);

    [DllImport("advapi32.dll")]
    private static extern bool GetTokenInformation(IntPtr token, int informationClass, IntPtr information,
        int informationLength, out int returnLength);

    [DllImport("advapi32.dll")]
    private static extern IntPtr GetSidSubAuthorityCount(IntPtr sid);

    [DllImport("advapi32.dll")]
    private static extern IntPtr GetSidSubAuthority(IntPtr sid, uint index);

    [STAThread]
    private static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        if (args.Length > 0 && args[0] == "--desktop-open")
        {
            return args.Length == 3
                ? ExecuteFromExplorer(args[1], args[2], root)
                : unchecked((int)0x80070057);
        }
        if (args.Length == 1 && (args[0] == "--help" || args[0] == "-h"))
        {
            AttachConsole(uint.MaxValue);
            Console.WriteLine("Usage: ModelLedger.exe [--port PORT] [--rhino-port PORT] [--workspace PATH] [--state-file PATH]");
            return 0;
        }

        try
        {
            uint? integrityRid = GetCurrentIntegrityRid();
            if (integrityRid.HasValue)
                Log(root, string.Format("ModelLedger.exe integrity RID=0x{0:X4}.", integrityRid.Value));
            if (integrityRid.HasValue && integrityRid.Value < MediumIntegrityRid)
            {
                Log(root, "ModelLedger.exe 以低完整性运行，可能继承了父目录的 Low Mandatory Level NTFS 标签。"
                    + "请在宿主机的项目根目录运行 icacls ModelLedger.exe /setintegritylevel Medium，然后重新启动。");
            }

            string script = Path.Combine(root, "src", "modelledger_desktop.py");
            if (!File.Exists(script))
                throw new FileNotFoundException("未找到启动脚本：" + script);
            string python = FindPythonW();
            if (python == null)
                throw new FileNotFoundException("未在 PATH 中找到 pythonw.exe 或 pyw.exe，请确认已安装 Python 3。");

            var arguments = new StringBuilder("-B ").Append(QuoteArgument(script));
            foreach (string value in args)
                arguments.Append(' ').Append(QuoteArgument(value));

            int result = ExecuteFromExplorer(python, arguments.ToString(), root);
            if (result == 0)
            {
                Log(root, "Explorer accepted Python dispatch.");
                return 0;
            }

            Log(root, string.Format("Explorer Python dispatch failed (HRESULT=0x{0:X8}); starting Python directly.", result));
            var start = new ProcessStartInfo(python, arguments.ToString())
            {
                WorkingDirectory = root,
                UseShellExecute = false,
                CreateNoWindow = false
            };
            using (Process child = Process.Start(start))
                return child != null ? 0 : 1;
        }
        catch (Exception error)
        {
            Log(root, "Launcher error: " + error.Message);
            MessageBoxW(IntPtr.Zero, error.Message, "ModelLedger 启动失败", 0x10);
            return 1;
        }
    }

    private static uint? GetCurrentIntegrityRid()
    {
        IntPtr token;
        if (!OpenProcessToken(GetCurrentProcess(), TokenQuery, out token))
            return null;

        try
        {
            int size;
            GetTokenInformation(token, TokenIntegrityLevel, IntPtr.Zero, 0, out size);
            if (size < IntPtr.Size)
                return null;

            IntPtr buffer = Marshal.AllocHGlobal(size);
            try
            {
                if (!GetTokenInformation(token, TokenIntegrityLevel, buffer, size, out size))
                    return null;

                // TOKEN_MANDATORY_LABEL starts with the SID pointer.
                IntPtr sid = Marshal.ReadIntPtr(buffer);
                if (sid == IntPtr.Zero)
                    return null;
                IntPtr countPointer = GetSidSubAuthorityCount(sid);
                if (countPointer == IntPtr.Zero)
                    return null;
                byte count = Marshal.ReadByte(countPointer);
                if (count == 0)
                    return null;
                IntPtr rid = GetSidSubAuthority(sid, (uint)(count - 1));
                return rid != IntPtr.Zero ? unchecked((uint)Marshal.ReadInt32(rid)) : (uint?)null;
            }
            finally
            {
                Marshal.FreeHGlobal(buffer);
            }
        }
        finally
        {
            CloseHandle(token);
        }
    }

    private static int ExecuteFromExplorer(string file, string parameters, string workingDirectory)
    {
        try
        {
            var windows = (IShellWindows)new ShellWindows();
            object location = 0; // CSIDL_DESKTOP
            object unused = null;
            int window;
            var desktop = windows.FindWindowSW(ref location, ref unused, 8, out window, 1);
            var services = (IServiceProvider)desktop;
            if (services == null)
                return unchecked((int)0x80070490);

            // SID_STopLevelBrowser and the shell view's background automation object.
            Guid service = new Guid("4C96BE40-915C-11CF-99D3-00AA004AE837");
            Guid browserId = typeof(IShellBrowser).GUID;
            var browser = (IShellBrowser)services.QueryService(ref service, ref browserId);
            Guid dispatchId = new Guid("00020400-0000-0000-C000-000000000046");
            var folder = (IShellFolderViewDual)browser.QueryActiveShellView().GetItemObject(0, ref dispatchId);
            var shell = (IShellDispatch2)folder.Application;
            shell.ShellExecute(file, parameters, workingDirectory, "open", 1);
            return 0;
        }
        catch (Exception error)
        {
            return Marshal.GetHRForException(error);
        }
    }

    private static string QuoteArgument(string value)
    {
        var quoted = new StringBuilder().Append('"');
        int backslashes = 0;
        foreach (char character in value)
        {
            if (character == '\\')
            {
                backslashes++;
                continue;
            }
            quoted.Append('\\', character == '"' ? backslashes * 2 + 1 : backslashes);
            quoted.Append(character);
            backslashes = 0;
        }
        return quoted.Append('\\', backslashes * 2).Append('"').ToString();
    }

    private static string FindPythonW()
    {
        foreach (string entry in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            string directory = entry.Trim().Trim('"');
            if (directory.Length == 0)
                continue;
            foreach (string name in new[] { "pythonw.exe", "pyw.exe" })
            {
                try
                {
                    string executable = Path.Combine(directory, name);
                    if (File.Exists(executable))
                        return Path.GetFullPath(executable);
                }
                catch (ArgumentException) { }
            }
        }
        return null;
    }

    private static void Log(string root, string message)
    {
        try
        {
            string temp = Path.Combine(root, "temp");
            Directory.CreateDirectory(temp);
            File.AppendAllText(Path.Combine(temp, "desktop_launcher.log"),
                string.Format("[{0:yyyy-MM-dd HH:mm:ss}] {1}{2}", DateTime.Now, message, Environment.NewLine));
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    // IUnknown-based interfaces declare the preceding slots in SDK order.
    // The automation interfaces resolve their methods by IDispatch name.
    [ComImport, Guid("9BA05972-F6A8-11CF-A442-00A0C90A8F39")]
    private class ShellWindows { }

    [ComImport, Guid("85CB6900-4D95-11CF-960C-0080C7F4EE85")]
    [InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
    private interface IShellWindows
    {
        [return: MarshalAs(UnmanagedType.IDispatch)]
        object FindWindowSW([MarshalAs(UnmanagedType.Struct)] ref object location,
            [MarshalAs(UnmanagedType.Struct)] ref object root, int windowClass, out int window, int options);
    }

    [ComImport, Guid("6D5140C1-7436-11CE-8034-00AA006009FA")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IServiceProvider
    {
        [return: MarshalAs(UnmanagedType.Interface)]
        object QueryService(ref Guid service, ref Guid interfaceId);
    }

    [ComImport, Guid("000214E2-0000-0000-C000-000000000046")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellBrowser
    {
        void GetWindow();
        void ContextSensitiveHelp();
        void InsertMenusSB();
        void SetMenuSB();
        void RemoveMenusSB();
        void SetStatusTextSB();
        void EnableModelessSB();
        void TranslateAcceleratorSB();
        void BrowseObject();
        void GetViewStateStream();
        void GetControlWindow();
        void SendControlMsg();
        IShellView QueryActiveShellView();
    }

    [ComImport, Guid("000214E3-0000-0000-C000-000000000046")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellView
    {
        void GetWindow();
        void ContextSensitiveHelp();
        void TranslateAccelerator();
        void EnableModeless();
        void UIActivate();
        void Refresh();
        void CreateViewWindow();
        void DestroyViewWindow();
        void GetCurrentInfo();
        void AddPropertySheetPages();
        void SaveViewState();
        void SelectItem();
        [return: MarshalAs(UnmanagedType.Interface)]
        object GetItemObject(uint scope, ref Guid interfaceId);
    }

    [ComImport, Guid("E7A1AF80-4D96-11CF-960C-0080C7F4EE85")]
    [InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
    private interface IShellFolderViewDual
    {
        object Application { [return: MarshalAs(UnmanagedType.IDispatch)] get; }
    }

    [ComImport, Guid("A4C6892C-3BA9-11D2-9DEA-00C04FB16162")]
    [InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
    private interface IShellDispatch2
    {
        void ShellExecute([MarshalAs(UnmanagedType.BStr)] string file,
            [MarshalAs(UnmanagedType.Struct)] object arguments,
            [MarshalAs(UnmanagedType.Struct)] object directory,
            [MarshalAs(UnmanagedType.Struct)] object operation,
            [MarshalAs(UnmanagedType.Struct)] object show);
    }
}
