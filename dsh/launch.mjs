import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import { access, mkdir, mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, isAbsolute, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectDir = fileURLToPath(new URL('../', import.meta.url));
const uvVersion = '0.13.13';
const pythonVersion = '3.12.16';
const uvArchive = 'uv-x86_64-pc-windows-msvc.zip';
const uvUrl = `https://github.com/astral-sh/uv/releases/download/${uvVersion}/${uvArchive}`;
const archiveHash = 'b656d0fee47bfac6d2656743c74131b248aaadcfa7359fa0b0c05b07d8ed576a';
const executableHash = '4a12fcdd93f9502ee58f5919c4492c70ceeff9380990f5a8eb296837afa2defd';

async function sha256(path) {
  const hash = createHash('sha256');
  for await (const chunk of createReadStream(path)) hash.update(chunk);
  return hash.digest('hex');
}

async function exists(path) {
  try {
    await access(path);
    return true;
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return false;
  }
}

async function validateDigest(path, expected) {
  if (await sha256(path) !== expected) {
    throw new Error(`SHA-256 mismatch for ${path}`);
  }
}

function run(executable, args, { env = process.env, timeout, passthrough = false } = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(executable, args, {
      // A long-lived server working inside the plugin folder blocks Windows updates.
      cwd: passthrough ? dirname(executable) : projectDir,
      env,
      windowsHide: true,
      stdio: passthrough ? 'inherit' : ['ignore', process.stderr, process.stderr],
      signal: timeout ? AbortSignal.timeout(timeout) : undefined,
    });
    child.once('error', reject);
    child.once('close', (code, signal) => {
      if (code === 0) resolve();
      else reject(new Error(`${executable} exited with ${signal ?? code}`));
    });
  });
}

async function prepareUv(root) {
  const binDir = join(root, `uv-${uvVersion}`);
  const uvPath = join(binDir, 'uv.exe');
  await mkdir(binDir, { recursive: true });
  if (await exists(uvPath) && await sha256(uvPath) === executableHash) {
    return uvPath;
  }

  const staging = await mkdtemp(join(binDir, 'download-'));
  try {
    const archive = join(staging, uvArchive);
    const system = join(process.env.SystemRoot ?? 'C:\\Windows', 'System32');
    console.error(`[Research Dialogue] Downloading uv ${uvVersion}.`);
    await run(join(system, 'curl.exe'), [
      '--fail', '--location', '--silent', '--show-error', '--proto', '=https',
      '--proto-redir', '=https', '--connect-timeout', '15', '--max-time', '75',
      '--output', archive, uvUrl,
    ], { timeout: 80_000 });
    await validateDigest(archive, archiveHash);
    await run(join(system, 'tar.exe'), ['-xf', archive, '-C', staging, 'uv.exe'], {
      timeout: 15_000,
    });
    const stagedExecutable = join(staging, 'uv.exe');
    await validateDigest(stagedExecutable, executableHash);
    try {
      await rename(stagedExecutable, uvPath);
    } catch (error) {
      // Another probe may have installed the same verified binary first.
      if (!(await exists(uvPath))) throw error;
      await validateDigest(uvPath, executableHash);
    }
    return uvPath;
  } finally {
    await rm(staging, { recursive: true, force: true });
  }
}

async function preparePython(root) {
  const lock = await readFile(join(projectDir, 'uv.lock'));
  const metadata = await readFile(join(projectDir, 'pyproject.toml'));
  const revision = createHash('sha256').update(lock).update('\0').update(metadata)
    .digest('hex').slice(0, 20);
  const environment = join(root, `python-${pythonVersion}-${revision}`);
  const python = join(environment, 'Scripts', 'python.exe');
  const ready = join(environment, '.research-dialogue-ready');
  if (await exists(ready) && await exists(python)) return python;

  const uvPath = await prepareUv(root);
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !/^(UV_|PIP_|VIRTUAL_ENV$)/i.test(key)));
  Object.assign(env, {
    UV_CACHE_DIR: join(root, 'cache'),
    UV_PYTHON_INSTALL_DIR: join(root, 'python'),
    UV_PROJECT_ENVIRONMENT: environment,
    UV_HTTP_TIMEOUT: '35',
    UV_HTTP_RETRIES: '1',
  });
  console.error(`[Research Dialogue] Preparing Python ${pythonVersion} and locked packages in ${root}.`);
  const basePython = join(env.UV_PYTHON_INSTALL_DIR,
    `cpython-${pythonVersion}-windows-x86_64-none`, 'python.exe');
  if (!(await exists(basePython))) {
    try {
      await run(uvPath, [
        '--no-config', '--no-progress', 'python', 'install', '--no-bin', '--no-registry',
        `cpython@${pythonVersion}`,
      ], { env, timeout: 90_000 });
    } catch (error) {
      // uv can finish extracting Python and then fail to create a Windows minor-version junction.
      if (!(await exists(basePython))) throw error;
      console.error('[Research Dialogue] Trying the exact Python executable without the optional version junction.');
    }
  }
  await run(uvPath, [
    '--no-config', '--no-progress', 'sync', '--project', projectDir,
    '--locked', '--no-dev', '--no-install-project', '--no-build',
    '--no-python-downloads', '--python', basePython,
  ], { env, timeout: 120_000 });
  await access(python);
  await writeFile(ready, `${pythonVersion}\n`);
  return python;
}

async function main() {
  if (process.platform !== 'win32' || process.arch !== 'x64') {
    throw new Error('This DSH bundle supports Windows x64. Use the Python package on other platforms.');
  }
  const cacheRoot = process.env.RESEARCH_DIALOGUE_RUNTIME_DIR ||
    (process.env.LOCALAPPDATA && join(process.env.LOCALAPPDATA, 'ResearchDialogue', 'runtime'));
  if (!cacheRoot || !isAbsolute(cacheRoot)) {
    throw new Error('Set LOCALAPPDATA or set RESEARCH_DIALOGUE_RUNTIME_DIR to an absolute local path.');
  }
  const python = await preparePython(cacheRoot);
  const args = process.argv.slice(2);
  if (args.length === 1 && args[0] === '--bootstrap-only') {
    console.log(python);
    return;
  }

  // Isolated mode omits user-site modules and ignores ambient PYTHONPATH.
  const display = args.length === 1 && args[0] === '--record-display';
  const entry = display ? 'research_dialogue.display' : 'research_dialogue.server';
  const runServer = "import runpy,sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module('" + entry + "', run_name='__main__')";
  await run(python, ['-I', '-B', '-u', '-c', runServer, join(projectDir, 'src'), ...args], {
    passthrough: true,
  });
}

main().catch((error) => {
  console.error(`[Research Dialogue] MCP startup failed: ${error.message}`);
  console.error('[Research Dialogue] Review the error in the DSH host log and retry after resolving it.');
  process.exitCode = 1;
});
