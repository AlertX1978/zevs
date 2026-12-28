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
            string type = Value("protocolkey", key + "\\Classes\\zevs-update");
            if (!type.StartsWith(key + "\\") && !type.StartsWith("Software\\Classes\\zevs-update-test-"))
                throw new InvalidOperationException("not a test link type");
            entries.ProtocolKey = type;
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
            flow.Update = Value("update", "no") == "yes";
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

        static byte[] Bytes(string hex)
        {
            byte[] bytes = new byte[hex == "-" ? 0 : hex.Length / 2];
            for (int i = 0; i < bytes.Length; i++) bytes[i] = Convert.ToByte(hex.Substring(2 * i, 2), 16);
            return bytes;
        }

        static byte[][] Keys(string texts)
        {
            List<byte[]> keys = new List<byte[]>();
            foreach (string text in texts.Split(';')) keys.Add(Convert.FromBase64String(text));
            return keys.ToArray();
        }

        static void Pump(Func<bool> until)
        {
            for (int i = 0; i < 1200 && !until(); i++)
            {
                Application.DoEvents();
                System.Threading.Thread.Sleep(25);
            }
        }

        // the window before setup, against a stand-in for zevs.app on this computer
        static void RunNewest()
        {
            Application.EnableVisualStyles();
            Newest newest = new Newest();
            newest.Shop = values["shop"];
            newest.Own = values["own"];
            newest.Keys = Keys(values["keys"]);
            newest.Temp = values["fetch"];
            newest.AnswerSeconds = Int32.Parse(Value("seconds", "10"));
            newest.StallSeconds = Int32.Parse(Value("stall", "60"));
            if (Value("disk", "") == "full")
                newest.WritePart = delegate(Stream to, byte[] buffer, int count) { throw new IOException("There is not enough space on the disk."); };
            if (values.ContainsKey("hold"))
                newest.Written = delegate(string file)
                {
                    // as a virus scanner does with a new file
                    FileStream held = new FileStream(file, FileMode.Open, FileAccess.Read, FileShare.None);
                    System.Threading.Thread release = new System.Threading.Thread(delegate()
                    {
                        System.Threading.Thread.Sleep(Int32.Parse(values["hold"]));
                        held.Dispose();
                    });
                    release.IsBackground = true;
                    release.Start();
                };
            Options options = Options.Parse(values["commandline"].Split(new char[] { '\n' }, StringSplitOptions.RemoveEmptyEntries));
            using (OnePlace one = new OnePlace(values["mutex"]))
            using (NewestForm form = new NewestForm(newest, Newest.Arguments(options), one, 96))
            {
                Console.WriteLine("place " + one.Take());
                Console.WriteLine("second " + new OnePlace(values["mutex"]).Take());
                form.ShowInTaskbar = false;
                form.StartPosition = FormStartPosition.Manual;
                form.Location = new Point(-4000, -4000);
                bool closed = false;
                form.FormClosed += delegate { closed = true; };
                form.BeforeStart = delegate(Fetched fetched)
                {
                    Console.WriteLine("held " + fetched.File);
                    if (values.ContainsKey("beside")) File.WriteAllText(fetched.File + ".config", "<configuration/>");
                    if (!values.ContainsKey("tamper")) return;
                    Try("write", delegate { using (new FileStream(fetched.File, FileMode.Open, FileAccess.Write, FileShare.ReadWrite)) { } });
                    Try("delete", delegate { File.Delete(fetched.File); });
                    Try("rename", delegate { File.Move(fetched.File, fetched.File + ".old"); });
                    Try("folder", delegate { Directory.Move(fetched.Folder, fetched.Folder + "x"); });
                };
                Console.WriteLine("status " + form.Status.Text);
                form.Show();
                string clicks = Value("clicks", "");
                int clicked = 0;
                while (!closed)
                {
                    Pump(delegate { return closed || form.Retry.Visible || (form.Progress.Visible && clicks.StartsWith("cancel")); });
                    if (closed) break;
                    Console.WriteLine("status " + form.Status.Text.Replace("\n", " "));
                    string[] list = clicks.Split(',');
                    string next = clicked < list.Length ? list[clicked++] : "";
                    if (next == "cancel")
                    {
                        // some of the file has arrived
                        Pump(delegate { return form.Progress.Value > 0; });
                        Console.WriteLine("folders " + Directory.GetDirectories(newest.Temp).Length);
                        form.Stop.PerformClick();
                    }
                    else if (next == "retry")
                    {
                        Console.WriteLine("click " + form.Retry.Text);
                        Console.WriteLine("bar " + form.Progress.Value);
                        form.Retry.PerformClick();
                        Console.WriteLine("bar " + form.Progress.Value);
                        Pump(delegate { return !form.Retry.Visible || closed; });
                    }
                    else if (next == "own")
                    {
                        Console.WriteLine("click " + form.Own.Text);
                        form.Own.PerformClick();
                    }
                    else form.Close();
                }
                Console.WriteLine("choice " + form.Choice);
                if (form.Choice == Choice.HandedOver) Console.WriteLine("exit " + form.Wait());
                Console.WriteLine("folders " + Directory.GetDirectories(newest.Temp).Length);
            }
        }

        static void Try(string name, Action what)
        {
            try
            {
                what();
                Console.WriteLine(name + " done");
            }
            catch (IOException) { Console.WriteLine(name + " refused"); }
            catch (UnauthorizedAccessException) { Console.WriteLine(name + " refused"); }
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
            else if (command == "auto")
            {
                // the window of /update: nothing is clicked
                Application.EnableVisualStyles();
                Flow flow = NewFlow();
                FakeInstaller installer = new FakeInstaller();
                flow.Installer = installer;
                flow.Entries = Entries();
                using (SetupForm form = new SetupForm(flow, values["folder"], 96))
                {
                    form.ShowInTaskbar = false;
                    form.StartPosition = FormStartPosition.Manual;
                    form.Location = new Point(-4000, -4000);
                    Console.WriteLine("button " + form.Install.Text);
                    form.Show();
                    // without /update nothing happens: a short wait says so
                    int rounds = flow.Update ? 600 : 40;
                    for (int i = 0; i < rounds && !(form.Install.Enabled && form.Status.Text.Length > 0); i++)
                    {
                        Application.DoEvents();
                        System.Threading.Thread.Sleep(50);
                    }
                    Console.WriteLine("button " + form.Install.Text);
                    Console.WriteLine("status " + form.Status.Text.Replace("\n", " "));
                    Console.WriteLine("exit " + form.ExitCode);
                    Console.WriteLine("folder {0} {1} {2}", form.Folder.Enabled, form.Change.Enabled, form.DesktopIcon.Visible);
                }
            }
            else if (command == "verify")
            {
                foreach (string line in File.ReadAllLines(values["file"]))
                {
                    string[] part = line.Split(' ');
                    Console.WriteLine(Ed25519.Verify(Bytes(part[0]), Bytes(part[1]), Bytes(part[2])) ? "1" : "0");
                }
            }
            else if (command == "usable")
            {
                foreach (string hex in values["keys"].Split(' '))
                    Console.WriteLine(Ed25519.UsableKey(Bytes(hex)));
            }
            else if (command == "answer")
            {
                try
                {
                    Release release = Newest.Read(Convert.FromBase64String(values["body"]), Keys(values["keys"]));
                    Console.WriteLine("release {0} {1}", release.Version, release.Setup != null);
                    Console.WriteLine("newer " + (Newest.Compare(release.Version, values["own"]) > 0));
                    Offer offer = Newest.Offered(release);
                    Console.WriteLine("offer {0} {1} {2}", offer.Version, offer.Size, offer.Sha256);
                }
                catch (Unaccepted refused) { Console.WriteLine("refused " + refused.Reason); }
            }
            else if (command == "looks")
            {
                Options options = Options.Parse(values["commandline"].Split(new char[] { '\n' }, StringSplitOptions.RemoveEmptyEntries));
                Console.WriteLine(Program.Looks(options));
            }
            else if (command == "newest") RunNewest();
            else if (command == "newest-fits")
            {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Newest newest = new Newest();
                newest.Own = "10000.10000.10000";
                foreach (int dpi in new int[] { 96, 120, 144, 192 })
                    using (NewestForm form = new NewestForm(newest, "", null, dpi))
                    {
                        form.StartPosition = FormStartPosition.Manual;
                        form.Location = new Point(-4000, -4000);
                        form.ShowInTaskbar = false;
                        form.CreateControl();
                        Console.WriteLine("title " + form.Text);
                        foreach (string message in values["messages"].Split('|'))
                            foreach (string state in new string[] { "looking", "downloading", "failed" })
                            {
                                form.Display(state == "failed" ? NewestForm.Failed + "\n\n" + message : message,
                                    state == "downloading", state == "failed");
                                Size needed = TextRenderer.MeasureText(form.Status.Text, form.Status.Font,
                                    new Size(form.Status.Width, 0), TextFormatFlags.WordBreak);
                                if (needed.Height > form.Status.Height) Console.WriteLine("cut status " + dpi);
                                foreach (Button button in new Button[] { form.Retry, form.Own, form.Stop })
                                {
                                    if (button.Parent == null) continue;
                                    bool shown = state == "failed" ? button != form.Stop : button == form.Stop;
                                    if (!shown) continue;
                                    Size text = TextRenderer.MeasureText(button.Text, button.Font);
                                    if (text.Width > button.Width || text.Height > button.Height) Console.WriteLine("cut button " + dpi);
                                    if (button.Right > form.ClientSize.Width || button.Bottom > form.ClientSize.Height)
                                        Console.WriteLine("outside " + dpi);
                                }
                                Console.WriteLine("measured {0} {1}", dpi, state);
                            }
                    }
                // moved to a screen with another scaling: the message Windows sends then
                using (NewestForm form = new NewestForm(newest, "", null, 96))
                {
                    form.StartPosition = FormStartPosition.Manual;
                    form.Location = new Point(-4000, -4000);
                    form.ShowInTaskbar = false;
                    form.CreateControl();
                    form.Display(NewestForm.Failed, false, true);
                    Console.WriteLine("before {0} {1}", form.ClientSize.Width, form.Retry.Width);
                    IntPtr rect = System.Runtime.InteropServices.Marshal.AllocHGlobal(16);
                    int[] sides = { -4000, -4000, -3000, -3400 };
                    System.Runtime.InteropServices.Marshal.Copy(sides, 0, rect, 4);
                    object[] sent = { Message.Create(form.Handle, 0x02E0, new IntPtr(144 | (144 << 16)), rect) };
                    typeof(NewestForm).GetMethod("WndProc", System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Instance).Invoke(form, sent);
                    System.Runtime.InteropServices.Marshal.FreeHGlobal(rect);
                    Console.WriteLine("moved {0} {1}", form.ClientSize.Width, form.Retry.Width);
                }
            }
            else if (command == "arguments") Console.WriteLine(Shortcut.Arguments(values["link"]));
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
                    Console.WriteLine("title " + form.Text);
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
