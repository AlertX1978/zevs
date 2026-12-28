// Zevs Setup for Windows. Copyright (C) 2026 Zevs (zevs.app). SPDX-License-Identifier: AGPL-3.0-only
// Checking an Ed25519 signature (RFC 8032). A new computer has nothing that can do it: no Docker yet, and
// the .NET Framework has no Ed25519. Only checking is here; nothing secret is handled, so the time it takes
// says nothing to anybody.
using System.Numerics;
using System.Security.Cryptography;

namespace ZevsSetup
{
    public static class Ed25519
    {
        static readonly BigInteger P = BigInteger.Pow(2, 255) - 19;
        static readonly BigInteger L = BigInteger.Pow(2, 252) + BigInteger.Parse("27742317777372353535851937790883648493");
        static readonly BigInteger D = Mod(-121665 * Inverse(121666));
        static readonly BigInteger RootOfMinusOne = BigInteger.ModPow(2, (P - 1) / 4, P);
        static readonly Point Base = FromY(Mod(4 * Inverse(5)), 0);
        static readonly Point Zero = new Point(0, 1, 1, 0);

        // extended coordinates: x = X/Z, y = Y/Z, x*y = T/Z
        sealed class Point
        {
            public readonly BigInteger X, Y, Z, T;

            public Point(BigInteger x, BigInteger y, BigInteger z, BigInteger t)
            {
                X = x;
                Y = y;
                Z = z;
                T = t;
            }
        }

        static BigInteger Mod(BigInteger value)
        {
            BigInteger rest = value % P;
            return rest.Sign < 0 ? rest + P : rest;
        }

        static BigInteger Inverse(BigInteger value)
        {
            return BigInteger.ModPow(value, P - 2, P);
        }

        // the addition of RFC 8032, 5.1.4: it is right for every two points, also twice the same
        static Point Add(Point a, Point b)
        {
            BigInteger first = Mod((a.Y - a.X) * (b.Y - b.X));
            BigInteger second = Mod((a.Y + a.X) * (b.Y + b.X));
            BigInteger third = Mod(a.T * 2 * D * b.T);
            BigInteger fourth = Mod(a.Z * 2 * b.Z);
            BigInteger e = second - first, f = fourth - third, g = fourth + third, h = second + first;
            return new Point(Mod(e * f), Mod(g * h), Mod(f * g), Mod(e * h));
        }

        static Point Times(BigInteger scalar, Point point)
        {
            Point sum = Zero;
            while (scalar > 0)
            {
                if (!scalar.IsEven) sum = Add(sum, point);
                point = Add(point, point);
                scalar >>= 1;
            }
            return sum;
        }

        // null when no point of the curve has this y and this sign
        static Point FromY(BigInteger y, int sign)
        {
            BigInteger square = Mod((y * y - 1) * Inverse(Mod(D * y * y + 1)));
            BigInteger x = BigInteger.ModPow(square, (P + 3) / 8, P);
            if (Mod(x * x - square) != 0) x = Mod(x * RootOfMinusOne);
            if (Mod(x * x - square) != 0) return null;
            // zero has no negative: the other spelling is not accepted
            if (x == 0 && sign != 0) return null;
            if ((int)(x & 1) != sign) x = P - x;
            return new Point(x, y, 1, Mod(x * y));
        }

        static BigInteger Number(byte[] bytes, int from, int length)
        {
            // little endian; the zero byte at the end keeps the number positive
            byte[] copy = new byte[length + 1];
            System.Array.Copy(bytes, from, copy, 0, length);
            return new BigInteger(copy);
        }

        static Point Decode(byte[] bytes)
        {
            BigInteger number = Number(bytes, 0, 32);
            int sign = (int)(number >> 255);
            BigInteger y = number - ((BigInteger)sign << 255);
            return y < P ? FromY(y, sign) : null;
        }

        static byte[] Encode(Point point)
        {
            BigInteger inverse = Inverse(point.Z);
            BigInteger x = Mod(point.X * inverse), y = Mod(point.Y * inverse);
            BigInteger number = y + ((x & 1) << 255);
            byte[] bytes = new byte[32];
            byte[] raw = number.ToByteArray();
            System.Array.Copy(raw, bytes, System.Math.Min(raw.Length, 32));
            return bytes;
        }

        // eight times the point is nothing: such a key would accept signatures of anybody
        static bool SmallOrder(Point point)
        {
            Point eight = Times(8, point);
            return Mod(eight.X) == 0 && Mod(eight.Y - eight.Z) == 0;
        }

        /// <summary>32 bytes that spell a point the one way, and not one of small order.</summary>
        public static bool UsableKey(byte[] key)
        {
            if (key == null || key.Length != 32) return false;
            Point point = Decode(key);
            return point != null && !SmallOrder(point);
        }

        public static bool Verify(byte[] key, byte[] signature, byte[] message)
        {
            if (!UsableKey(key) || signature == null || message == null || signature.Length != 64) return false;
            Point a = Decode(key);
            BigInteger s = Number(signature, 32, 32);
            if (s >= L) return false;
            byte[] all = new byte[64 + message.Length];
            System.Array.Copy(signature, 0, all, 0, 32);
            System.Array.Copy(key, 0, all, 32, 32);
            System.Array.Copy(message, 0, all, 64, message.Length);
            BigInteger k;
            using (SHA512 sha = SHA512.Create()) k = Number(sha.ComputeHash(all), 0, 64) % L;
            Point minus = new Point(Mod(-a.X), a.Y, a.Z, Mod(-a.T));
            // [S]B - [k]A must be R, byte for byte: that also refuses an R that is not spelled the one way
            byte[] found = Encode(Add(Times(s, Base), Times(k, minus)));
            for (int i = 0; i < 32; i++)
                if (found[i] != signature[i]) return false;
            return true;
        }
    }
}
