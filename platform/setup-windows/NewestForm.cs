// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
// The window before the setup window: it looks for the newest version, fetches it and hands over to it.
// Nothing on the computer is changed here but a file in the temporary folder.
using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace ZevsSetup
{
    public enum Choice { Cancelled, ThisFile, HandedOver }

    /// <summary>
    /// Only one "Zevs Setup" at a time. A second one sees the name as long as anybody holds it open, so to
    /// hand over the place is closed, not only released.
    /// </summary>
    public sealed class OnePlace : IDisposable
    {
        readonly string name;
        Mutex held;

        public OnePlace(string name)
        {
            this.name = name;
        }

        /// <summary>False when another one has the place.</summary>
        public bool Take()
        {
            bool first;
            held = new Mutex(true, name, out first);
            if (!first) Dispose();
            return first;
        }

        public void Dispose()
        {
            // closing is enough: the name is gone with its last holder
            if (held != null) held.Close();
            held = null;
        }
    }

    public class NewestForm : Form
    {
        const int DesignWidth = 560;
        const int Edge = 32;
        public const string Looking = "Looking for the newest version of Zevs...";
        public const string Failed = "Setup could not get the newest version from zevs.app.";

        readonly Newest newest;
        readonly string arguments;
        readonly OnePlace only;

        public readonly Label Status = new Label();
        public readonly ProgressBar Progress = new ProgressBar();
        public readonly Button Retry = new Button();
        public readonly Button Own = new Button();
        public readonly Button Stop = new Button();

        public Choice Choice = Choice.Cancelled;
        public Process Child;
        public Fetched Fetched;
        /// <summary>For the tests: just before the checked file is started.</summary>
        public Action<Fetched> BeforeStart;
        Thread work;
        int dpi = 96;
        readonly Color back, field, text, accent, accentText, line;
        // what is shown, to lay it out again on a screen with another scaling
        string shown;
        bool fetching, gaveUp;

        [DllImport("user32.dll")]
        static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int width, int height, uint flags);

        [StructLayout(LayoutKind.Sequential)]
        struct Rect { public int Left, Top, Right, Bottom; }

        public NewestForm(Newest newest, string arguments, OnePlace only, int forcedDpi)
        {
            this.newest = newest;
            this.arguments = arguments;
            this.only = only;
            bool contrast = SystemInformation.HighContrast;
            back = contrast ? SystemColors.Window : Color.FromArgb(0x0a, 0x0c, 0x0f);
            field = contrast ? SystemColors.Window : Color.FromArgb(0x15, 0x1a, 0x20);
            text = contrast ? SystemColors.WindowText : Color.FromArgb(0xec, 0xef, 0xf3);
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
            using (Stream icon = typeof(NewestForm).Assembly.GetManifestResourceStream("zevs.ico"))
                if (icon != null) Icon = new Icon(icon);

            Status.AccessibleRole = AccessibleRole.StatusBar;
            Progress.AccessibleName = "Download";
            Retry.Text = "&Try again";
            Own.Text = "&Install version " + newest.Own + " from this file";
            Stop.Text = "&Cancel";
            Style(Retry, accent, accentText, accent);
            Style(Own, field, text, line);
            Style(Stop, field, text, line);
            Retry.Click += delegate { Begin(); };
            Own.Click += delegate
            {
                Choice = Choice.ThisFile;
                Close();
            };
            Stop.Click += delegate { Close(); };
            Control[] order = { Status, Progress, Retry, Own, Stop };
            for (int i = 0; i < order.Length; i++)
            {
                order[i].TabIndex = i;
                Controls.Add(order[i]);
            }
            if (forcedDpi > 0) dpi = forcedDpi;
            else using (Graphics graphics = Graphics.FromHwnd(IntPtr.Zero)) dpi = (int)graphics.DpiX;
            Display(Looking, false, false);
        }

        void Style(Button button, Color fill, Color fore, Color border)
        {
            button.FlatStyle = FlatStyle.Flat;
            button.BackColor = fill;
            button.ForeColor = fore;
            button.FlatAppearance.BorderColor = border;
            button.FlatAppearance.BorderSize = 2;
            button.Enter += delegate { button.FlatAppearance.BorderColor = text; };
            button.Leave += delegate { button.FlatAppearance.BorderColor = border; };
        }

        int S(int value) { return (int)Math.Round(value * dpi / 96.0); }

        protected override void WndProc(ref Message message)
        {
            // WM_DPICHANGED: the window was moved to a screen with another scaling
            if (message.Msg == 0x02E0)
            {
                dpi = (int)(message.WParam.ToInt64() & 0xffff);
                Rect to = (Rect)Marshal.PtrToStructure(message.LParam, typeof(Rect));
                SetWindowPos(Handle, IntPtr.Zero, to.Left, to.Top, to.Right - to.Left, to.Bottom - to.Top, 0x0014);
                Display(shown, fetching, gaveUp);
                return;
            }
            base.WndProc(ref message);
        }

        public void Display(string message, bool downloading, bool failed)
        {
            shown = message;
            fetching = downloading;
            gaveUp = failed;
            Status.Text = message;
            Status.AccessibleName = message;
            SuspendLayout();
            Font = new Font("Segoe UI", S(15), FontStyle.Regular, GraphicsUnit.Pixel);
            int width = S(DesignWidth - 2 * Edge);
            int y = S(24);
            Size size = TextRenderer.MeasureText(message, Font, new Size(width, 0), TextFormatFlags.WordBreak);
            Status.SetBounds(S(Edge), y, width, size.Height + S(4));
            y = Status.Bottom + S(16);
            Progress.Visible = downloading;
            if (downloading)
            {
                Progress.SetBounds(S(Edge), y, width, S(22));
                y = Progress.Bottom + S(16);
            }
            Retry.Visible = Own.Visible = failed;
            Stop.Visible = !failed;
            if (failed)
            {
                Retry.SetBounds(S(Edge), y, width, S(44));
                y = Retry.Bottom + S(8);
                Own.SetBounds(S(Edge), y, width, S(44));
                y = Own.Bottom;
                AcceptButton = Retry;
            }
            else
            {
                Stop.SetBounds(S(Edge) + width - S(120), y, S(120), S(36));
                y = Stop.Bottom;
                AcceptButton = null;
                CancelButton = Stop;
            }
            ResumeLayout();
            ClientSize = new Size(S(DesignWidth), y + S(20));
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            BeginInvoke(new Action(Begin));
        }

        void Post(Action action)
        {
            try
            {
                if (!IsDisposed && IsHandleCreated) BeginInvoke(action);
            }
            catch (InvalidOperationException) { }
        }

        void Begin()
        {
            newest.Again();
            Progress.Value = 0;
            Display(Looking, false, false);
            Stop.Focus();
            work = new Thread(Work);
            work.IsBackground = true;
            work.Start();
        }

        void Work()
        {
            try
            {
                newest.RemoveLeftovers();
                Offer offer = newest.Look();
                if (offer == null)
                {
                    Post(delegate
                    {
                        Choice = Choice.ThisFile;
                        Close();
                    });
                    return;
                }
                string words = "Zevs " + offer.Version + " is the newest version. Setup is downloading it.";
                Post(delegate { Display(words, true, false); });
                int last = 0;
                Fetched = newest.Download(offer, delegate(long total)
                {
                    int percent = (int)(total * 100 / offer.Size);
                    if (percent == last) return;
                    last = percent;
                    Post(delegate { Progress.Value = percent; });
                });
                newest.Log.Write("Downloaded and checked Zevs " + offer.Version + ".");
                Post(HandOver);
            }
            catch (OperationCanceledException) { newest.Log.Write("Cancelled."); }
            catch (NotObtained error) { Fail(error.Message, error.InnerException); }
            catch (Exception error) { Fail("Something unexpected went wrong.", error); }
        }

        void Fail(string sentence, Exception why)
        {
            newest.Log.Write(String.Format(CultureInfo.InvariantCulture, "No newest version: {0} {1}", sentence,
                why == null ? "" : why.GetType().Name + ": " + why.Message));
            Post(delegate
            {
                Display(Failed + "\n\n" + sentence, false, true);
                Retry.Focus();
            });
        }

        // the newer setup takes the one place of "Zevs Setup"; this window goes away before its own appears
        void HandOver()
        {
            if (Fetched == null || IsDisposed) return;
            try
            {
                if (BeforeStart != null) BeforeStart(Fetched);
                if (only != null) only.Dispose();
                try { Child = Newest.Start(Fetched, arguments); }
                catch
                {
                    if (only != null) only.Take();
                    throw;
                }
                Choice = Choice.HandedOver;
                Close();
            }
            catch (Exception error)
            {
                Fetched.Dispose();
                Fetched = null;
                Fail("The downloaded setup file could not be started.", error);
            }
        }

        /// <summary>Waits for the newer setup, removes its file and gives its exit code.</summary>
        public int Wait()
        {
            using (Fetched)
            using (Child)
            {
                Child.WaitForExit();
                newest.Log.Write("The newer setup ended with " + Child.ExitCode + ".");
                return Child.ExitCode;
            }
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            if (Choice != Choice.HandedOver)
            {
                newest.Cancel();
                // the file of a download that is given up is removed before setup ends
                if (work != null) work.Join(5000);
                if (Fetched != null) Fetched.Dispose();
                Fetched = null;
            }
            base.OnFormClosed(e);
        }
    }
}
