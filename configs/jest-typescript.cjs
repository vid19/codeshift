// Jest runs modules in its own VM and needs a transformer for migrated TypeScript.
const path = require("node:path");
const tsx = require.resolve("tsx", { paths: [process.cwd()] });
const esbuild = require(require.resolve("esbuild", { paths: [path.dirname(tsx)] }));
module.exports = {
  process(source, filename) {
    return esbuild.transformSync(source, {
      sourcefile: filename, loader: "ts", format: "cjs", target: "node" + process.versions.node.split(".")[0],
    });
  },
};
