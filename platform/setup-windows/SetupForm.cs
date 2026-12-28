// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
// The one window. It places its controls itself, so that it is right at every scaling.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace ZevsSetup
{
    public class SetupForm : Form
    {
        const int DesignWidth = 560;
        const int Edge = 32;

        readonly Flow flow;
        readonly string licence;

        readonly Color back, field, text, soft, accent, accentText, line;

        readonly Label title = new Label();
        readonly Label version = new Label();
        readonly Label steps = new Label();
        readonly Label needs = new Label();
        readonly Label folderLabel = new Label();
        public readonly TextBox Folder = new TextBox();
        public readonly Button Change = new Button();
        readonly Label cloud = new Label();
        public readonly CheckBox DesktopIcon = new CheckBox();
        public readonly Button Install = new Button();
        public readonly Label Status = new Label();
        readonly Label risk = new Label();
        public readonly LinkLabel Licence = new LinkLabel();

        int dpi = 96;
        bool busy;
        bool finished;
        // what Program returns: 0 only for an installation that got through
        public int ExitCode = 1;
        // a scaling given by a test: the window is then not cut to this screen
        readonly bool forced;

        [DllImport("dwmapi.dll")]
        static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int value, int size);

        [DllImport("user32.dll")]
        static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int width, int height, uint flags);

        [StructLayout(LayoutKind.Sequential)]
        struct Rect { public int Left, Top, Right, Bottom; }

        public SetupForm(Flow flow, string folder, int forcedDpi)
        {
            this.flow = flow;
            licence = flow.Payload.ReadText("COPYRIGHT") + "\n" + flow.Payload.ReadText("LICENSE");

            bool contrast = SystemInformation.HighContrast;
            back = contrast ? SystemColors.Window : Color.FromArgb(0x0a, 0x0c, 0x0f);
            field = contrast ? SystemColors.Window : Color.FromArgb(0x15, 0x1a, 0x20);
            text = contrast ? SystemColors.WindowText : Color.FromArgb(0xec, 0xef, 0xf3);
            soft = contrast ? SystemColors.WindowText : Color.FromArgb(0xb3, 0xbb, 0xc7);
            accent = contrast ? SystemColors.Highlight : Color.FromArgb(0xf7, 0xa8, 0x23);
            accentText = contrast ? SystemColors.HighlightText : Color.FromArgb(0x0a, 0x0c, 0x0f);
            line = contrast ? SystemColors.WindowText : Color.FromArgb(0x3b, 0x47, 0x57);

            Text = BuildInfo.Title;
            AutoScaleMode = AutoScaleMode.None;
            FormBorderStyle = FormBorderStyle.FixedSingle;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = back;
            ForeColor = text;
            using (Stream icon = typeof(SetupForm).Assembly.GetManifestResourceStream("zevs.ico"))
                if (icon != null) Icon = new Icon(icon);

            title.Text = "Zevs Strategy Lab and Trader";
            title.ForeColor = accent;
            version.Text = (flow.Update ? "Update to version " : "Version ") + flow.Payload.Version + ", free version"
                + (BuildInfo.TestFile ? ". Test file, not a release." : "");
            version.ForeColor = soft;
            steps.Text = "1. Setup puts Zevs in a folder.\n2. It installs Docker Desktop if it is missing. It asks first.\n3. Zevs starts in your browser.";
            needs.Text = "You need 8 GB of memory, 10 GB of free disk and internet access.";
            needs.ForeColor = soft;
            folderLabel.Text = "&Folder for Zevs";
            Folder.Text = folder;
            Folder.AccessibleName = "Folder for Zevs";
            Folder.BorderStyle = BorderStyle.FixedSingle;
            Folder.BackColor = field;
            Folder.ForeColor = text;
            Folder.TextChanged += delegate { ShowCloud(); };
            Change.Text = "C&hange";
            Change.AccessibleName = "Change the folder";
            Style(Change, field, text, line);
            Change.Click += delegate { ChooseFolder(); };
            cloud.Text = "This folder is copied to the cloud, with your keys. Better choose another one.";
            cloud.ForeColor = accent;
            DesktopIcon.Text = "Put a Zevs icon on the &desktop";
            DesktopIcon.AccessibleName = "Put a Zevs icon on the desktop";
            DesktopIcon.Checked = true;
            Install.Text = flow.Update ? "&Update" : "&Install";
            Install.AccessibleName = Install.Text.Replace("&", "");
            Style(Install, accent, accentText, accent);
            Install.Click += delegate { Begin(); };
            Status.ForeColor = text;
            Status.AccessibleRole = AccessibleRole.StatusBar;
            risk.Text = "Trading can lose money, all of it. Paper trading, with simulated money, is the default.";
            risk.ForeColor = soft;
            Licence.Text = "Licence: AGPL-3.0-only";
            Licence.AccessibleName = "Read the licence, AGPL-3.0-only";
            Licence.LinkColor = accent;
            Licence.ActiveLinkColor = text;
            Licence.LinkClicked += delegate { ShowLicence(); };

            Control[] order = { title, version, steps, needs, folderLabel, Folder, Change, cloud, DesktopIcon, Install, Status, risk, Licence };
            for (int i = 0; i < order.Length; i++)
            {
                order[i].TabIndex = i;
                Controls.Add(order[i]);
            }
            AcceptButton = Install;
            ActiveControl = Install;
            if (flow.Update)
            {
                // the folder is the one of the installed Zevs; an icon that is not there is not made again
                Folder.Enabled = Change.Enabled = false;
                DesktopIcon.Checked = DesktopIcon.Visible = false;
            }

            forced = forcedDpi > 0;
            if (forced) dpi = forcedDpi;
            else using (Graphics graphics = Graphics.FromHwnd(IntPtr.Zero)) dpi = (int)graphics.DpiX;
            Arrange();
        }

        void Style(Button button, Color fill, Color fore, Color border)
        {
            button.FlatStyle = FlatStyle.Flat;
            button.BackColor = fill;
            button.ForeColor = fore;
            button.FlatAppearance.BorderColor = border;
            button.FlatAppearance.BorderSize = 2;
            // the keyboard focus is seen
            button.Enter += delegate { button.FlatAppearance.BorderColor = text; };
            button.Leave += delegate { button.FlatAppearance.BorderColor = border; };
        }

        int S(int value) { return (int)Math.Round(value * dpi / 96.0); }

        Font Sized(int pixels, FontStyle style)
        {
            return new Font("Segoe UI", S(pixels), style, GraphicsUnit.Pixel);
        }

        int Put(Control control, int y, int width, int gap)
        {
            Size size = TextRenderer.MeasureText(control.Text, control.Font, new Size(width, 0), TextFormatFlags.WordBreak);
            control.SetBounds(S(Edge), y, width, size.Height + S(4));
            return control.Bottom + gap;
        }

        void Arrange()
        {
            // placed without scrolling; scrolling is switched on below only for a screen that is too small
            AutoScrollPosition = Point.Empty;
            AutoScroll = false;
            SuspendLayout();
            Font body = Sized(15, FontStyle.Regular);
            Font = body;
            title.Font = Sized(26, FontStyle.Bold);
            Install.Font = Sized(18, FontStyle.Bold);
            int width = S(DesignWidth - 2 * Edge);
            int y = S(24);
            y = Put(title, y, width, S(0));
            y = Put(version, y, width, S(18));
            y = Put(steps, y, width, S(10));
            y = Put(needs, y, width, S(18));
            y = Put(folderLabel, y, width, S(4));
            int button = S(96);
            int height = Math.Max(Folder.PreferredHeight, S(34));
            Folder.SetBounds(S(Edge), y + (height - Folder.PreferredHeight) / 2, width - button - S(8), Folder.PreferredHeight);
            Change.SetBounds(S(Edge) + width - button, y, button, height);
            y += height + S(4);
            y = Put(cloud, y, width, S(4));
            DesktopIcon.SetBounds(S(Edge), y, width, S(28));
            y = DesktopIcon.Bottom + S(14);
            Install.SetBounds(S(Edge), y, width, S(48));
            y = Install.Bottom + S(10);
            // room for the longest message
            Status.SetBounds(S(Edge), y, width, S(130));
            y = Status.Bottom + S(6);
            y = Put(risk, y, width, S(8));
            y = Put(Licence, y, width, S(16));
            ResumeLayout();
            ShowCloud();
            int screen = Screen.FromControl(this).WorkingArea.Height - (Height - ClientSize.Height);
            int client = forced ? y : Math.Min(y, screen);
            bool small = client < y;
            ClientSize = new Size(S(DesignWidth) + (small ? SystemInformation.VerticalScrollBarWidth : 0), client);
            AutoScrollMinSize = small ? new Size(0, y) : Size.Empty;
            AutoScroll = small;
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            if (!SystemInformation.HighContrast)
            {
                int dark = 1;
                try { DwmSetWindowAttribute(Handle, 20, ref dark, sizeof(int)); }
                catch (DllNotFoundException) { }
            }
        }

        protected override void WndProc(ref Message message)
        {
            // WM_DPICHANGED: the window was moved to a screen with another scaling
            if (message.Msg == 0x02E0)
            {
                dpi = (int)(message.WParam.ToInt64() & 0xffff);
                Rect to = (Rect)Marshal.PtrToStructure(message.LParam, typeof(Rect));
                SetWindowPos(Handle, IntPtr.Zero, to.Left, to.Top, to.Right - to.Left, to.Bottom - to.Top, 0x0014);
                Arrange();
                return;
            }
            base.WndProc(ref message);
        }

        // /update: begins without a click
        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            if (flow.Update) BeginInvoke(new Action(Begin));
        }

        void ShowCloud()
        {
            cloud.Visible = flow.Machine.InCloud(Folder.Text.Trim());
        }

        void ChooseFolder()
        {
            using (FolderBrowserDialog dialog = new FolderBrowserDialog())
            {
                dialog.Description = "Choose the folder for Zevs";
                if (dialog.ShowDialog(this) == DialogResult.OK) Folder.Text = Suggest(dialog.SelectedPath);
            }
        }

        /// <summary>A folder with other things in it gets a folder "Zevs" of its own inside.</summary>
        public string Suggest(string chosen)
        {
            try
            {
                flow.Payload.Inspect(Folders.Check(chosen, flow.Machine));
                return chosen;
            }
            catch (Refusal) { return Path.Combine(chosen, "Zevs"); }
            catch (IOException) { return chosen; }
            catch (UnauthorizedAccessException) { return chosen; }
        }

        void ShowLicence()
        {
            using (Form window = new Form())
            {
                window.Text = "Licence of Zevs";
                window.StartPosition = FormStartPosition.CenterParent;
                window.ClientSize = new Size(S(640), S(520));
                window.MinimizeBox = false;
                window.Icon = Icon;
                TextBox box = new TextBox();
                box.Multiline = true;
                box.ReadOnly = true;
                box.ScrollBars = ScrollBars.Vertical;
                box.Dock = DockStyle.Fill;
                box.Font = Sized(13, FontStyle.Regular);
                box.BackColor = field;
                box.ForeColor = text;
                box.Text = licence.Replace("\r\n", "\n").Replace("\n", "\r\n");
                box.AccessibleName = "Licence text";
                box.Select(0, 0);
                window.Controls.Add(box);
                window.KeyPreview = true;
                window.KeyDown += delegate(object sender, KeyEventArgs e) { if (e.KeyCode == Keys.Escape) window.Close(); };
                window.ShowDialog(this);
            }
        }

        void Say(string message)
        {
            if (InvokeRequired) { Post(delegate { Say(message); }); return; }
            Status.Text = message;
            Status.AccessibleName = message;
        }

        // from the working thread; the window may be gone (Windows shutting down)
        void Post(Action action)
        {
            try
            {
                if (!IsDisposed && IsHandleCreated) BeginInvoke(action);
            }
            catch (InvalidOperationException) { }
        }

        bool AskRestart()
        {
            if (IsDisposed || !IsHandleCreated) return false;
            return (bool)Invoke(new Func<bool>(delegate
            {
                // the black window is still open, and on top
                Activate();
                return MessageBox.Show(this,
                    "Windows must restart once to finish the installation. That is normal. Setup does not restart it for you.\n\nShould setup go on by itself after you restart?",
                    Text, MessageBoxButtons.YesNo, MessageBoxIcon.Question) == DialogResult.Yes;
            }));
        }

        bool AskOutsideProfile(string folder)
        {
            if (IsDisposed || !IsHandleCreated) return false;
            return (bool)Invoke(new Func<bool>(delegate
            {
                return MessageBox.Show(this, Flow.OthersCanChange + "\n\nGo on in this folder?", Text,
                    MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes;
            }));
        }

        public static string Words(Outcome outcome)
        {
            const string Password = " If you have no password of your own yet, choose it on the page that opens.";
            switch (outcome.Result)
            {
                case Result.Done:
                    return "Zevs is installed and runs in your browser. Next time "
                        + (outcome.Menu ? "open Zevs in the Start menu." : "double-click Start Zevs.cmd in the Zevs folder.")
                        + Password;
                case Result.DoneWithWarning:
                    return "Zevs is installed, but the black window had a warning. Open Monitor in Zevs and look."
                        + (outcome.Menu ? "" : " To start Zevs, double-click Start Zevs.cmd in the Zevs folder.")
                        + Password;
                case Result.Restart:
                    string open = outcome.Menu ? "open Zevs in the Start menu." : "double-click Install Zevs.cmd in the Zevs folder.";
                    const string Restart = "Restart the computer (Restart, not Shut down)";
                    return outcome.GoesOn
                        ? Restart + ". Setup then goes on by itself. If no black window opens, " + open
                        : Restart + ", then " + open;
                default:
                    if (outcome.What.Length == 0)
                        return "The installation did not finish. Press Try again, and read the black window.";
                    string fix = outcome.Fix.Replace("double-click here again", "press Try again")
                        .Replace("Double-click again", "Press Try again").Replace("double-click again", "press Try again");
                    return (outcome.What + " " + fix).Trim();
            }
        }

        void Begin()
        {
            if (finished) { Close(); return; }
            string chosen = Folder.Text;
            try
            {
                chosen = flow.Checked(chosen);
            }
            catch (Refusal refusal) { Say(refusal.Message); return; }
            catch (IOException error) { Say(error.Message); return; }
            catch (UnauthorizedAccessException error) { Say(error.Message); return; }
            if (flow.Machine.InCloud(chosen) && MessageBox.Show(this,
                "This folder is copied to the cloud. The file with your exchange keys would be copied too.\n\nUse it anyway?",
                Text, MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                return;
            bool desktop = DesktopIcon.Checked;
            Busy(true);
            flow.Say = Say;
            flow.AskGoOnAfterRestart = AskRestart;
            flow.AskOutsideProfile = AskOutsideProfile;
            Thread work = new Thread(delegate()
            {
                Outcome outcome = flow.Run(chosen, desktop);
                Post(delegate { Finished(outcome); });
            });
            // closing the window at a shutdown of Windows ends setup
            work.IsBackground = true;
            work.SetApartmentState(ApartmentState.STA);
            work.Start();
        }

        void Busy(bool now)
        {
            busy = now;
            Install.Enabled = !now;
            Folder.Enabled = Change.Enabled = DesktopIcon.Enabled = !now && !flow.Update;
        }

        public void Finished(Outcome outcome)
        {
            Busy(false);
            finished = outcome.Result != Result.Failed;
            ExitCode = finished ? 0 : 1;
            Activate();
            Install.Text = finished ? "&Close" : "&Try again";
            Install.AccessibleName = Install.Text.Replace("&", "");
            if (finished) Folder.Enabled = Change.Enabled = DesktopIcon.Enabled = false;
            Say(Words(outcome) + (finished ? "" : "\nLog: " + outcome.LogPath));
            Install.Focus();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (busy && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Say("Setup is still working. Finish in the black window, or close that window first.");
            }
            base.OnFormClosing(e);
        }
    }
}
