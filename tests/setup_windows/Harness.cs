// Test front end for the classes of Zevs Setup. SPDX-License-Identifier: AGPL-3.0-only
// Nothing real is touched: the installer is a fake, the registry key and the folders are given by the test.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Text;
using System.Windows.Forms;

namespace ZevsSetup
{
    public class FakeInstaller : IInstaller
    {
        public int Code;
        public string Log = "";
        public string State = "";

        public int Run(string folder)
        {
            Console.WriteLine("installer ran");
            if (Log.Length > 0) File.AppendAllText(Path.Combine(folder, "zevs-install.log"), Log, Encoding.UTF8);
            if (State.Length > 0) File.WriteAllText(Path.Combine(folder, "zevs-install.state"), State);
            return Code;
        }
    }

    public static class Harness
    {
        static Dictionary<string, string> values;

        static string Value(string name, string other)
        {
            string found;
            return values.TryGetValue(name, out found) ? found : other;
        }

        static Machine Computer()
        {
            Machine machine = new Machine();
            machine.Profile = Value("profile", machine.Profile);
            machine.LocalData = Value("localdata", machine.LocalData);
            if (values.ContainsKey("cloud")) machine.CloudFolders = new string[] { values["cloud"] };
            if (values.ContainsKey("drive"))
            {
                DriveType type = (DriveType)Enum.Parse(typeof(DriveType), values["drive"]);
                machine.DriveTypeOf = delegate(string root) { return type; };
            }
            return machine;
        }

        static WindowsEntries Entries()
        {
            WindowsEntries entries = new WindowsEntries();
            string key = values["key"];
            if (!key.StartsWith("Software\\ZevsSetupTest\\")) throw new InvalidOperationException("not a test key");
            entries.UninstallKey = key + "\\Uninstall";
            entries.RunOnceKey = key + "\\RunOnce";
            entries.StartMenu = values["startmenu"];
            entries.Desktop = values["desktop"];
            entries.Icon = Program.Resource("zevs.ico");
            entries.HelperScript = Program.Resource(WindowsEntries.Helper);
            entries.StarterScript = Program.Resource(WindowsEntries.Starter);
            return entries;
        }

        static Flow NewFlow()
        {
            Flow flow = new Flow();
            flow.Payload = new Payload(Program.Resource("payload.zip"), BuildInfo.Sha256, BuildInfo.Version);
            flow.Machine = Computer();
            flow.Log = new Log();
            flow.Say = delegate(string text) { Console.WriteLine("say " + text); };
            flow.AskGoOnAfterRestart = delegate
            {
                Console.WriteLine("asked");
                return Value("answer", "no") == "yes";
            };
            flow.AskOutsideProfile = delegate
            {
                Console.WriteLine("asked outside");
                return Value("outside", "no") == "yes";
            };
            return flow;
        }

        [STAThread]
        public static int Main(string[] arguments)
        {
            Console.OutputEncoding = new UTF8Encoding(false);
            // one value per line in the file named first; the command is the second argument
            values = new Dictionary<string, string>();
            foreach (string line in File.ReadAllLines(arguments[0], Encoding.UTF8))
            {
                int at = line.IndexOf('=');
                values[line.Substring(0, at)] = line.Substring(at + 1).Replace("\\n", "\n").Replace("\\b", "\\");
            }
            string command = arguments[1];
            if (command == "check")
            {
                try
                {
                    Console.WriteLine("ok " + Folders.Check(values["folder"], Computer()));
                }
                catch (Refusal refusal) { Console.WriteLine("refused " + refusal.Message); }
            }
            else if (command == "options")
            {
                foreach (string line in values["cases"].Split('|'))
                    Console.WriteLine(Options.Parse(line.Split(' ')) != null);
            }
            else if (command == "default") Console.WriteLine(Computer().DefaultFolder());
            else if (command == "flow")
            {
                Flow flow = NewFlow();
                FakeInstaller installer = new FakeInstaller();
                installer.Code = Int32.Parse(Value("code", "0"));
                installer.Log = Value("log", "");
                installer.State = Value("state", "");
                flow.Installer = installer;
                flow.Entries = Entries();
                Outcome outcome = flow.Run(values["folder"], Value("icon", "yes") == "yes");
                Console.WriteLine("result " + outcome.Result);
                Console.WriteLine("log " + outcome.LogPath);
                Console.WriteLine("words " + SetupForm.Words(outcome));
            }
            else if (command == "click")
            {
                // the Install button of the window, with the fake installer
                Application.EnableVisualStyles();
                Flow flow = NewFlow();
                FakeInstaller installer = new FakeInstaller();
                installer.Code = Int32.Parse(Value("code", "0"));
                flow.Installer = installer;
                flow.Entries = Entries();
                using (SetupForm form = new SetupForm(flow, values["folder"], 96))
                {
                    form.ShowInTaskbar = false;
                    form.StartPosition = FormStartPosition.Manual;
                    form.Location = new Point(-4000, -4000);
                    form.Show();
                    form.Install.PerformClick();
                    // the button is off while setup works; a refusal is said at once
                    for (int i = 0; i < 600 && !(form.Install.Enabled && form.Status.Text.Length > 0); i++)
                    {
                        Application.DoEvents();
                        System.Threading.Thread.Sleep(50);
                    }
                    Console.WriteLine("button " + form.Install.Text);
                    Console.WriteLine("status " + form.Status.Text.Replace("\n", " "));
                    Console.WriteLine("exit " + form.ExitCode);
                }
            }
            else if (command == "console")
            {
                ConsoleInstaller installer = new ConsoleInstaller();
                installer.Window = false;
                // "pause" keeps waiting, as long as nobody presses a key
                installer.Hold = true;
                string ready = Path.Combine(values["folder"], "ready.txt");
                System.Threading.Thread killer = null;
                if (values.ContainsKey("kill"))
                    installer.Started = delegate(Process process)
                    {
                        // ends the black window as its X does, once install.ps1 has come this far
                        killer = new System.Threading.Thread(delegate()
                        {
                            for (int i = 0; i < 1200 && !File.Exists(ready); i++) System.Threading.Thread.Sleep(50);
                            ProcessStartInfo kill = new ProcessStartInfo("taskkill", "/t /f /pid " + process.Id);
                            kill.UseShellExecute = false;
                            kill.CreateNoWindow = true;
                            kill.RedirectStandardOutput = true;
                            Process.Start(kill).WaitForExit();
                        });
                        killer.Start();
                    };
                Report report = new Report(values["folder"]);
                int code = installer.Run(values["folder"]);
                // on a line of its own, after what "pause" wrote
                Console.WriteLine();
                Console.WriteLine("code " + code);
                Console.WriteLine("alive " + !installer.Running.HasExited);
                Console.WriteLine("result " + report.Judge(code, "1.0.0").Result);
                Console.WriteLine("left " + File.Exists(Path.Combine(values["folder"], ConsoleInstaller.CodeFile)));
                if (!installer.Running.HasExited) installer.Running.StandardInput.Close();
                installer.Running.WaitForExit(30000);
                if (killer != null) killer.Join();
            }
            else if (command == "proposed") Console.WriteLine(Entries().InstalledFolder() ?? "-");
            else if (command == "move")
            {
                Payload.Patiently(delegate { File.Move(values["from"], values["to"]); });
                Console.WriteLine("moved");
            }
            else if (command == "fits")
            {
                // every message of install.ps1 in the status area, at every scaling
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                foreach (int dpi in new int[] { 96, 120, 144, 192 })
                    using (SetupForm form = new SetupForm(NewFlow(), "Z", dpi))
                    {
                        form.StartPosition = FormStartPosition.Manual;
                        form.Location = new Point(-4000, -4000);
                        form.ShowInTaskbar = false;
                        form.Show();
                        foreach (string line in values["messages"].Split('\n'))
                        {
                            Outcome outcome = new Outcome();
                            outcome.Result = Result.Failed;
                            outcome.What = line.Split('|')[0];
                            outcome.Fix = line.Split('|')[1];
                            outcome.LogPath = values["logpath"];
                            form.Finished(outcome);
                            Size needed = TextRenderer.MeasureText(form.Status.Text, form.Status.Font,
                                new Size(form.Status.Width, 0), TextFormatFlags.WordBreak);
                            if (needed.Height > form.Status.Height)
                                Console.WriteLine("cut {0} {1}/{2} {3}", dpi, needed.Height, form.Status.Height, outcome.What);
                        }
                        // the longest words after a success and before a restart
                        foreach (Result result in new Result[] { Result.Done, Result.DoneWithWarning, Result.Restart })
                            foreach (bool made in new bool[] { true, false })
                            {
                                Outcome outcome = new Outcome();
                                outcome.Result = result;
                                outcome.Menu = made;
                                outcome.GoesOn = result == Result.Restart;
                                form.Finished(outcome);
                                Size needed = TextRenderer.MeasureText(form.Status.Text, form.Status.Font,
                                    new Size(form.Status.Width, 0), TextFormatFlags.WordBreak);
                                if (needed.Height > form.Status.Height)
                                    Console.WriteLine("cut {0} {1}/{2} {3}", dpi, needed.Height, form.Status.Height, result);
                            }
                        Console.WriteLine("measured " + dpi);
                    }
            }
            else if (command == "link")
            {
                foreach (string part in Shortcut.Read(values["link"])) Console.WriteLine(part);
            }
            else if (command == "restart") Console.WriteLine(Entries().RunAfterRestart(values["folder"]));
            else if (command == "suggest")
            {
                Application.EnableVisualStyles();
                using (SetupForm form = new SetupForm(NewFlow(), "", 96)) Console.WriteLine(form.Suggest(values["folder"]));
            }
            else if (command == "picture")
            {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Flow flow = NewFlow();
                using (SetupForm form = new SetupForm(flow, values["folder"], Int32.Parse(values["dpi"])))
                {
                    form.StartPosition = FormStartPosition.Manual;
                    form.Location = new Point(-4000, -4000);
                    form.ShowInTaskbar = false;
                    form.Show();
                    if (values.ContainsKey("outcome"))
                    {
                        Outcome outcome = new Outcome();
                        outcome.Result = (Result)Enum.Parse(typeof(Result), values["outcome"]);
                        outcome.What = Value("what", "");
                        outcome.Fix = Value("fix", "");
                        outcome.Menu = true;
                        outcome.LogPath = Value("logpath", "");
                        form.Finished(outcome);
                    }
                    Application.DoEvents();
                    using (Bitmap picture = new Bitmap(form.Width, form.Height))
                    {
                        form.DrawToBitmap(picture, new Rectangle(0, 0, form.Width, form.Height));
                        picture.Save(values["png"], ImageFormat.Png);
                    }
                    // every control is inside the window and says something to a screen reader
                    foreach (Control control in form.Controls)
                    {
                        Rectangle place = control.Bounds;
                        bool outside = form.VerticalScroll.Visible || place.Right > form.ClientSize.Width || place.Bottom > form.ClientSize.Height
                            || place.Left < 0 || place.Top < 0;
                        string name = String.IsNullOrEmpty(control.AccessibleName) ? control.Text : control.AccessibleName;
                        // a label whose text needs more room than it was given
                        bool cut = false;
                        if (control is Label && control != form.Status && control.Text.Length > 0)
                        {
                            Size needed = TextRenderer.MeasureText(control.Text, control.Font, new Size(control.Width, 0), TextFormatFlags.WordBreak);
                            cut = needed.Height > control.Height || needed.Width > control.Width;
                        }
                        if (control == form.Status && control.Text.Length > 0)
                        {
                            Size needed = TextRenderer.MeasureText(control.Text, control.Font, new Size(control.Width, 0), TextFormatFlags.WordBreak);
                            cut = needed.Height > control.Height;
                        }
                        Console.WriteLine("{0}|{1}|{2}|{3}|{4}", control.GetType().Name, control.TabIndex, outside, cut, name.Replace("\n", " "));
                    }
                }
            }
            else return 2;
            return 0;
        }
    }
}
