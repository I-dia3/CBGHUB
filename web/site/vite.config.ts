// Public landing page and legal pages (Phase 05 §2.1, D5-11/D5-12): pre-rendered HTML and CSS
// only — no script entries, no client framework, no third-party requests. Served by Nginx at
// <base domain>/ and /legal/* with a strict Content-Security-Policy.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig, type Plugin } from "vite";

const here = fileURLToPath(new URL(".", import.meta.url));
const partial = (name: string) => readFileSync(resolve(here, "partials", name), "utf8");

interface Plan {
  key: string;
  label: string;
  story_cloud_quota: number;
  device_seat_limit: number;
}

/** Plans and limits come from the same config as the API (prices live in Stripe). */
function plansTable(): string {
  const plans: Plan[] = JSON.parse(readFileSync(resolve(here, "plans.json"), "utf8"));
  const tiers = new Map<string, Plan>();
  for (const p of plans) tiers.set(p.label.split("·")[0]!.trim(), p);
  return [...tiers.entries()]
    .map(
      ([name, p]) => `
      <article class="plan">
        <h3>${name}</h3>
        <ul>
          <li><strong>${p.story_cloud_quota}</strong> stories in the cloud</li>
          <li><strong>${p.device_seat_limit}</strong> computers</li>
          <li>Unlimited local-only stories</li>
          <li>Creator Stamp and signed files</li>
          <li>The Assistant, read-aloud and images</li>
        </ul>
        <p class="muted small">Monthly or annual. Prices shown at checkout.</p>
      </article>`,
    )
    .join("");
}

function staticPartials(): Plugin {
  return {
    name: "cbg-static-partials",
    // "pre": the pictures in the partials are built and hashed like the page's own
    transformIndexHtml: {
      order: "pre",
      handler: (html) =>
        html
          .replace("<!-- @header -->", partial("header.html"))
          .replace("<!-- @footer -->", partial("footer.html"))
          .replace("<!-- @plans -->", plansTable()),
    },
  };
}

export default defineConfig({
  base: "/",
  plugins: [staticPartials()],
  build: {
    outDir: "dist",
    sourcemap: false,
    modulePreload: false,
    assetsInlineLimit: 0, // img-src is 'self': no data: pictures
    rollupOptions: {
      input: {
        index: resolve(here, "index.html"),
        terms: resolve(here, "legal/terms.html"),
        privacy: resolve(here, "legal/privacy.html"),
        charter: resolve(here, "legal/ip-charter.html"),
        processors: resolve(here, "legal/processors.html"),
      },
    },
  },
});
