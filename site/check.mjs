// Open the finished page in a real browser and compare every answer with the prepared one:
//   node site/check.mjs http://127.0.0.1:8000/
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";

const { chromium } = createRequire(`${process.cwd()}/`)("playwright");
const { attempts } = JSON.parse(await readFile(new URL("attempts.json", import.meta.url)));
const browser = await chromium.launch();
const page = await browser.newPage();
const problems = [];
page.on("console", (message) => message.type() === "error" && problems.push(message.text()));
page.on("pageerror", (error) => problems.push(String(error)));

await page.goto(process.argv[2]);
await page.getByText("The rules are running in your browser").waitFor({ timeout: 60_000 });
for (const attempt of attempts) {
  await page.getByRole("button", { name: attempt.name }).click();
  // The page clears this mark, so an answer from before the click cannot count.
  await page.evaluate(() => delete document.body.dataset.verdict);
  await page.locator("[name=subject]").pressSequentially(" ");
  await page.locator("body[data-verdict]").waitFor();
  const verdict = await page.evaluate(() => document.body.dataset.verdict);
  if (verdict !== attempt.verdict) problems.push(`${attempt.name}: ${verdict}`);
}
await browser.close();
console.log(problems.length ? problems.join("\n") : `${attempts.length} answers are right`);
process.exit(problems.length ? 1 : 0);
