// Native Windows tray host. Compiled by PowerShell 7; no extra packages.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Net.Http;
using System.Text.Json;
using System.Windows.Forms;

namespace PersistantWorker
{
    public sealed class TrayApplication : ApplicationContext
    {
        public const string Product = "Hewitt";
        const string DisplayName = Product;
        readonly string root, python, database, dataDirectory, startupShortcut, url, stateFile, logFile;
        readonly int port;
        readonly EventWaitHandle exitEvent;
        readonly NotifyIcon tray;
        readonly System.Windows.Forms.Timer timer;
        readonly ToolStripMenuItem statusMenu, restartMenu, startupMenu;
        static readonly HttpClient http = new HttpClient(new HttpClientHandler { UseProxy = false })
            { Timeout = TimeSpan.FromMilliseconds(1500) };
        readonly object logLock = new object();
        readonly Icon icon;
        Process service;
        string status = "starting", lastError = "";
        Dictionary<string, string> workers = new Dictionary<string, string>();
        bool healthy, opening, exiting, disposed;
        DateTime nextStart = DateTime.MinValue, nextHealth = DateTime.MinValue, startedAt;
        int failures;


        public static string Quote(string value)
        {
            // CommandLineToArgvW quoting, including spaces and trailing backslashes.
            var result = new StringBuilder("\"");
            int slashes = 0;
            foreach (char c in value)
            {
                if (c == '\\') { slashes++; continue; }
                if (c == '"') result.Append('\\', slashes * 2 + 1);
                else result.Append('\\', slashes);
                result.Append(c); slashes = 0;
            }
            result.Append('\\', slashes * 2).Append('"');
            return result.ToString();
        }

        static string PowerShell => Environment.ProcessPath;

        public static void Run(string root, string python, string database, string dataDirectory,
                               int port, string startupShortcut, bool show, bool exit)
        {
            // A port identifies one board. Different database requests cannot start duplicate listeners.
            string key = @"Local\Persistant_Worker_" + port;
            using (var exitEvent = new EventWaitHandle(false, EventResetMode.AutoReset, key + "_exit"))
            {
                bool created;
                using (var mutex = new Mutex(true, key, out created))
                {
                    // Repeated shortcuts must not open more browser tabs or visible windows.
                    if (!created) { if (exit) exitEvent.Set(); return; }
                    try
                    {
                        if (exit) return;
                        Application.EnableVisualStyles();
                        Application.SetCompatibleTextRenderingDefault(false);
                        using (var app = new TrayApplication(root, python, database, dataDirectory, port, startupShortcut, exitEvent))
                        {
                            app.opening = show;
                            app.Tick(null, EventArgs.Empty);
                            Application.Run(app);
                        }
                    }
                    finally { mutex.ReleaseMutex(); }
                }
            }
        }

        TrayApplication(string root, string python, string database, string dataDirectory, int port,
                        string startupShortcut, EventWaitHandle exitEvent)
        {
            this.root = Path.GetFullPath(root); this.python = python;
            this.database = Path.GetFullPath(database); this.dataDirectory = dataDirectory;
            this.port = port; this.startupShortcut = startupShortcut;
            this.exitEvent = exitEvent;
            url = "http://127.0.0.1:" + port;
            stateFile = Path.Combine(dataDirectory, "tray-status-" + port + ".json");
            logFile = Path.Combine(dataDirectory, "tray-" + port + ".log");
            var menu = new ContextMenuStrip();
            menu.Items.Add(DisplayName).Enabled = false;
            statusMenu = new ToolStripMenuItem("Starting task service..."); statusMenu.Enabled = false;
            menu.Items.Add(statusMenu); menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("Open task board", null, delegate { RequestOpen(); });
            menu.Items.Add("Start task service", null, delegate { nextStart = DateTime.MinValue; failures = 0; Tick(null, EventArgs.Empty); });
            restartMenu = new ToolStripMenuItem("Restart task service", null, delegate { Restart(); });
            menu.Items.Add(restartMenu);
            startupMenu = new ToolStripMenuItem("Start at sign-in", null, delegate { ToggleStartup(); });
            menu.Items.Add(startupMenu);
            menu.Items.Add("Open logs", null, delegate { OpenPath(dataDirectory); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("Exit " + Product, null, delegate { ExitThread(); });
            icon = new Icon(Path.Combine(root, "hewitt.ico"), SystemInformation.SmallIconSize);
            tray = new NotifyIcon { Icon = icon, Text = Product, ContextMenuStrip = menu, Visible = true };
            tray.DoubleClick += delegate { RequestOpen(); };
            timer = new System.Windows.Forms.Timer { Interval = 1000 };
            timer.Tick += Tick; timer.Start();
            Log("Tray started; database=" + database);
        }

        void Log(string message)
        {
            lock (logLock)
                File.AppendAllText(logFile, HktNow() + " " + message + Environment.NewLine, Encoding.UTF8);
        }

        static string HktNow() { return DateTimeOffset.UtcNow.ToOffset(TimeSpan.FromHours(8)).ToString("o"); }

        bool ReadHealth(out bool occupied)
        {
            occupied = false;
            workers.Clear();
            // Probe the listener directly before deciding that another service owns the port.
            using (var socket = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp))
            using (var timeout = new CancellationTokenSource(600))
            {
                try
                {
                    socket.ConnectAsync(IPAddress.Loopback, port, timeout.Token)
                        .AsTask().GetAwaiter().GetResult();
                    occupied = true;
                }
                catch (OperationCanceledException) when (timeout.IsCancellationRequested) { return false; }
                catch (SocketException) { return false; }
            }
            try
            {
                using (var timeout = new CancellationTokenSource(600))
                using (var document = JsonDocument.Parse(http.GetStringAsync(url + "/api/health", timeout.Token).GetAwaiter().GetResult()))
                {
                    var health = document.RootElement;
                    if (health.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True &&
                        health.TryGetProperty("database", out var path) && path.ValueKind == JsonValueKind.String &&
                        String.Equals(Path.GetFullPath(path.GetString()), database, StringComparison.OrdinalIgnoreCase))
                    {
                        if (health.TryGetProperty("workers", out var owners) && owners.ValueKind == JsonValueKind.Object)
                            foreach (var worker in owners.EnumerateObject())
                                workers[worker.Name] = worker.Value.GetString();
                        return true;
                    }
                    lastError = "Port " + port + " is serving another application or database.";
                }
            }
            catch (HttpRequestException error)
            {
                lastError = "Port " + port + " did not return the expected task service: " + error.Message;
            }
            catch (Exception error) { occupied = true; lastError = error.Message; }
            return false;
        }

        void StartService()
        {
            try
            {
                var info = new ProcessStartInfo(python) {
                    Arguments = "-X utf8 -u " + Quote(Path.Combine(root, "app.py")) + " --db " + Quote(database) + " serve --port " + port,
                    WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
                    RedirectStandardOutput = true, RedirectStandardError = true,
                    StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
                };
                service = new Process { StartInfo = info };
                service.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e) { WriteServiceLog("stdout", e.Data); };
                service.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e) { WriteServiceLog("stderr", e.Data); };
                service.Start(); service.BeginOutputReadLine(); service.BeginErrorReadLine();
                startedAt = DateTime.UtcNow; status = "starting"; lastError = "";
                Log("Started task service PID " + service.Id);
            }
            catch (Exception error)
            {
                if (service != null) { service.Dispose(); service = null; }
                Fail(error.Message);
            }
        }

        void WriteServiceLog(string stream, string line)
        {
            if (line == null) return;
            try
            {
                lock (logLock)
                    File.AppendAllText(Path.Combine(dataDirectory, "service-" + port + "." + stream + ".log"), line + Environment.NewLine, Encoding.UTF8);
            }
            catch (IOException) { }
        }

        void Fail(string message)
        {
            failures++; lastError = message; status = "unavailable";
            nextStart = DateTime.UtcNow.AddSeconds(Math.Min(60, 5 * failures));
            Log(message + "; next start " + nextStart.ToString("o"));
        }

        void Tick(object sender, EventArgs args)
        {
            if (exiting) return;
            if (exitEvent.WaitOne(0)) { ExitThread(); return; }
            if (DateTime.UtcNow < nextHealth) return;
            nextHealth = DateTime.UtcNow.AddSeconds(5);
            bool occupied;
            healthy = ReadHealth(out occupied);
            if (service != null && service.HasExited)
            {
                int code = service.ExitCode; service.Dispose(); service = null;
                Fail("Task service exited with code " + code);
            }
            if (healthy)
            {
                status = "running"; lastError = ""; failures = 0;
                if (opening) { opening = false; OpenPath(url); }
            }
            else if (occupied) status = "port-in-use";
            else if (service == null && DateTime.UtcNow >= nextStart) StartService();
            else if (service != null && DateTime.UtcNow - startedAt > TimeSpan.FromSeconds(20))
            {
                StopService(); Fail("Task service did not become ready within 20 seconds. See service logs.");
            }
            statusMenu.Text = status == "running" ? "Task service running" + (service == null ? " (existing)" : "") :
                status == "starting" ? "Starting task service..." : "Task service unavailable - open logs";
            if (healthy && workers.Count > 0)
            {
                var pending = new List<string>();
                foreach (var worker in workers)
                    if (worker.Value != "owned") pending.Add(worker.Key == "serve" ? "dispatcher" :
                        worker.Key == "sample_return_wake" ? "supervisor" : worker.Key);
                statusMenu.Text = pending.Count == 0 ? "Task service and workers running" :
                    "Task service running; check " + String.Join(", ", pending);
            }
            restartMenu.Enabled = service != null;
            startupMenu.Checked = File.Exists(startupShortcut);
            tray.Text = DisplayName + " - " + status;
            SaveState();
        }

        void SaveState()
        {
            try
            {
                var state = new Dictionary<string, object> {
                    { "product", "Persistant_Worker" }, { "display_name", Product }, { "tray_pid", Process.GetCurrentProcess().Id },
                    { "server_pid", service != null && !service.HasExited ? (object)service.Id : null },
                    { "owns_server", service != null && !service.HasExited }, { "status", status },
                    { "database", database }, { "url", url }, { "updated_hkt", HktNow() },
                    { "last_error", lastError }, { "startup_enabled", File.Exists(startupShortcut) },
                    { "workers", workers }
                };
                string temp = stateFile + ".tmp";
                File.WriteAllText(temp, JsonSerializer.Serialize(state), new UTF8Encoding(false));
                if (File.Exists(stateFile)) File.Replace(temp, stateFile, null);
                else File.Move(temp, stateFile);
            }
            catch (IOException) { }
        }

        void RequestOpen() { opening = true; nextStart = nextHealth = DateTime.MinValue; Tick(null, EventArgs.Empty); }

        void OpenPath(string path)
        {
            try { Process.Start(new ProcessStartInfo(path) { UseShellExecute = true }); }
            catch (Exception error) { lastError = error.Message; Log("Open failed: " + error.Message); }
        }

        void StopService()
        {
            if (service == null) return;
            try
            {
                if (!service.HasExited)
                {
                    try
                    {
                        using var response = http.PostAsync(url + "/api/service/stop", null).GetAwaiter().GetResult();
                    }
                    catch (HttpRequestException) { }
                    catch (OperationCanceledException) { }
                    if (!service.WaitForExit(12000)) { service.Kill(); service.WaitForExit(3000); }
                }
            }
            catch (InvalidOperationException) { }
            finally { service.Dispose(); service = null; }
        }

        void Restart()
        {
            if (service == null) return;
            StopService(); healthy = false; failures = 0; nextStart = nextHealth = DateTime.MinValue;
            Tick(null, EventArgs.Empty);
        }

        string LaunchArguments(bool show)
        {
            return "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File " + Quote(Path.Combine(root, "tray.ps1")) +
                " -Python " + Quote(python) + " -Database " + Quote(database) + " -DataDirectory " + Quote(dataDirectory) +
                " -Port " + port + " -StartupShortcut " + Quote(startupShortcut) + (show ? " -Show" : "");
        }

        void ToggleStartup()
        {
            try
            {
                if (File.Exists(startupShortcut)) File.Delete(startupShortcut);
                else
                {
                    Directory.CreateDirectory(Path.GetDirectoryName(startupShortcut));
                    Type shellType = Type.GetTypeFromProgID("WScript.Shell");
                    object shell = Activator.CreateInstance(shellType);
                    object shortcut = null;
                    try
                    {
                        shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { startupShortcut });
                        Type type = shortcut.GetType();
                        type.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { PowerShell });
                        type.InvokeMember("Arguments", BindingFlags.SetProperty, null, shortcut, new object[] { LaunchArguments(false) });
                        type.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { root });
                        type.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { Path.Combine(root, "hewitt.ico") + ",0" });
                        type.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { Product + " task tray" });
                        type.InvokeMember("WindowStyle", BindingFlags.SetProperty, null, shortcut, new object[] { 7 });
                        type.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
                    }
                    finally
                    {
                        if (shortcut != null) Marshal.FinalReleaseComObject(shortcut);
                        Marshal.FinalReleaseComObject(shell);
                    }
                }
                startupMenu.Checked = File.Exists(startupShortcut); SaveState();
            }
            catch (Exception error) { Log("Startup shortcut failed: " + error.Message); MessageBox.Show(error.Message, DisplayName); }
        }

        protected override void ExitThreadCore()
        {
            if (exiting) return;
            exiting = true; timer.Stop();
            StopService(); status = "stopped"; healthy = false; SaveState();
            tray.Visible = false; Log("Tray stopped; previously attached services are left running.");
            base.ExitThreadCore();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && !disposed)
            {
                disposed = true;
                if (timer != null) timer.Dispose();
                if (tray != null)
                {
                    var menu = tray.ContextMenuStrip;
                    tray.Visible = false;
                    tray.Dispose();
                    if (menu != null) menu.Dispose();
                }
                if (icon != null) icon.Dispose();
            }
            base.Dispose(disposing);
        }
    }
}
