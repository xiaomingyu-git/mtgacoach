const { app, BrowserWindow, dialog, Menu, shell } = require('electron');
const { spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const { readFileSync, statSync } = require('node:fs');
const path = require('node:path');
const { createInterface } = require('node:readline');

let window;
let backend;
let quitting = false;

function dataRoot() {
  if (process.env.REPLAYCOACH_HOME) return path.resolve(process.env.REPLAYCOACH_HOME);
  if (!app.isPackaged) return app.getAppPath();

  const userData = app.getPath('userData');
  const config = path.join(userData, 'data-root.txt');
  let root;
  try {
    root = readFileSync(config, 'utf8').trim();
  } catch (error) {
    if (error.code === 'ENOENT') return userData;
    throw error;
  }
  if (!path.isAbsolute(root) || !statSync(root, { throwIfNoEntry: false })?.isDirectory()) {
    throw new Error(`请在 ${config} 中填写一个现有数据目录的绝对路径。`);
  }
  return root;
}

function startBackend(token) {
  const project = app.getAppPath();
  const command = app.isPackaged
    ? path.join(process.resourcesPath, 'backend', 'replaycoach-server')
    : process.env.REPLAYCOACH_PYTHON || 'python3.11';
  const args = app.isPackaged ? [] : [path.join(project, 'desktop', 'server.py')];
  const env = { ...process.env, REPLAYCOACH_DESKTOP_TOKEN: token, REPLAYCOACH_HOME: dataRoot() };
  delete env.PYTHONHOME;
  delete env.PYTHONPATH;
  if (!app.isPackaged) env.PYTHONPATH = path.join(project, 'src');

  const child = spawn(command, args, { env, stdio: ['pipe', 'pipe', 'pipe'] });
  backend = child;
  child.stdin.on('error', () => {});
  let diagnostics = '';
  child.stderr.setEncoding('utf8').on('data', (chunk) => {
    diagnostics = (diagnostics + chunk).slice(-4000);
  });

  return new Promise((resolve, reject) => {
    const output = createInterface({ input: child.stdout });
    const timeout = setTimeout(() => {
      reject(new Error(diagnostics.trim() || '等待后台服务启动超时。'));
      child.kill();
    }, 20000);
    child.on('error', (error) => {
      clearTimeout(timeout);
      output.close();
      reject(error);
    });
    child.on('close', (code, signal) => {
      clearTimeout(timeout);
      backend = undefined;
      const error = new Error(diagnostics.trim() || `后台服务已退出（${signal || code}）。`);
      if (!quitting && window) fatalError(error);
      reject(error);
    });
    output.once('line', (line) => {
      clearTimeout(timeout);
      try {
        const { port } = JSON.parse(line);
        if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('后台服务返回了无效端口。');
        resolve(`http://127.0.0.1:${port}`);
      } catch (error) {
        reject(error);
      }
    });
  });
}

function setApplicationMenu() {
  const isMac = process.platform === 'darwin';
  const appMenu = {
    label: app.name,
    submenu: [
      { role: 'about', label: `关于 ${app.name}` },
      { type: 'separator' },
      { role: 'hide', label: `隐藏 ${app.name}` },
      { role: 'hideOthers', label: '隐藏其他应用' },
      { role: 'unhide', label: '显示全部' },
      { type: 'separator' },
      { role: 'quit', label: `退出 ${app.name}` },
    ],
  };
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(isMac ? [appMenu] : []),
    {
      label: '编辑',
      submenu: [
        { role: 'undo', label: '撤销' },
        { role: 'redo', label: '重做' },
        { type: 'separator' },
        { role: 'cut', label: '剪切' },
        { role: 'copy', label: '复制' },
        { role: 'paste', label: '粘贴' },
        { role: 'selectAll', label: '全选' },
      ],
    },
    {
      label: '显示',
      submenu: [
        { role: 'reload', label: '重新加载' },
        { role: 'forceReload', label: '强制重新加载' },
        { role: 'toggleDevTools', label: '开发者工具' },
        { type: 'separator' },
        { role: 'resetZoom', label: '实际大小' },
        { role: 'zoomIn', label: '放大' },
        { role: 'zoomOut', label: '缩小' },
        { role: 'togglefullscreen', label: '切换全屏' },
      ],
    },
    {
      label: '窗口',
      submenu: [
        { role: 'minimize', label: '最小化' },
        { role: 'zoom', label: '缩放窗口' },
        { role: 'close', label: '关闭窗口' },
      ],
    },
  ]));
}

async function openWindow() {
  const token = randomBytes(32).toString('hex');
  const origin = await startBackend(token);
  if (quitting) return;

  window = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 780,
    minHeight: 520,
    show: false,
    webPreferences: { nodeIntegration: false, contextIsolation: true, sandbox: true },
  });
  const contents = window.webContents;
  contents.session.webRequest.onBeforeSendHeaders({ urls: ['http://127.0.0.1/*'] }, (details, callback) => {
    if (details.url.startsWith(`${origin}/`)) details.requestHeaders['X-ReplayCoach-Token'] = token;
    callback({ requestHeaders: details.requestHeaders });
  });
  contents.session.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  contents.on('will-navigate', (event, url) => {
    if (!url.startsWith(`${origin}/`)) event.preventDefault();
  });
  contents.on('will-redirect', (event, url) => {
    if (!url.startsWith(`${origin}/`)) event.preventDefault();
  });
  contents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('https://')) void shell.openExternal(url).catch(console.error);
    return { action: 'deny' };
  });
  window.once('ready-to-show', () => window?.show());
  window.once('closed', () => { window = undefined; });
  await window.loadURL(`${origin}/`);
}

function fatalError(error) {
  if (quitting) return;
  dialog.showErrorBox('ReplayCoach 无法运行', error.message);
  app.quit();
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (window?.isMinimized()) window.restore();
    window?.focus();
  });
  app.on('window-all-closed', () => app.quit());
  app.on('before-quit', () => {
    quitting = true;
    // The backend also sees EOF if Electron closes unexpectedly.
    backend?.stdin.end();
  });
  app.whenReady().then(() => {
    setApplicationMenu();
    return openWindow();
  }).catch(fatalError);
}
