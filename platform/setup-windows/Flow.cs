// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
// What happens after "Install": unpack, run install.ps1 (the real installer), then the Windows entries.
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;
using Microsoft.Win32;

namespace ZevsSetup
{
    public enum Result { Done, DoneWithWarning, Restart, Failed }

    public class Outcome
    {
        public Result Result;
        public string What = "";
        public string Fix = "";
        /// <summary>The log that says why, for a failure.</summary>
        public string LogPath = "";
        /// <summary>There is a "Zevs" entry in the Start menu.</summary>
        public bool Menu;
        /// <summary>Setup goes on by itself after the restart.</summary>
        public bool GoesOn;
    }

    public interface IInstaller
    {
        /// <summary>Runs install.ps1 of the folder and returns its exit code.</summary>
        int Run(string folder);
    }

    /// <summary>install.ps1 in a console window of its own, as "Install Zevs.cmd" runs it.</summary>
    public class ConsoleInstaller : IInstaller
    {
        // the command writes the exit code of install.ps1 here, before it waits for a key
        public const string CodeFile = "zevs-setup.code";

        // tests run it without a window, and keep its "pause" waiting or end it early
        public bool Window = true;
        public bool Hold;
        public Action<Process> Started;
        public Process Running;

        public int Run(string folder)
        {
            string system = Environment.SystemDirectory;
            string powershell = Path.Combine(system, "WindowsPowerShell\\v1.0\\powershell.exe");
            // the folder is the working directory, not part of the command: no name of a folder can change it
            ProcessStartInfo start = new ProcessStartInfo(Path.Combine(system, "cmd.exe"),
                "/d /v:on /s /c \"\"" + powershell + "\" -NoProfile -ExecutionPolicy Bypass -File .\\install.ps1"
                + " & set ZEVS_CODE=!errorlevel!& (echo !ZEVS_CODE!)>" + CodeFile + " & echo. & pause & exit !ZEVS_CODE!\"");
            start.WorkingDirectory = folder;
            start.UseShellExecute = false;
            if (!Window)
            {
                start.CreateNoWindow = true;
                start.RedirectStandardInput = true;
            }
            string file = Path.Combine(folder, CodeFile);
            File.Delete(file);
            Process process = Process.Start(start);
            Running = process;
            if (!Window && !Hold) process.StandardInput.Close();
            if (Started != null) Started(process);
            // the black window stays open to be read: its end is not waited for
            while (true)
            {
                bool ended = process.WaitForExit(300);
                int code;
                if (Reported(file, out code)) return code;
                if (ended) return process.ExitCode;
            }
        }

        static bool Reported(string file, out int code)
        {
            code = 0;
            try
            {
                if (!File.Exists(file)) return false;
                string text = File.ReadAllText(file);
                // a whole line: not a number that is still being written
                if (!text.EndsWith("\n") || !Int32.TryParse(text.Trim(), out code)) return false;
                File.Delete(file);
                return true;
            }
            catch (IOException) { return false; }
            catch (UnauthorizedAccessException) { return false; }
        }
    }

    /// <summary>Reads what install.ps1 wrote, to say in our window how it ended.</summary>
    public class Report
    {
        // each place where install.ps1 asks for a restart of Windows begins its advice so
        public const string RestartAdvice = "Restart the computer, then double-click";

        readonly string folder;
        readonly long logged;
        readonly DateTime began;

        public Report(string folder)
        {
            this.folder = folder;
            FileInfo log = new FileInfo(Path.Combine(folder, "zevs-install.log"));
            logged = log.Exists ? log.Length : 0;
            began = DateTime.UtcNow.AddSeconds(-2);
        }

        string NewLines()
        {
            string path = Path.Combine(folder, "zevs-install.log");
            if (!File.Exists(path)) return "";
            using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            {
                if (stream.Length >= logged) stream.Position = logged;
                using (StreamReader reader = new StreamReader(stream, Encoding.UTF8)) return reader.ReadToEnd();
            }
        }

        static string After(string line, string label)
        {
            int at = line.IndexOf("  " + label, StringComparison.Ordinal);
            return at < 0 ? null : line.Substring(at + 2 + label.Length).Trim();
        }

        bool InstalledNow(string version)
        {
            string path = Path.Combine(folder, "zevs-install.state");
            if (!File.Exists(path) || File.GetLastWriteTimeUtc(path) < began) return false;
            using (StreamReader reader = new StreamReader(path))
                return (reader.ReadLine() ?? "").Trim() == "installed " + version;
        }

        public Outcome Judge(int code, string version)
        {
            Outcome outcome = new Outcome();
            if (code == 0) { outcome.Result = Result.Done; return outcome; }
            try
            {
                foreach (string line in NewLines().Split('\n'))
                {
                    outcome.What = After(line, "Stopped: ") ?? outcome.What;
                    outcome.Fix = After(line, "What to do: ") ?? outcome.Fix;
                }
                if (outcome.Fix.StartsWith(RestartAdvice, StringComparison.Ordinal)) outcome.Result = Result.Restart;
                else if (InstalledNow(version)) outcome.Result = Result.DoneWithWarning;
                else outcome.Result = Result.Failed;
            }
            catch (IOException) { outcome.Result = Result.Failed; }
            catch (UnauthorizedAccessException) { outcome.Result = Result.Failed; }
            return outcome;
        }
    }

    public interface IEntries
    {
        /// <summary>True when the Start menu entry was made.</summary>
        bool Add(string folder, string version, bool desktop);
        /// <summary>False when Windows cannot hold the command (path too long).</summary>
        bool RunAfterRestart(string folder);
        void ForgetRestart();
    }

    /// <summary>The Start menu, the desktop, "Installed apps" and RunOnce, all of this user only.</summary>
    public class WindowsEntries : IEntries
    {
        public const string Helper = "zevs-setup-uninstall.ps1";
        public const string Starter = "zevs-setup-start.cmd";
        public const string IconName = "zevs-setup.ico";
        const string RunName = "ZevsSetup";
        const string LinkName = "Zevs.lnk";
        public const string UpdateScript = "update.ps1";
        public const string UpdateLinkName = "Update Zevs.lnk";
        public const string UpdateName = "Zevs Update";
        public const string ResetScript = "reset-password.ps1";
        public const string ResetLinkName = "Reset Zevs password.lnk";

        // keys below HKEY_CURRENT_USER and folders; tests give their own
        public string UninstallKey = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Zevs";
        public string RunOnceKey = "Software\\Microsoft\\Windows\\CurrentVersion\\RunOnce";
        /// <summary>The link type "zevs-update:" of this user; the page of Zevs holds such a link.</summary>
        public string ProtocolKey = "Software\\Classes\\zevs-update";
        public string StartMenu = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
        public string Desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        public byte[] Icon = new byte[0];
        public byte[] HelperScript = new byte[0];
        public byte[] StarterScript = new byte[0];
        public Log Log = new Log();

        /// <summary>The folder Zevs was installed into by setup, or null: an update goes there.</summary>
        public string InstalledFolder()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallKey))
                {
                    string folder = key == null ? null : key.GetValue("InstallLocation") as string;
                    if (String.IsNullOrEmpty(folder) || !File.Exists(Path.Combine(folder, "VERSION"))
                        || !File.Exists(Path.Combine(folder, "install.ps1"))) return null;
                    return folder;
                }
            }
            catch (Exception error)
            {
                Log.Write("The earlier folder could not be read: " + error.Message);
                return null;
            }
        }

        public bool Add(string folder, string version, bool desktop)
        {
            string icon = Path.Combine(folder, IconName);
            string starter = Path.Combine(folder, Starter);
            File.WriteAllBytes(icon, Icon);
            File.WriteAllBytes(Path.Combine(folder, Helper), HelperScript);
            File.WriteAllBytes(starter, StarterScript);
            string menu = Path.Combine(StartMenu, LinkName);
            string onDesktop = Path.Combine(Desktop, LinkName);
            bool menuMade;
            // first the entry in "Installed apps": whatever happens to the icons, Zevs can be uninstalled
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
            {
                // icons made by an earlier run of this folder stay listed, so that uninstalling takes them away
                bool same = String.Equals(key.GetValue("InstallLocation") as string, folder, StringComparison.OrdinalIgnoreCase);
                string menuBefore = same ? key.GetValue("ZevsStartMenu") as string ?? "" : "";
                string desktopBefore = same ? key.GetValue("ZevsDesktop") as string ?? "" : "";
                key.SetValue("DisplayName", "Zevs Strategy Lab and Trader");
                key.SetValue("DisplayVersion", version);
                key.SetValue("Publisher", "Zevs (zevs.app)");
                key.SetValue("URLInfoAbout", "https://zevs.app");
                key.SetValue("InstallLocation", folder);
                key.SetValue("DisplayIcon", icon);
                string powershell = Path.Combine(Environment.SystemDirectory, "WindowsPowerShell\\v1.0\\powershell.exe");
                key.SetValue("UninstallString", "\"" + powershell + "\" -NoProfile -ExecutionPolicy Bypass -File \""
                    + Path.Combine(folder, Helper) + "\"");
                key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                key.SetValue("ZevsStartMenu", menuBefore);
                key.SetValue("ZevsDesktop", desktopBefore);
                if (File.Exists(Path.Combine(folder, UpdateScript))) AddUpdate(key, folder, icon, same);
                if (File.Exists(Path.Combine(folder, ResetScript))) AddReset(key, folder, icon, same);
                menuMade = Link(menu, starter, folder, icon);
                if (menuMade) key.SetValue("ZevsStartMenu", menu);
                if (desktop && Link(onDesktop, starter, folder, icon)) key.SetValue("ZevsDesktop", onDesktop);
            }
            return menuMade;
        }

        static string PowerShell()
        {
            return Path.Combine(Environment.SystemDirectory, "WindowsPowerShell\\v1.0\\powershell.exe");
        }

        static string UpdateArguments(string folder)
        {
            return "-NoProfile -ExecutionPolicy Bypass -File \"" + Path.Combine(folder, UpdateScript) + "\"";
        }

        /// <summary>Nothing of a link reaches the command: it holds no %1.</summary>
        public static string UpdateCommand(string folder)
        {
            return "\"" + PowerShell() + "\" " + UpdateArguments(folder);
        }

        // "Update Zevs" in the Start menu and the link type; a failure of either leaves the installation as it is
        void AddUpdate(RegistryKey entry, string folder, string icon, bool same)
        {
            string menu = Path.Combine(StartMenu, UpdateLinkName);
            entry.SetValue("ZevsUpdateMenu", same ? entry.GetValue("ZevsUpdateMenu") as string ?? "" : "");
            if (Link(menu, PowerShell(), folder, icon, UpdateArguments(folder), "Update Zevs"))
                entry.SetValue("ZevsUpdateMenu", menu);
            // Windows would put the link into a "%" of the folder's name
            if (folder.IndexOf('%') >= 0)
            {
                Log.Write("No link type for updates: the folder name contains a percent sign.");
                return;
            }
            try
            {
                using (RegistryKey type = Registry.CurrentUser.CreateSubKey(ProtocolKey))
                {
                    type.SetValue("", "URL:" + UpdateName);
                    type.SetValue("URL Protocol", "");
                    using (RegistryKey open = type.CreateSubKey("shell\\open"))
                    {
                        // without it Windows calls this "Windows PowerShell" when it asks the person
                        open.SetValue("FriendlyAppName", UpdateName);
                        using (RegistryKey command = open.CreateSubKey("command")) command.SetValue("", UpdateCommand(folder));
                    }
                }
            }
            catch (Exception error)
            {
                Log.Write("The link type for updates could not be made: " + error.Message);
            }
        }

        // "Reset Zevs password" in the Start menu; -Pause keeps its window open at the end
        void AddReset(RegistryKey entry, string folder, string icon, bool same)
        {
            string menu = Path.Combine(StartMenu, ResetLinkName);
            entry.SetValue("ZevsResetMenu", same ? entry.GetValue("ZevsResetMenu") as string ?? "" : "");
            string arguments = "-NoProfile -ExecutionPolicy Bypass -File \"" + Path.Combine(folder, ResetScript) + "\" -Pause";
            if (Link(menu, PowerShell(), folder, icon, arguments, "Reset Zevs password"))
                entry.SetValue("ZevsResetMenu", menu);
        }

        bool Link(string link, string target, string folder, string icon, string arguments = "", string description = "Start Zevs")
        {
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(link));
                Shortcut.Write(link, target, folder, icon, arguments, description);
                return true;
            }
            catch (Exception error)
            {
                // "Controlled folder access" of Windows protects the desktop, for one
                Log.Write("The icon " + link + " could not be made: " + error.Message);
                return false;
            }
        }

        public static string RestartCommand(string folder)
        {
            return "\"" + Path.Combine(Environment.SystemDirectory, "cmd.exe") + "\" /c \"\""
                + Path.Combine(folder, "Install Zevs.cmd") + "\"\"";
        }

        public bool RunAfterRestart(string folder)
        {
            string command = RestartCommand(folder);
            // Windows ignores a longer RunOnce entry
            if (command.Length > 260) return false;
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RunOnceKey)) key.SetValue(RunName, command);
            return true;
        }

        public void ForgetRestart()
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunOnceKey, true))
                if (key != null) key.DeleteValue(RunName, false);
        }
    }

    /// <summary>A .lnk file through the Windows interface that keeps every letter of a name.</summary>
    public static class Shortcut
    {
        [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
        class ShellLink { }

        [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
        interface IShellLinkW
        {
            void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder file, int size, IntPtr data, int flags);
            void GetIDList(out IntPtr list);
            void SetIDList(IntPtr list);
            void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
            void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
            void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder folder, int size);
            void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string folder);
            void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
            void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string text);
            void GetHotkey(out short key);
            void SetHotkey(short key);
            void GetShowCmd(out int show);
            void SetShowCmd(int show);
            void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder file, int size, out int index);
            void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string file, int index);
            void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, int reserved);
            void Resolve(IntPtr window, int flags);
            void SetPath([MarshalAs(UnmanagedType.LPWStr)] string file);
        }

        public static void Write(string link, string target, string folder, string icon, string arguments, string description)
        {
            IShellLinkW shell = (IShellLinkW)new ShellLink();
            shell.SetPath(target);
            shell.SetWorkingDirectory(folder);
            shell.SetIconLocation(icon, 0);
            shell.SetArguments(arguments);
            shell.SetDescription(description);
            ((IPersistFile)shell).Save(link, true);
        }

        /// <summary>The arguments of a shortcut (for the tests).</summary>
        public static string Arguments(string link)
        {
            IShellLinkW shell = (IShellLinkW)new ShellLink();
            ((IPersistFile)shell).Load(link, 0);
            StringBuilder text = new StringBuilder(1024);
            shell.GetArguments(text, text.Capacity);
            return text.ToString();
        }

        /// <summary>Target and working folder of a shortcut (for the tests).</summary>
        public static string[] Read(string link)
        {
            IShellLinkW shell = (IShellLinkW)new ShellLink();
            ((IPersistFile)shell).Load(link, 0);
            StringBuilder target = new StringBuilder(1024);
            StringBuilder folder = new StringBuilder(1024);
            shell.GetPath(target, target.Capacity, IntPtr.Zero, 4);
            shell.GetWorkingDirectory(folder, folder.Capacity);
            return new string[] { target.ToString(), folder.ToString() };
        }
    }

    public class Flow
    {
        public Payload Payload;
        public Machine Machine;
        public IInstaller Installer;
        public IEntries Entries;
        public Log Log;
        /// <summary>Asks the person whether setup goes on by itself after a restart.</summary>
        public Func<bool> AskGoOnAfterRestart;
        /// <summary>Asks whether a folder outside the person's own user folder is to be used.</summary>
        public Func<string, bool> AskOutsideProfile;
        public const string OthersCanChange = "Other people who use this computer can change files in this folder. Your own user folder is safer.";
        /// <summary>install.ps1 reads it and does not ask a second time.</summary>
        public const string FolderNote = "zevs-install.folder";
        /// <summary>Says what is going on.</summary>
        public Action<string> Say;
        /// <summary>/update: only a folder that holds Zevs already.</summary>
        public bool Update;
        public const string NoZevsThere = "There is no Zevs in this folder, so there is nothing to update. Run the setup file by itself to install Zevs.";

        /// <summary>The folder, or a Refusal when it may not be used for what was asked.</summary>
        public string Checked(string chosen)
        {
            string folder = Folders.Check(chosen, Machine);
            if (Update && !Payload.HoldsZevs(folder)) throw new Refusal(NoZevsThere);
            Payload.Inspect(folder);
            return folder;
        }

        public Outcome Run(string chosen, bool desktop)
        {
            Outcome outcome = new Outcome();
            string installLog = null;
            try
            {
                string folder = Checked(chosen);
                string note = Path.Combine(folder, FolderNote);
                bool outside = !Machine.Inside(folder, Machine.Profile) && !(File.Exists(note)
                    && String.Equals(File.ReadAllText(note).Trim(), folder, StringComparison.OrdinalIgnoreCase));
                if (outside && !AskOutsideProfile(folder))
                    throw new Refusal("Nothing was installed. Choose a folder in your own user folder, then press Try again.");
                Say("Putting Zevs into the folder ...");
                Payload.Unpack(folder, Log);
                if (outside) File.WriteAllText(note, folder + Environment.NewLine);
                Report report = new Report(folder);
                Say("The black window asks you questions. Answer there.");
                installLog = Path.Combine(folder, "zevs-install.log");
                int code = Installer.Run(folder);
                outcome = report.Judge(code, Payload.Version);
                Log.Write(String.Format(CultureInfo.InvariantCulture, "install.ps1 ended with {0}: {1}", code, outcome.Result));
                if (outcome.Result == Result.Failed) return Logged(outcome, installLog);
                // also before a restart: setup is not there any more when the installation finishes
                try
                {
                    Entries.ForgetRestart();
                    outcome.Menu = Entries.Add(folder, Payload.Version, desktop);
                }
                catch (Exception error)
                {
                    Log.Write("The Windows entries could not be made: " + error.Message);
                }
                if (outcome.Result == Result.Restart && AskGoOnAfterRestart())
                {
                    try
                    {
                        if (!Entries.RunAfterRestart(folder)) Log.Write("The path is too long to go on by itself.");
                        else outcome.GoesOn = true;
                    }
                    catch (Exception error) { Log.Write("RunOnce could not be written: " + error.Message); }
                }
            }
            catch (Refusal refusal)
            {
                Log.Write("Refused: " + refusal.Message);
                outcome.Result = Result.Failed;
                outcome.What = refusal.Message;
            }
            catch (Exception error)
            {
                Log.Write(error.ToString());
                outcome.Result = Result.Failed;
                outcome.What = "Setup stopped by an unexpected error: " + error.Message;
            }
            return Logged(outcome, installLog);
        }

        // once install.ps1 has run, its log in the folder holds the reason and Docker's lines
        Outcome Logged(Outcome outcome, string installLog)
        {
            outcome.LogPath = installLog != null && File.Exists(installLog) ? installLog : Log.Path;
            return outcome;
        }
    }
}
