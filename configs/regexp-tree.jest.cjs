// Exercise the current working copy through the package entry and Jest's own loader.
module.exports = {
  rootDir: process.cwd(),
  transform: { "^.+\\.ts$": require.resolve("./jest-typescript.cjs") },
};
