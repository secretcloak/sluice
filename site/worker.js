// Runs Sluice's rules beside the page, so that typing stays smooth while Python starts.
import { loadPyodide } from "./python/pyodide.mjs";

const ready = start();

async function start() {
  const [python, packages] = await Promise.all([
    loadPyodide(),
    fetch("./python/packages.zip").then((answer) => {
      if (!answer.ok) throw new Error(`packages.zip: ${answer.status}`);
      return answer.arrayBuffer();
    }),
  ]);
  const folder = python.runPython("import site; site.getsitepackages()[0]");
  python.unpackArchive(packages, "zip", { extractDir: folder });
  return python.runPython(`
import importlib, json
importlib.invalidate_caches()
from judge import judge
lambda text: json.dumps(judge(**json.loads(text)))
`);
}

ready.then(
  () => postMessage({ ready: true }),
  (error) => postMessage({ failed: String(error) }),
);

onmessage = async ({ data: { id, attempt } }) => {
  try {
    const judge = await ready;
    postMessage({ id, ...JSON.parse(judge(JSON.stringify(attempt))) });
  } catch (error) {
    postMessage({ id, failed: String(error) });
  }
};
