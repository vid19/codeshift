// Probe CommonJS through the same mixed JS/TS loader used by the tests.
const api = require(process.argv[2]);
const keys = {};
for (const key of Object.keys(api ?? {}).sort()) {
  if (key === "__esModule") continue;
  const d = Object.getOwnPropertyDescriptor(api, key);
  keys[key] = d.get || d.set ? "accessor" : typeof d.value;
}
console.log("CODESHIFT_EXPORTS " + JSON.stringify({ kind: typeof api, keys }));
