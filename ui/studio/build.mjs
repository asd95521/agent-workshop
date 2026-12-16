import * as esbuild from "esbuild";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const source = (name) => new URL(`src/${name}`, import.meta.url);
const output = new URL("../../src/agent_workshop/mcp_server/ui/studio.html", import.meta.url);
const [bundle, template, css, mark] = await Promise.all([
  esbuild.build({
    entryPoints: [fileURLToPath(source("main.js"))],
    bundle: true,
    write: false,
    format: "iife",
    platform: "browser",
    minify: true,
    legalComments: "inline",
  }),
  readFile(source("template.html"), "utf8"),
  readFile(source("styles.css"), "utf8"),
  readFile(new URL("../../assets/brand/mark.svg", import.meta.url), "utf8"),
]);

// The replacement callback preserves literal dollar signs in the SDK and CSS.
const blocks = {
  MARK: mark.trim(),
  STYLE: `<style>${css.replace(/<\/style/gi, (tag) => tag.replace("/", "\\/"))}</style>`,
  SCRIPT: `<script>${bundle.outputFiles[0].text.replace(/<\/script/gi, (tag) => tag.replace("/", "\\/"))}</script>`,
};
for (const key of Object.keys(blocks)) {
  if (template.split(`<!-- ${key} -->`).length !== 2) {
    throw new Error(`Expected one ${key} marker in template.html`);
  }
}
const html = template.replace(/<!-- (MARK|STYLE|SCRIPT) -->/g, (_, key) => blocks[key]);
if (!html.includes(blocks.MARK)) throw new Error("Studio brand mark is missing");
if (/<script\b[^>]*\ssrc\s*=|<link\b[^>]*\shref\s*=\s*["']?\s*(?:https?:)?\/\//i.test(html)) {
  throw new Error("Studio assets must be inline");
}
const bytes = Buffer.byteLength(html, "utf8");
if (bytes >= 1024 * 1024) throw new Error(`Studio exceeds its build budget (${bytes} bytes)`);
await mkdir(new URL(".", output), { recursive: true });
await writeFile(output, html, "utf8");
console.log(`Built studio.html (${bytes} bytes)`);
