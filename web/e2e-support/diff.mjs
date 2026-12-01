// CI drift check: the committed generated API types must match the OpenAPI snapshot.
import { readFileSync, rmSync } from "node:fs";
const [committed, fresh] = process.argv.slice(2);
const a = readFileSync(committed, "utf8").replace(/\r\n/g, "\n");
const b = readFileSync(fresh, "utf8").replace(/\r\n/g, "\n");
rmSync(fresh);
if (a !== b) {
  console.error(`${committed} is stale: run \`npm run gen:api\` in web/ and commit the result.`);
  process.exit(1);
}
console.log("generated API types are up to date");
