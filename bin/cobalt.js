#!/usr/bin/env node
// Cobalt launcher for npm / npx.
// The first time (and on every new version) it prepares an isolated Python environment in
// ~/.cobalt/npm-venv with the code shipped in this package; after that it just runs it.
'use strict';

const { spawn, spawnSync } = require('child_process');
const fs = require('fs');
const https = require('https');
const os = require('os');
const path = require('path');

const PKG_ROOT = path.resolve(__dirname, '..');
const VERSION = require(path.join(PKG_ROOT, 'package.json')).version;
const HOME = process.env.COBALT_HOME || path.join(os.homedir(), '.cobalt');
const VENV = path.join(HOME, 'npm-venv');
const IS_WIN = process.platform === 'win32';
const VENV_PY = IS_WIN ? path.join(VENV, 'Scripts', 'python.exe') : path.join(VENV, 'bin', 'python');
const MARKER = path.join(VENV, '.cobalt-version');
const COLOR = process.stderr.isTTY;

function paint(code, text) {
  return COLOR ? `\x1b[${code}m${text}\x1b[0m` : text;
}

function log(message) {
  process.stderr.write(`${paint('1;34', '◆')} ${message}\n`);
}

function fail(message) {
  process.stderr.write(`${paint('31', '✗')} ${message}\n`);
  process.exit(1);
}

function run(command, args) {
  const result = spawnSync(command, args, { stdio: 'inherit', windowsHide: true });
  return result.status === 0;
}

function findPython() {
  const candidates = [];
  if (process.env.COBALT_PYTHON) candidates.push([process.env.COBALT_PYTHON, []]);
  if (IS_WIN) candidates.push(['py', ['-3']], ['python', []], ['python3', []]);
  else candidates.push(['python3', []], ['python', []]);
  const check = 'import sys; print("%d.%d" % sys.version_info[:2]); sys.exit(0 if sys.version_info >= (3, 9) else 1)';
  for (const [command, prefix] of candidates) {
    const result = spawnSync(command, [...prefix, '-c', check], { encoding: 'utf8', windowsHide: true, timeout: 30000 });
    if (result.status === 0 && result.stdout) {
      return { command, prefix, version: result.stdout.trim() };
    }
  }
  return null;
}

function pythonHint() {
  if (IS_WIN) return 'Install it with: winget install Python.Python.3.12  (or from https://www.python.org/downloads/)';
  if (process.platform === 'darwin') return 'Install it with: brew install python  (or xcode-select --install)';
  return 'Install it with your system package manager, for example: sudo apt install python3';
}

function download(url, destination, redirects = 5) {
  return new Promise((resolve, reject) => {
    https.get(url, (response) => {
      if (response.statusCode >= 300 && response.statusCode < 400 && response.headers.location && redirects > 0) {
        response.resume();
        resolve(download(new URL(response.headers.location, url).toString(), destination, redirects - 1));
        return;
      }
      if (response.statusCode !== 200) {
        response.resume();
        reject(new Error(`HTTP ${response.statusCode} while downloading ${url}`));
        return;
      }
      const file = fs.createWriteStream(destination);
      response.pipe(file);
      file.on('finish', () => file.close(resolve));
      file.on('error', reject);
    }).on('error', reject);
  });
}

function pipWorks() {
  return fs.existsSync(VENV_PY) && spawnSync(VENV_PY, ['-m', 'pip', '--version'], { windowsHide: true }).status === 0;
}

async function createVenv(python) {
  fs.rmSync(VENV, { recursive: true, force: true });
  const quiet = { stdio: 'ignore', windowsHide: true };
  if (spawnSync(python.command, [...python.prefix, '-m', 'venv', VENV], quiet).status === 0 && pipWorks()) return;
  // Debian/Ubuntu without python3-venv: environment without pip + the official get-pip.py (no sudo needed).
  log('This Python has no ensurepip (python3-venv is missing): installing pip with get-pip.py…');
  fs.rmSync(VENV, { recursive: true, force: true });
  if (spawnSync(python.command, [...python.prefix, '-m', 'venv', '--without-pip', VENV], quiet).status !== 0) {
    fail('Could not create the Python environment. On Debian/Ubuntu: sudo apt install python3-venv');
  }
  const getPip = path.join(os.tmpdir(), `cobalt-get-pip-${process.pid}.py`);
  try {
    await download('https://bootstrap.pypa.io/get-pip.py', getPip);
    if (!run(VENV_PY, [getPip, '--quiet', '--disable-pip-version-check'])) throw new Error('get-pip.py failed');
  } catch (error) {
    fail(`Could not install pip in the environment (${error.message}). On Debian/Ubuntu: sudo apt install python3-venv`);
  } finally {
    fs.rmSync(getPip, { force: true });
  }
}

function copyTree(source, destination) {
  fs.mkdirSync(destination, { recursive: true });
  for (const entry of fs.readdirSync(source, { withFileTypes: true })) {
    if (entry.name === '__pycache__') continue;
    const from = path.join(source, entry.name);
    const to = path.join(destination, entry.name);
    if (entry.isDirectory()) copyTree(from, to);
    else fs.copyFileSync(from, to);
  }
}

function stageSources() {
  // pip builds inside the package folder; with "npm i -g" that folder may be read-only.
  const stage = fs.mkdtempSync(path.join(os.tmpdir(), 'cobalt-src-'));
  for (const name of ['pyproject.toml', 'README.md']) fs.copyFileSync(path.join(PKG_ROOT, name), path.join(stage, name));
  copyTree(path.join(PKG_ROOT, 'cobalt_code'), path.join(stage, 'cobalt_code'));
  return stage;
}

async function setup() {
  const python = findPython();
  if (!python) fail(`Cobalt needs Python 3.9 or newer and it was not found. ${pythonHint()}`);
  log(`Setting up Cobalt ${VERSION} with Python ${python.version} (only this once, it takes a minute)…`);
  fs.mkdirSync(HOME, { recursive: true });
  if (!pipWorks()) await createVenv(python);
  const pip = (args) => run(VENV_PY, ['-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', ...args]);
  const stage = stageSources();
  try {
    if (!pip(['--upgrade', '--force-reinstall', '--no-deps', stage]) || !pip([stage])) {
      fail('Installing Cobalt into the Python environment failed. Try again or delete ' + VENV);
    }
  } finally {
    fs.rmSync(stage, { recursive: true, force: true });
  }
  fs.writeFileSync(MARKER, VERSION);
  log('Ready.\n');
}

function installed() {
  try {
    return fs.existsSync(VENV_PY) && fs.readFileSync(MARKER, 'utf8').trim() === VERSION;
  } catch {
    return false;
  }
}

async function main() {
  if (!installed() || process.env.COBALT_REINSTALL === '1') await setup();
  const child = spawn(VENV_PY, ['-m', 'cobalt_code', ...process.argv.slice(2)], { stdio: 'inherit' });
  // Ctrl+C reaches both processes: Cobalt handles it, the launcher just waits.
  process.on('SIGINT', () => {});
  process.on('SIGTERM', () => child.kill('SIGTERM'));
  child.on('error', (error) => fail(`Could not start Cobalt: ${error.message}. Try COBALT_REINSTALL=1`));
  child.on('exit', (code, signal) => {
    process.exit(code !== null ? code : 128 + (os.constants.signals[signal] || 1));
  });
}

main().catch((error) => fail(error && error.message ? error.message : String(error)));
