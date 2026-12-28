// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
// The newest version: a setup file carries its own version, so it first asks zevs.app whether there is a
// newer one, and then fetches and starts that setup file. The rules are those of "Update now" (update_check.py
// and update.ps1, contract update-v1.json). Nothing of the answer becomes an address, and nothing but the
// request is sent.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;

namespace ZevsSetup
{
    /// <summary>An answer that does not count. Reason is a short word, as in update_check.py.</summary>
    public class Unaccepted : Exception
    {
        public readonly string Reason;

        public Unaccepted(string reason) : base(reason)
        {
            Reason = reason;
        }
    }

    /// <summary>The newest version could not be got; the message is one sentence for the person.</summary>
    public class NotObtained : Exception
    {
        public NotObtained(string sentence, Exception why) : base(sentence, why) { }
    }

    /// <summary>What a signed answer says.</summary>
    public class Release
    {
        public string Version;
        /// <summary>The signed fields of the setup file, or null when none is published.</summary>
        public Dictionary<string, object> Setup;
    }

    /// <summary>A newer setup file that can be fetched.</summary>
    public class Offer
    {
        public string Version;
        public long Size;
        public string Sha256;
    }

    /// <summary>A fetched and checked setup file, held so that nobody can change it.</summary>
    public class Fetched : IDisposable
    {
        public string Folder;
        public string File;
        public FileStream Held;

        public void Dispose()
        {
            if (Held != null) Held.Dispose();
            Held = null;
            Newest.Remove(Folder);
        }
    }

    public class Newest
    {
        public const string Path_ = "/download/latest.json";
        public const string FolderStart = "zevs-newest-";
        public const int MaxAnswer = 64 * 1024;
        public const long MinSetup = 1024 * 1024, MaxSetup = 100 * 1024 * 1024;
        const string Product = "zevs-premium";

        // fixed for the program; the tests use a stand-in on this computer and keys of their own
        public string Shop = "https://zevs.app";
        public string Own = BuildInfo.Version;
        public byte[][] Keys = BuiltInKeys();
        public string Temp = Path.GetTempPath();
        /// <summary>For the whole answer, however slowly it comes.</summary>
        public int AnswerSeconds = 10;
        public int StallSeconds = 60;
        public Action<Stream, byte[], int> WritePart = delegate(Stream to, byte[] buffer, int count) { to.Write(buffer, 0, count); };
        public Log Log = new Log();
        /// <summary>For the tests: the file is written and not yet checked.</summary>
        public Action<string> Written = delegate(string file) { };

        volatile bool cancelled;
        HttpWebRequest current;

        public static byte[][] BuiltInKeys()
        {
            List<byte[]> keys = new List<byte[]>();
            foreach (string text in BuildInfo.ReleaseKeys.Split(';'))
                if (text.Length > 0) keys.Add(Convert.FromBase64String(text));
            return keys.ToArray();
        }

        // ---------------------------------------------------------------- the answer
        static bool IsVersion(object value)
        {
            string text = value as string;
            return text != null && Regex.IsMatch(text, "\\A[0-9]{1,5}(\\.[0-9]{1,5}){1,3}\\z");
        }

        public static int Compare(string one, string other)
        {
            string[] a = one.Split('.'), b = other.Split('.');
            for (int i = 0; i < 4; i++)
            {
                int first = i < a.Length ? Int32.Parse(a[i]) : 0;
                int second = i < b.Length ? Int32.Parse(b[i]) : 0;
                if (first != second) return first.CompareTo(second);
            }
            return 0;
        }

        static object Get(Dictionary<string, object> from, string name)
        {
            object value;
            return from.TryGetValue(name, out value) ? value : null;
        }

        static Dictionary<string, object> Json(byte[] bytes)
        {
            try
            {
                JavaScriptSerializer reader = new JavaScriptSerializer();
                string text = new UTF8Encoding(false, true).GetString(bytes);
                Dictionary<string, object> found = reader.DeserializeObject(text) as Dictionary<string, object>;
                if (found != null) return found;
            }
            catch (ArgumentException) { }
            catch (InvalidOperationException) { }
            throw new Unaccepted("format");
        }

        static byte[] Base64(object value)
        {
            string text = value as string;
            // Convert would skip spaces; only the one spelling counts
            if (text == null || text.Length % 4 != 0 || !Regex.IsMatch(text, "\\A[A-Za-z0-9+/]*={0,2}\\z"))
                throw new Unaccepted("encoding");
            try { return Convert.FromBase64String(text); }
            catch (FormatException) { throw new Unaccepted("encoding"); }
        }

        static Dictionary<string, object> Signed(object pair, byte[][] keys, string kind)
        {
            Dictionary<string, object> both = pair as Dictionary<string, object>;
            if (both == null) throw new Unaccepted("format");
            byte[] manifest = Base64(Get(both, "manifest"));
            byte[] signature = Base64(Get(both, "signature"));
            // the signature over the raw bytes first; only then are they read
            bool genuine = false;
            foreach (byte[] key in keys)
                if (Ed25519.Verify(key, signature, manifest)) { genuine = true; break; }
            if (!genuine) throw new Unaccepted("signature");
            Dictionary<string, object> fields = Json(manifest);
            object format = Get(fields, "format");
            bool good = format is int && (int)format == 1
                && Product.Equals(Get(fields, "product"))
                && "free".Equals(Get(fields, "edition"))
                && "stable".Equals(Get(fields, "channel"))
                && kind.Equals(fields.ContainsKey("kind") ? Get(fields, "kind") : "zip")
                && IsVersion(Get(fields, "version"));
            if (!good) throw new Unaccepted("format");
            return fields;
        }

        /// <summary>The answer of the shop. Throws Unaccepted for everything that does not count.</summary>
        public static Release Read(byte[] body, byte[][] keys)
        {
            if (body.Length > MaxAnswer) throw new Unaccepted("size");
            Dictionary<string, object> answer = Json(body);
            object format = Get(answer, "format");
            if (!(format is int) || (int)format != 1) throw new Unaccepted("format");
            Release release = new Release();
            release.Version = (string)Signed(Get(answer, "zip"), keys, "zip")["version"];
            object setup = Get(answer, "setup");
            if (setup != null)
            {
                release.Setup = Signed(setup, keys, "setup");
                if ((string)release.Setup["version"] != release.Version) throw new Unaccepted("version");
            }
            return release;
        }

        public static Offer Offered(Release release)
        {
            if (release.Setup == null) throw new Unaccepted("setup");
            object size = Get(release.Setup, "size");
            string sha = Get(release.Setup, "sha256") as string;
            bool good = ("Zevs-Setup-" + release.Version + ".exe").Equals(Get(release.Setup, "file"))
                && "windows".Equals(Get(release.Setup, "platform"))
                && size is int && (int)size >= MinSetup && (int)size <= MaxSetup
                && sha != null && Regex.IsMatch(sha, "\\A[0-9a-f]{64}\\z");
            if (!good) throw new Unaccepted("setup");
            Offer offer = new Offer();
            offer.Version = release.Version;
            offer.Size = (int)size;
            offer.Sha256 = sha;
            return offer;
        }

        // ---------------------------------------------------------------- the network
        public void Cancel()
        {
            cancelled = true;
            HttpWebRequest request = current;
            if (request != null) request.Abort();
        }

        /// <summary>A Cancel counts for one try.</summary>
        public void Again()
        {
            cancelled = false;
        }

        HttpWebRequest Request(string url)
        {
            // TLS 1.2 or newer
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
            HttpWebRequest request = (HttpWebRequest)WebRequest.Create(url);
            request.AllowAutoRedirect = false;
            request.UserAgent = "Zevs";
            request.KeepAlive = false;
            request.Timeout = 30000;
            request.ReadWriteTimeout = StallSeconds * 1000;
            current = request;
            if (cancelled) throw new OperationCanceledException();
            return request;
        }

        static HttpWebResponse Response(HttpWebRequest request)
        {
            try { return (HttpWebResponse)request.GetResponse(); }
            catch (WebException error)
            {
                HttpWebResponse answer = error.Response as HttpWebResponse;
                if (error.Status != WebExceptionStatus.ProtocolError || answer == null) throw;
                return answer;
            }
        }

        byte[] Answer()
        {
            HttpWebRequest request = Request(Shop + Path_);
            request.Accept = "application/json";
            request.Headers.Add("Accept-Encoding", "identity");
            request.Timeout = AnswerSeconds * 1000;
            using (Timer whole = new Timer(delegate { request.Abort(); }, null, AnswerSeconds * 1000, Timeout.Infinite))
            using (HttpWebResponse response = Response(request))
            {
                try
                {
                    if (response.StatusCode == HttpStatusCode.NotFound) return null;
                    if (response.StatusCode != HttpStatusCode.OK) throw new Unaccepted("status");
                    string encoding = response.Headers["Content-Encoding"];
                    if (encoding != null && encoding != "identity") throw new Unaccepted("encoding");
                    using (Stream from = response.GetResponseStream())
                    using (MemoryStream body = new MemoryStream())
                    {
                        byte[] buffer = new byte[4096];
                        int count;
                        while ((count = from.Read(buffer, 0, buffer.Length)) > 0)
                        {
                            body.Write(buffer, 0, count);
                            if (body.Length > MaxAnswer) throw new Unaccepted("size");
                        }
                        return body.ToArray();
                    }
                }
                // an answer that is given up is not read to its end
                finally { request.Abort(); }
            }
        }

        /// <summary>The newer setup file, or null when this one is the newest. Throws NotObtained.</summary>
        public Offer Look()
        {
            try
            {
                byte[] body = Answer();
                if (body == null) throw new NotObtained("zevs.app names no published version.", null);
                Release release = Read(body, Keys);
                Log.Write("The newest version is " + release.Version + ", this setup file has " + Own + ".");
                if (Compare(release.Version, Own) <= 0) return null;
                if (release.Setup == null)
                    throw new NotObtained("zevs.app has no Windows setup file of version " + release.Version + " yet.", null);
                return Offered(release);
            }
            catch (NotObtained) { throw; }
            catch (OperationCanceledException) { throw; }
            catch (Unaccepted error)
            {
                throw new NotObtained(error.Reason == "status"
                    ? "zevs.app did not give the expected answer."
                    : "The answer of zevs.app is not genuine or cannot be read.", error);
            }
            catch (Exception error)
            {
                if (cancelled) throw new OperationCanceledException();
                throw new NotObtained("zevs.app did not answer. Is this computer connected to the internet?", error);
            }
        }

        public string Address(Offer offer)
        {
            return Shop + "/download/" + offer.Version + "/Zevs-Setup-" + offer.Version + ".exe";
        }

        /// <summary>Into a new empty folder, never more than announced, checked on the handle that stays open.</summary>
        public Fetched Download(Offer offer, Action<long> arrived)
        {
            Fetched fetched = new Fetched();
            fetched.Folder = Path.Combine(Temp, FolderStart + Guid.NewGuid().ToString("N"));
            fetched.File = Path.Combine(fetched.Folder, "Zevs-Setup-" + offer.Version + ".exe");
            bool saving = false, done = false;
            try
            {
                if (Directory.Exists(fetched.Folder) || File.Exists(fetched.Folder)) throw new IOException("the folder is there already");
                saving = true;
                Directory.CreateDirectory(fetched.Folder);
                saving = false;
                HttpWebRequest request = Request(Address(offer));
                using (HttpWebResponse response = Response(request))
                {
                    try
                    {
                        if (response.StatusCode != HttpStatusCode.OK) throw new Unaccepted("status");
                        if (response.ContentLength >= 0 && response.ContentLength != offer.Size) throw new Unaccepted("size");
                        using (Stream from = response.GetResponseStream())
                        {
                            saving = true;
                            using (FileStream to = new FileStream(fetched.File, FileMode.CreateNew, FileAccess.Write))
                            {
                                byte[] buffer = new byte[65536];
                                long total = 0;
                                while (true)
                                {
                                    saving = false;
                                    int count = from.Read(buffer, 0, buffer.Length);
                                    if (count <= 0) break;
                                    total += count;
                                    if (total > offer.Size) throw new Unaccepted("size");
                                    saving = true;
                                    WritePart(to, buffer, count);
                                    arrived(total);
                                }
                                if (total != offer.Size) throw new Unaccepted("size");
                                saving = true;
                            }
                            saving = false;
                        }
                    }
                    finally { request.Abort(); }
                }
                Written(fetched.File);
                fetched.Held = Held(fetched.File, offer);
                if (cancelled) throw new OperationCanceledException();
                done = true;
                return fetched;
            }
            catch (OperationCanceledException) { throw; }
            catch (NotObtained) { throw; }
            catch (Exception error)
            {
                if (cancelled) throw new OperationCanceledException();
                if (error is Unaccepted)
                    throw new NotObtained(((Unaccepted)error).Reason == "status"
                        ? "zevs.app did not give the file."
                        : "The downloaded file is not the one that was signed.", error);
                if (saving) throw new NotObtained("The file could not be saved on this computer: " + error.Message, error);
                throw new NotObtained("The download from zevs.app broke off.", error);
            }
            finally
            {
                if (!done) fetched.Dispose();
            }
        }

        // a virus scanner may hold a new file for a moment
        FileStream Held(string file, Offer offer)
        {
            for (int attempt = 0; ; attempt++)
            {
                try { return Checked(file, offer); }
                catch (Exception error)
                {
                    if (!(error is IOException || error is UnauthorizedAccessException)) throw;
                    if (cancelled) throw new OperationCanceledException();
                    if (attempt >= 20)
                        throw new NotObtained("Another program holds the downloaded file, for example a virus scanner.", error);
                    Thread.Sleep(100);
                }
            }
        }

        // opened so that nothing can change, rename or delete it, and only then checked, on this handle
        static FileStream Checked(string file, Offer offer)
        {
            FileStream handle = new FileStream(file, FileMode.Open, FileAccess.Read, FileShare.Read);
            bool good = false;
            try
            {
                if (handle.Length != offer.Size) throw new Unaccepted("size");
                using (SHA256 hash = SHA256.Create())
                    good = BitConverter.ToString(hash.ComputeHash(handle)).Replace("-", "").ToLowerInvariant() == offer.Sha256;
                if (!good) throw new Unaccepted("sha256");
                return handle;
            }
            finally
            {
                if (!good) handle.Dispose();
            }
        }

        // ---------------------------------------------------------------- the hand-over
        /// <summary>What the person gave on the command line, and the mark that this file was fetched.</summary>
        public static string Arguments(Options options)
        {
            string line = options.Update ? "/update " : "";
            if (!String.IsNullOrEmpty(options.Folder))
            {
                // a backslash before the closing quote would take the quote with it
                int ending = options.Folder.Length - options.Folder.TrimEnd('\\').Length;
                line += "/folder=\"" + options.Folder + new string('\\', ending) + "\" ";
            }
            return line + "/fetched";
        }

        // started directly: no shell between the check and the start
        public static Process Start(Fetched fetched, string arguments)
        {
            // a file beside a program can change what it does (.config, a library): only the checked one is there
            if (Directory.GetFileSystemEntries(fetched.Folder).Length != 1)
                throw new IOException("there is another file beside the downloaded setup file");
            ProcessStartInfo start = new ProcessStartInfo(fetched.File, arguments);
            start.UseShellExecute = false;
            start.WorkingDirectory = fetched.Folder;
            return Process.Start(start);
        }

        public static void Remove(string folder)
        {
            if (folder == null) return;
            // Windows may hold a program a moment after it has ended
            for (int attempt = 0; attempt < 20 && Directory.Exists(folder); attempt++)
            {
                try { Directory.Delete(folder, true); }
                catch (IOException) { Thread.Sleep(100); }
                catch (UnauthorizedAccessException) { Thread.Sleep(100); }
            }
        }

        /// <summary>Folders an earlier run could not remove. The file of a running setup stays.</summary>
        public void RemoveLeftovers()
        {
            try
            {
                foreach (string folder in Directory.GetDirectories(Temp, FolderStart + "*"))
                {
                    if (!Regex.IsMatch(Path.GetFileName(folder), "\\A" + FolderStart + "[0-9a-f]{32}\\z")) continue;
                    if ((File.GetAttributes(folder) & FileAttributes.ReparsePoint) != 0) continue;
                    try { Directory.Delete(folder, true); }
                    catch (IOException) { }
                    catch (UnauthorizedAccessException) { }
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
    }
}
