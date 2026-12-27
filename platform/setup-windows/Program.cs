// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
//
// Zevs-Setup-<version>.exe [/folder="..."] [/unpackonly [/quiet]]
//   /folder="..."  the folder for Zevs (default: the folder "Zevs" in your user folder)
//   /unpackonly    only check and unpack the files: no shortcuts, no registry, no installer
//   /quiet         with /unpackonly: no window at all
// Exit code: 0 done (or a restart is needed), 1 refused, failed or closed without installing, 2 wrong command line.
// The log is %TEMP%\zevs-setup.log; what install.ps1 did is in zevs-install.log in the folder.
using System;
using System.IO;
using System.Threading;
using System.Windows.Forms;

namespace ZevsSetup
{
    public class Options
    {
        public string Folder;
        public bool UnpackOnly;
        public bool Quiet;

        /// <summary>null for a command line that is not understood.</summary>
        public static Options Parse(string[] arguments)
        {
            Options options = new Options();
            foreach (string argument in arguments)
            {
                if (argument.Equals("/unpackonly", StringComparison.OrdinalIgnoreCase)) options.UnpackOnly = true;
                else if (argument.Equals("/quiet", StringComparison.OrdinalIgnoreCase)) options.Quiet = true;
                else if (argument.StartsWith("/folder=", StringComparison.OrdinalIgnoreCase))
                    // "C:\x\" arrives with a quote at its end
                    options.Folder = argument.Substring(8).Trim('"');
                else return null;
            }
            return options.Quiet && !options.UnpackOnly ? null : options;
        }
    }

    public static class Program
    {
        const string Usage = "Zevs-Setup [/folder=\"...\"] [/unpackonly [/quiet]]";

        public static byte[] Resource(string name)
        {
            using (Stream from = typeof(Program).Assembly.GetManifestResourceStream(name))
            using (MemoryStream to = new MemoryStream())
            {
                from.CopyTo(to);
                return to.ToArray();
            }
        }

        [STAThread]
        public static int Main(string[] arguments)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Options options = Options.Parse(arguments);
            if (options == null)
            {
                MessageBox.Show(Usage, "Zevs Setup");
                return 2;
            }
            Log log = new Log();
            log.Write("Zevs Setup " + BuildInfo.Version);
            try
            {
                Flow flow = new Flow();
                flow.Payload = new Payload(Resource("payload.zip"), BuildInfo.Sha256, BuildInfo.Version);
                flow.Machine = new Machine();
                flow.Log = log;
                string folder = options.Folder ?? flow.Machine.DefaultFolder();
                if (options.UnpackOnly) return UnpackOnly(flow, folder, options.Quiet);
                int result;
                bool first;
                using (Mutex one = new Mutex(true, "Local\\ZevsSetup", out first))
                {
                    if (!first)
                    {
                        MessageBox.Show("Zevs Setup is running already.", "Zevs Setup");
                        return 1;
                    }
                    WindowsEntries entries = new WindowsEntries();
                    entries.Icon = Resource("zevs.ico");
                    entries.HelperScript = Resource(WindowsEntries.Helper);
                    entries.StarterScript = Resource(WindowsEntries.Starter);
                    entries.Log = log;
                    // an update goes where Zevs is, unless a folder was named
                    if (options.Folder == null) folder = entries.InstalledFolder() ?? folder;
                    flow.Entries = entries;
                    flow.Installer = new ConsoleInstaller();
                    flow.Payload.Verify();
                    using (SetupForm form = new SetupForm(flow, folder, 0))
                    {
                        Application.Run(form);
                        result = form.ExitCode;
                    }
                }
                return result;
            }
            catch (Exception error)
            {
                log.Write(error.ToString());
                if (!options.Quiet) MessageBox.Show(error.Message, "Zevs Setup", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
        }

        static int UnpackOnly(Flow flow, string chosen, bool quiet)
        {
            string message;
            int code = 0;
            try
            {
                string folder = Folders.Check(chosen, flow.Machine);
                if (flow.Machine.InCloud(folder)) flow.Log.Write("Note: this folder is copied to the cloud.");
                flow.Payload.Unpack(folder, flow.Log);
                message = "The files of Zevs are in " + folder;
            }
            catch (Refusal refusal)
            {
                flow.Log.Write("Refused: " + refusal.Message);
                message = refusal.Message;
                code = 1;
            }
            if (!quiet) MessageBox.Show(message, "Zevs Setup");
            return code;
        }
    }
}
