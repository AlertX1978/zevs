// Writes web-third-party.txt: the licence texts of every package whose code can end up in the page (the bundler
// drops most of the comments). A package under MIT that ships no text gets the standard MIT text.
import fs from "node:fs";

const mit = (holder) => `MIT License

Copyright (c) ${holder}

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and
to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of
the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF
CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
IN THE SOFTWARE.
`;

const lock = JSON.parse(fs.readFileSync("package-lock.json", "utf8"));
let out = "";
for (const [folder, entry] of Object.entries(lock.packages)) {
  if (!folder || entry.dev || entry.devOptional || !fs.existsSync(folder)) continue;
  const name = folder.replace(/^.*node_modules\//, "");
  out += `\n\n==== ${name} ${entry.version} (${entry.license}) ====\n`;
  const texts = fs.readdirSync(folder).filter((file) => /^(licen[cs]e|notice|copying|ofl)/i.test(file));
  for (const file of texts) out += fs.readFileSync(`${folder}/${file}`, "utf8");
  if (texts.length === 0 && entry.license === "MIT") {
    const { author } = JSON.parse(fs.readFileSync(`${folder}/package.json`, "utf8"));
    out += mit((typeof author === "string" ? author : author?.name) || `the authors of ${name}`);
  }
}
// Shipped inside Next.js and therefore in no lock file entry of their own.
for (const [name, holder] of [
  ["core-js 3.38.1", "2014-2024 Denis Pushkarev"],
  ["whatwg-fetch", "2014-2023 GitHub, Inc."],
]) {
  out += `\n\n==== ${name} (MIT), part of Next.js ====\n${mit(holder)}`;
}
fs.writeFileSync("web-third-party.txt", out);
