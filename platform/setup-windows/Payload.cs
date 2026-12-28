// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
// The release ZIP inside the setup file, the folder it may go into, and how it gets there.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

namespace ZevsSetup
{
    /// <summary>Something setup will not do; the message is for the person.</summary>
    public class Refusal : Exception
    {
        public Refusal(string message) : base(message) { }
    }

    /// <summary>A log in the temporary folder. It never holds a secret: setup does not read .env.</summary>
    public class Log
    {
        public readonly string Path;

        public Log()
        {
            Path = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "zevs-setup.log");
        }

        public void Write(string text)
        {
            try
            {
                string time = DateTime.Now.ToString("s", CultureInfo.InvariantCulture);
                File.AppendAllText(Path, time + "  " + text + Environment.NewLine, Encoding.UTF8);
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
    }

    /// <summary>What setup needs to know about this computer to judge a folder. Tests give their own.</summary>
    public class Machine
    {
        public string Profile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        public string LocalData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        public string[] SystemFolders = new string[]
        {
            Environment.GetFolderPath(Environment.SpecialFolder.Windows),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
            Environment.GetEnvironmentVariable("ProgramW6432")
        };
        public string[] CloudFolders = new string[]
        {
            Environment.GetEnvironmentVariable("OneDrive"),
            Environment.GetEnvironmentVariable("OneDriveCommercial"),
            Environment.GetEnvironmentVariable("OneDriveConsumer")
        };
        public Func<string, DriveType> DriveTypeOf = delegate(string root) { return new DriveInfo(root).DriveType; };

        public static bool Inside(string path, string folder)
        {
            if (String.IsNullOrEmpty(folder)) return false;
            string parent = folder.TrimEnd('\\', '/');
            return path.Equals(parent, StringComparison.OrdinalIgnoreCase)
                || path.StartsWith(parent + "\\", StringComparison.OrdinalIgnoreCase);
        }

        public bool InCloud(string path)
        {
            foreach (string cloud in CloudFolders)
                if (Inside(path, cloud)) return true;
            return false;
        }

        /// <summary>The folder install.ps1 recommends, never one that is copied to the cloud.</summary>
        public string DefaultFolder()
        {
            string folder = Path.Combine(Profile, "Zevs");
            return InCloud(folder) ? Path.Combine(LocalData, "Zevs") : folder;
        }
    }

    public static class Folders
    {
        // room for the longest name in the release below Windows' limit of 260 characters
        public const int LongestPath = 150;

        /// <summary>The full path of a folder Zevs may go into, or a Refusal.</summary>
        public static string Check(string folder, Machine machine)
        {
            string text = (folder ?? "").Trim().Trim('"').Trim();
            if (text.Length == 0) throw new Refusal("Choose a folder for Zevs.");
            if (text.StartsWith("\\\\") || text.StartsWith("//"))
                throw new Refusal("Zevs cannot be put on a network path. Choose a folder on this computer.");
            if (text.Length < 3 || text[1] != ':' || (text[2] != '\\' && text[2] != '/'))
                throw new Refusal("Write the whole path of the folder, starting with the drive letter.");
            string full;
            try
            {
                if (text.Substring(2).IndexOfAny(new char[] { ':', '*', '?', '<', '>', '|', '"' }) >= 0)
                    throw new ArgumentException();
                full = Path.GetFullPath(text);
            }
            catch (ArgumentException) { throw new Refusal("This is not a folder name Windows accepts."); }
            catch (NotSupportedException) { throw new Refusal("This is not a folder name Windows accepts."); }
            catch (PathTooLongException) { throw new Refusal("The path of this folder is too long."); }
            if (full.StartsWith("\\\\")) throw new Refusal("This is not a folder Zevs can be put in.");
            string root = Path.GetPathRoot(full);
            full = full.TrimEnd('\\');
            if (full.Length <= root.TrimEnd('\\').Length)
                throw new Refusal("Zevs cannot be put directly on a drive. Choose a folder, for example one named Zevs.");
            foreach (string system in machine.SystemFolders)
                if (Machine.Inside(full, system))
                    throw new Refusal("Zevs cannot be put into the Windows or Program Files folder. Choose a folder of your own.");
            if (machine.DriveTypeOf(root) == DriveType.Network)
                throw new Refusal("Zevs cannot be put on a network drive. Choose a folder on this computer.");
            if (full.Length > LongestPath)
                throw new Refusal("The path of this folder is too long. Choose a shorter one.");
            return full;
        }
    }

    public enum FolderState { Fresh, Repair, Update }

    /// <summary>The release ZIP. Its SHA-256 is compiled into the setup file and checked before anything is read.</summary>
    public class Payload
    {
        // left in the folder while files are being moved in, so that a broken-off run can be run again
        public const string Marker = "zevs-setup.unfinished";
        // what a person may carry into a new folder by hand (docs/INSTALL.md), and what the installer leaves
        static readonly string[] Carried =
        {
            ".env", "docker-compose.override.yml", "docker-compose.override.yaml", "compose.override.yml",
            "compose.override.yaml", "zevs-install.log", "zevs-install.state", "zevs-install.folder", "zevs-install.wsl",
            "zevs-update.log", "desktop.ini"
        };

        readonly byte[] data;
        readonly string sha256;
        public readonly string Version;

        public Payload(byte[] data, string sha256, string version)
        {
            this.data = data;
            this.sha256 = sha256;
            Version = version;
        }

        public void Verify()
        {
            string found;
            using (SHA256 hash = SHA256.Create())
                found = BitConverter.ToString(hash.ComputeHash(data)).Replace("-", "").ToLowerInvariant();
            if (found != sha256)
                throw new Refusal("This setup file is damaged or was changed. Download it again from the Releases page or from zevs.app.");
        }

        ZipArchive Open()
        {
            Verify();
            try { return new ZipArchive(new MemoryStream(data, false), ZipArchiveMode.Read, false, Encoding.UTF8); }
            catch (InvalidDataException) { throw new Refusal("The files inside this setup file cannot be read."); }
        }

        public string ReadText(string name)
        {
            using (ZipArchive zip = Open())
            {
                ZipArchiveEntry entry = zip.GetEntry(name);
                if (entry == null) return "";
                using (StreamReader reader = new StreamReader(entry.Open(), Encoding.UTF8))
                    return reader.ReadToEnd();
            }
        }

        /// <summary>A name of the ZIP as a path below the folder. Nothing may leave the folder.</summary>
        public static string SafeName(string name)
        {
            string[] parts = name.Split('/');
            foreach (string part in parts)
            {
                if (part.Length == 0 || part == "." || part == ".." || part.EndsWith(".") || part.EndsWith(" ")
                    || part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
                    throw new Refusal("The setup file holds a name that is not allowed: " + name);
            }
            if (name.Equals(".env", StringComparison.OrdinalIgnoreCase))
                throw new Refusal("The setup file holds a .env file, which it must never do.");
            return String.Join("\\", parts);
        }

        static Version Parse(string text)
        {
            Version version;
            return System.Version.TryParse((text ?? "").Trim(), out version) ? version : null;
        }

        static string FirstLine(string path)
        {
            if (!File.Exists(path)) return null;
            using (StreamReader reader = new StreamReader(path)) return reader.ReadLine();
        }

        /// <summary>The files every Zevs folder has.</summary>
        public static bool HoldsZevs(string folder)
        {
            return File.Exists(Path.Combine(folder, "VERSION")) && File.Exists(Path.Combine(folder, "install.ps1"))
                && File.Exists(Path.Combine(folder, "docker-compose.yml"));
        }

        /// <summary>What the folder is now: empty or new, this Zevs, an older Zevs; anything else is refused.</summary>
        public FolderState Inspect(string folder)
        {
            if (File.Exists(folder)) throw new Refusal("There is a file with this name. Choose another folder.");
            if (!Directory.Exists(folder)) return FolderState.Fresh;
            string marker = FirstLine(Path.Combine(folder, Marker));
            bool zevs = HoldsZevs(folder);
            if (!zevs && marker == null)
            {
                foreach (string path in Directory.GetFileSystemEntries(folder))
                {
                    bool carried = File.Exists(path) && Array.Exists(Carried, delegate(string name)
                    {
                        return name.Equals(Path.GetFileName(path), StringComparison.OrdinalIgnoreCase);
                    });
                    if (!carried)
                        throw new Refusal("This folder is not empty and is not a Zevs folder. Choose another folder, or an empty one.");
                }
                return FolderState.Fresh;
            }
            Version mine = Parse(Version);
            Version there = Parse(FirstLine(Path.Combine(folder, "VERSION")));
            Version begun = Parse(marker);
            if (there == null && begun == null)
                throw new Refusal("The file VERSION in this folder cannot be read. Choose another folder.");
            Version newest = there;
            if (newest == null || (begun != null && begun > newest)) newest = begun;
            if (newest > mine)
                throw new Refusal("This folder holds Zevs " + newest + ", which is newer than " + Version + ". Use the newer setup file.");
            if (there == null) return FolderState.Fresh;
            return there == mine && (begun == null || begun == mine) ? FolderState.Repair : FolderState.Update;
        }

        /// <summary>
        /// Puts the files of the release into the folder. They are unpacked next to it first. A new folder appears
        /// in one step; in an existing one only the files of the release are replaced, and they are put back if one
        /// of them cannot be.
        /// </summary>
        public FolderState Unpack(string folder, Log log)
        {
            using (ZipArchive zip = Open())
            {
                List<KeyValuePair<string, ZipArchiveEntry>> files = new List<KeyValuePair<string, ZipArchiveEntry>>();
                foreach (ZipArchiveEntry entry in zip.Entries)
                {
                    if (entry.FullName.EndsWith("/")) SafeName(entry.FullName.TrimEnd('/'));
                    else files.Add(new KeyValuePair<string, ZipArchiveEntry>(SafeName(entry.FullName), entry));
                }
                FolderState state = Inspect(folder);
                string tag = Guid.NewGuid().ToString("N").Substring(0, 6);
                string fresh = folder + ".new-" + tag;
                string old = folder + ".old-" + tag;
                try
                {
                    Directory.CreateDirectory(fresh);
                    foreach (KeyValuePair<string, ZipArchiveEntry> file in files)
                    {
                        string path = Path.GetFullPath(Path.Combine(fresh, file.Key));
                        if (!path.StartsWith(fresh + "\\", StringComparison.OrdinalIgnoreCase))
                            throw new Refusal("The setup file holds a name that is not allowed: " + file.Key);
                        Directory.CreateDirectory(Path.GetDirectoryName(path));
                        using (Stream from = file.Value.Open())
                        using (FileStream to = new FileStream(path, FileMode.CreateNew))
                            from.CopyTo(to);
                    }
                    if (!Directory.Exists(folder)) Patiently(delegate { Directory.Move(fresh, folder); });
                    else Replace(folder, fresh, old, files);
                    Sweep(folder, log);
                    log.Write("Unpacked Zevs " + Version + " (" + state + ") into " + folder);
                    return state;
                }
                catch (UnauthorizedAccessException error)
                {
                    log.Write(error.Message);
                    throw new Refusal("Windows does not let setup write there. Choose a folder of your own.");
                }
                catch (IOException error)
                {
                    log.Write(error.Message);
                    throw new Refusal("The files could not be written: " + error.Message);
                }
                finally
                {
                    Remove(fresh, log);
                }
            }
        }

        static void Remove(string folder, Log log)
        {
            try { if (Directory.Exists(folder)) Directory.Delete(folder, true); }
            catch (IOException) { log.Write("Could not remove " + folder); }
            catch (UnauthorizedAccessException) { log.Write("Could not remove " + folder); }
        }

        static bool Same(string one, string other)
        {
            byte[] a = File.ReadAllBytes(one);
            byte[] b = File.ReadAllBytes(other);
            if (a.Length != b.Length) return false;
            for (int i = 0; i < a.Length; i++)
                if (a[i] != b[i]) return false;
            return true;
        }

        void Replace(string folder, string fresh, string old, List<KeyValuePair<string, ZipArchiveEntry>> files)
        {
            // VERSION last: until everything is in place the folder is not said to be of this version
            List<string> changed = new List<string>();
            foreach (KeyValuePair<string, ZipArchiveEntry> file in files)
            {
                string target = Path.Combine(folder, file.Key);
                if (Directory.Exists(target))
                    throw new Refusal("There is a folder where a file of Zevs belongs: " + file.Key);
                if (!File.Exists(target)) { changed.Add(file.Key); continue; }
                try
                {
                    if (Same(target, Path.Combine(fresh, file.Key))) continue;
                    // every file that is to be replaced is free, or nothing is touched
                    using (new FileStream(target, FileMode.Open, FileAccess.ReadWrite, FileShare.None)) { }
                }
                catch (IOException) { throw InUse(file.Key); }
                catch (UnauthorizedAccessException) { throw InUse(file.Key); }
                changed.Add(file.Key);
            }
            if (changed.Remove("VERSION")) changed.Add("VERSION");
            string marker = Path.Combine(folder, Marker);
            File.WriteAllText(marker, Version + Environment.NewLine);
            List<string> done = new List<string>();
            try
            {
                foreach (string name in changed)
                {
                    string target = Path.Combine(folder, name);
                    Directory.CreateDirectory(Path.GetDirectoryName(target));
                    if (File.Exists(target))
                    {
                        string kept = Path.Combine(old, name);
                        Directory.CreateDirectory(Path.GetDirectoryName(kept));
                        Move(target, kept);
                    }
                    done.Add(name);
                    Move(Path.Combine(fresh, name), target);
                }
            }
            catch (Exception)
            {
                bool back = true;
                for (int i = done.Count - 1; i >= 0; i--)
                {
                    try
                    {
                        string target = Path.Combine(folder, done[i]);
                        string kept = Path.Combine(old, done[i]);
                        if (File.Exists(target)) Patiently(delegate { File.Delete(target); });
                        if (File.Exists(kept)) Move(kept, target);
                    }
                    catch (IOException) { back = false; }
                    catch (UnauthorizedAccessException) { back = false; }
                }
                // the old files stay next to the folder if not all of them could be put back
                if (back) { File.Delete(marker); Remove(old, new Log()); }
                throw;
            }
            File.Delete(marker);
            Remove(old, new Log());
        }

        /// <summary>
        /// Search indexing and virus scanners hold a new file for a moment: a move is tried for up to 15 seconds.
        /// </summary>
        public static void Patiently(Action action)
        {
            Stopwatch waited = Stopwatch.StartNew();
            while (true)
            {
                try { action(); return; }
                catch (IOException) { if (waited.ElapsedMilliseconds > 15000) throw; }
                catch (UnauthorizedAccessException) { if (waited.ElapsedMilliseconds > 15000) throw; }
                Thread.Sleep(300);
            }
        }

        static void Move(string from, string to)
        {
            Patiently(delegate { File.Move(from, to); });
        }

        // folders an earlier, killed run left next to the folder
        static void Sweep(string folder, Log log)
        {
            string name = Path.GetFileName(folder);
            Regex left = new Regex("^" + Regex.Escape(name) + "\\.(new|old)-[0-9a-f]{6}$", RegexOptions.IgnoreCase);
            try
            {
                foreach (DirectoryInfo found in new DirectoryInfo(Path.GetDirectoryName(folder)).GetDirectories())
                {
                    Match match = left.Match(found.Name);
                    if (!match.Success || (found.Attributes & FileAttributes.ReparsePoint) != 0) continue;
                    // ".old-" may hold the only copy of a file that could not be put back
                    if (match.Groups[1].Value.ToLowerInvariant() == "old")
                        log.Write("Left by an earlier run, delete it when you are sure: " + found.FullName);
                    else Remove(found.FullName, log);
                }
            }
            catch (IOException) { log.Write("Could not look for folders left by an earlier run."); }
            catch (UnauthorizedAccessException) { log.Write("Could not look for folders left by an earlier run."); }
        }

        static Refusal InUse(string name)
        {
            return new Refusal("The file " + name + " is in use or protected. Close the black windows of Zevs and programs that have it open, then try again.");
        }
    }
}
