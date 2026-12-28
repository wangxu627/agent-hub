const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const PORT = process.env.PORT ? Number(process.env.PORT) : 3000;
const HOST = process.env.HOST || '0.0.0.0';
const DATA_FILE = path.join(__dirname, 'data.json');
const BACKUP_FILE = path.join(__dirname, 'data.backup.json');

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
};

const sseClients = new Set();

function createInitialData() {
  return {
    version: 1,
    tasks: [],
    logs: [],
  };
}

function readData() {
  try {
    if (!fs.existsSync(DATA_FILE)) {
      const initial = createInitialData();
      fs.writeFileSync(DATA_FILE, JSON.stringify(initial, null, 2), 'utf8');
      return initial;
    }
    const raw = fs.readFileSync(DATA_FILE, 'utf8');
    const parsed = JSON.parse(raw);
    return {
      version: typeof parsed.version === 'number' ? parsed.version : 1,
      tasks: Array.isArray(parsed.tasks) ? parsed.tasks : [],
      logs: Array.isArray(parsed.logs) ? parsed.logs : [],
    };
  } catch (err) {
    console.error('Failed to read data.json:', err);
    return createInitialData();
  }
}

function writeData(data) {
  const json = JSON.stringify(data, null, 2);
  if (fs.existsSync(DATA_FILE)) {
    try {
      fs.copyFileSync(DATA_FILE, BACKUP_FILE);
    } catch {
      // ignore backup copy errors
    }
  }
  const tmpFile = `${DATA_FILE}.tmp`;
  fs.writeFileSync(tmpFile, json, 'utf8');
  try {
    fs.renameSync(tmpFile, DATA_FILE);
  } catch {
    fs.writeFileSync(DATA_FILE, json, 'utf8');
    try {
      fs.unlinkSync(tmpFile);
    } catch {
      // ignore cleanup error
    }
  }
}

function broadcastUpdate(data) {
  const payload = `event: sync\ndata: ${JSON.stringify(data)}\n\n`;
  for (const res of sseClients) {
    try {
      res.write(payload);
    } catch {
      sseClients.delete(res);
    }
  }
}

function sendJson(res, statusCode, body) {
  const json = JSON.stringify(body);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(json);
}

function parseRequestBody(req) {
  return new Promise((resolve, reject) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk;
      if (raw.length > 15 * 1024 * 1024) {
        reject(new Error('内容或图片体积过大（上限 15MB）'));
        req.destroy();
      }
    });
    req.on('end', () => {
      if (!raw.trim()) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new Error('Invalid JSON'));
      }
    });
    req.on('error', reject);
  });
}

function makeLog({ actor, action, task, details }) {
  return {
    id: crypto.randomUUID(),
    timestamp: new Date().toISOString(),
    actor: actor || 'WX',
    action,
    taskId: task ? task.id : null,
    taskTitle: task ? task.title : '',
    moduleTag: task ? task.moduleTag || '' : '',
    details: details || '',
  };
}

function validateActor(actor) {
  if (typeof actor !== 'string') return null;
  const cleaned = actor.replace(/[\r\n\t]+/g, ' ').trim();
  return cleaned ? cleaned.slice(0, 64) : null;
}

function sanitizeImages(images) {
  if (!Array.isArray(images)) return [];
  return images
    .filter((item) => typeof item === 'string' && /^data:image\/[a-zA-Z0-9.+-]+;base64,/.test(item))
    .slice(0, 6);
}

function sanitizeAttachments(attachments) {
  if (!Array.isArray(attachments)) return [];
  return attachments
    .filter((item) => item && typeof item === 'object' && typeof item.name === 'string')
    .slice(0, 10)
    .map((item) => ({
      id: String(item.id || crypto.randomUUID()),
      name: String(item.name).slice(0, 160),
      mimeType: String(item.mimeType || 'application/octet-stream'),
      size: Number(item.size || 0),
      ext: String(item.ext || ''),
      isText: Boolean(item.isText),
      dataUrl: typeof item.dataUrl === 'string' ? item.dataUrl : undefined,
      content: typeof item.content === 'string' ? item.content : undefined,
      uploadedAt: String(item.uploadedAt || new Date().toISOString()),
    }));
}

const server = http.createServer(async (req, res) => {
  const urlObj = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
  const pathname = urlObj.pathname;

  // SSE stream for real-time updates
  if (req.method === 'GET' && pathname === '/api/events') {
    res.writeHead(200, {
      'Content-Type': 'text/event-stream; charset=utf-8',
      'Cache-Control': 'no-cache, no-transform',
      Connection: 'keep-alive',
    });
    res.write(`event: sync\ndata: ${JSON.stringify(readData())}\n\n`);
    sseClients.add(res);
    req.on('close', () => {
      sseClients.delete(res);
    });
    return;
  }

  // Get full state
  if (req.method === 'GET' && pathname === '/api/state') {
    sendJson(res, 200, readData());
    return;
  }

  // Create task
  if (req.method === 'POST' && pathname === '/api/tasks') {
    try {
      const body = await parseRequestBody(req);
      const rawTitle = String(body.title || '').trim();
      const rawDesc = String(body.description || '').trim();
      const rawNote = String(body.note || body.moduleTag || '').trim();
      const images = sanitizeImages(body.images);
      const attachments = sanitizeAttachments(body.attachments);

      let title = rawTitle;
      if (!title) {
        if (rawNote) {
          title = rawNote;
        } else if (images.length > 0) {
          title = `截图待办 (${images.length}张)`;
        } else if (attachments.length > 0) {
          title =
            attachments.length === 1
              ? `附件待办：${attachments[0].name}`
              : `附件待办 (${attachments.length}个文件)`;
        } else {
          sendJson(res, 400, { error: '请输入文字、备注、图片或上传附件' });
          return;
        }
      }

      const actor = validateActor(body.actor) || 'WX';
      const now = new Date().toISOString();
      const task = {
        id: crypto.randomUUID(),
        title,
        description: rawDesc,
        moduleTag: rawNote,
        priority: ['high', 'medium', 'low'].includes(body.priority) ? body.priority : 'medium',
        images,
        attachments,
        status: 'unclaimed', // unclaimed | claimed | completed
        assignee: null, // null | 'WX' | 'Amoe'
        createdBy: actor,
        createdAt: now,
        updatedAt: now,
        claimedAt: null,
        completedAt: null,
        completedBy: null,
        completionNote: '',
      };

      const data = readData();
      data.tasks.unshift(task);
      const notePart = task.moduleTag ? ` [备注: ${task.moduleTag}]` : '';
      const imgPart = images.length > 0 ? ` [附 ${images.length} 张图片]` : '';
      const attPart = attachments.length > 0 ? ` [附 ${attachments.length} 个文件]` : '';
      data.logs.unshift(
        makeLog({
          actor,
          action: 'add',
          task,
          details: `新建任务${notePart}${imgPart}${attPart}`,
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 201, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Claim task
  if (req.method === 'POST' && pathname.match(/^\/api\/tasks\/[^/]+\/claim$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const assignee = validateActor(body.assignee);
      const actor = validateActor(body.actor) || assignee;
      if (!assignee) {
        sendJson(res, 400, { error: '请提供认领人名称' });
        return;
      }
      const data = readData();
      const task = data.tasks.find((t) => t.id === id);
      if (!task) {
        sendJson(res, 404, { error: '任务不存在或已被删除' });
        return;
      }
      if (task.status === 'claimed') {
        sendJson(res, 409, {
          error: `认领冲突：该任务已被 ${task.assignee} 认领处理中，避免重复修改！`,
          state: data,
        });
        return;
      }
      if (task.status === 'completed') {
        sendJson(res, 409, {
          error: `该任务已由 ${task.completedBy || task.assignee} 标注完成，如需修改请先重新打开。`,
          state: data,
        });
        return;
      }

      const now = new Date().toISOString();
      task.status = 'claimed';
      task.assignee = assignee;
      task.claimedAt = now;
      task.updatedAt = now;

      data.logs.unshift(
        makeLog({
          actor,
          action: 'claim',
          task,
          details: actor === assignee ? `${assignee} 认领了该任务` : `${actor} 将任务分配给 ${assignee}`,
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Complete task
  if (req.method === 'POST' && pathname.match(/^\/api\/tasks\/[^/]+\/complete$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor);
      const note = String(body.note || '').trim();
      const data = readData();
      const task = data.tasks.find((t) => t.id === id);
      if (!task) {
        sendJson(res, 404, { error: '任务不存在或已被删除' });
        return;
      }
      if (task.status === 'completed') {
        sendJson(res, 409, { error: '该任务已经标注完成', state: data });
        return;
      }

      const who = actor || task.assignee || 'WX';
      const now = new Date().toISOString();
      task.status = 'completed';
      if (!task.assignee) {
        task.assignee = who;
        task.claimedAt = now;
      }
      task.completedAt = now;
      task.completedBy = who;
      task.completionNote = note;
      task.updatedAt = now;

      data.logs.unshift(
        makeLog({
          actor: who,
          action: 'complete',
          task,
          details: note ? `标注完成 · 修改说明：${note}` : '标注完成',
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Release task back to pool
  if (req.method === 'POST' && pathname.match(/^\/api\/tasks\/[^/]+\/release$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor) || 'WX';
      const reason = String(body.reason || '').trim();
      const data = readData();
      const task = data.tasks.find((t) => t.id === id);
      if (!task) {
        sendJson(res, 404, { error: '任务不存在' });
        return;
      }
      if (task.status !== 'claimed') {
        sendJson(res, 409, { error: '只能将处理中的任务退回总表', state: data });
        return;
      }

      const prevAssignee = task.assignee;
      task.status = 'unclaimed';
      task.assignee = null;
      task.claimedAt = null;
      task.updatedAt = new Date().toISOString();

      data.logs.unshift(
        makeLog({
          actor,
          action: 'release',
          task,
          details: reason
            ? `从 ${prevAssignee} 退回总任务池 · 原因：${reason}`
            : `从 ${prevAssignee} 退回总任务池`,
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Transfer task between WX and Amoe
  if (req.method === 'POST' && pathname.match(/^\/api\/tasks\/[^/]+\/transfer$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor) || 'WX';
      const target = validateActor(body.target);
      const note = String(body.note || '').trim();
      if (!target) {
        sendJson(res, 400, { error: '目标认领人无效' });
        return;
      }
      const data = readData();
      const task = data.tasks.find((t) => t.id === id);
      if (!task) {
        sendJson(res, 404, { error: '任务不存在' });
        return;
      }
      if (task.status !== 'claimed') {
        sendJson(res, 409, { error: '只能转交进行中的任务', state: data });
        return;
      }
      if (task.assignee === target) {
        sendJson(res, 409, { error: `任务当前已在 ${target} 名下`, state: data });
        return;
      }

      const prev = task.assignee;
      const now = new Date().toISOString();
      task.assignee = target;
      task.claimedAt = now;
      task.updatedAt = now;

      data.logs.unshift(
        makeLog({
          actor,
          action: 'transfer',
          task,
          details: note ? `从 ${prev} 转交给 ${target} · 备注：${note}` : `从 ${prev} 转交给 ${target}`,
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Reopen completed task
  if (req.method === 'POST' && pathname.match(/^\/api\/tasks\/[^/]+\/reopen$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor) || 'WX';
      const toPool = Boolean(body.toPool);
      const reason = String(body.reason || '').trim();
      const data = readData();
      const task = data.tasks.find((t) => t.id === id);
      if (!task) {
        sendJson(res, 404, { error: '任务不存在' });
        return;
      }
      if (task.status !== 'completed') {
        sendJson(res, 409, { error: '只能重新打开已完成的任务', state: data });
        return;
      }

      const now = new Date().toISOString();
      if (toPool || !task.assignee) {
        task.status = 'unclaimed';
        task.assignee = null;
        task.claimedAt = null;
      } else {
        task.status = 'claimed';
      }
      task.completedAt = null;
      task.completedBy = null;
      task.updatedAt = now;

      const targetDesc = task.status === 'unclaimed' ? '放回总任务池' : `恢复至 ${task.assignee} 进行中`;
      data.logs.unshift(
        makeLog({
          actor,
          action: 'reopen',
          task,
          details: reason ? `重新打开任务（${targetDesc}）· 原因：${reason}` : `重新打开任务（${targetDesc}）`,
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Update task content / progress note
  if (req.method === 'PATCH' && pathname.match(/^\/api\/tasks\/[^/]+$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor) || 'WX';
      const data = readData();
      const task = data.tasks.find((t) => t.id === id);
      if (!task) {
        sendJson(res, 404, { error: '任务不存在' });
        return;
      }

      const changes = [];
      if (body.title !== undefined) {
        const nextTitle = String(body.title).trim();
        if (!nextTitle) {
          sendJson(res, 400, { error: '任务标题不能为空' });
          return;
        }
        if (nextTitle !== task.title) {
          changes.push(`标题「${task.title}」→「${nextTitle}」`);
          task.title = nextTitle;
        }
      }
      if (body.description !== undefined) {
        const nextDesc = String(body.description).trim();
        if (nextDesc !== task.description) {
          changes.push('更新了任务描述');
          task.description = nextDesc;
        }
      }
      if (body.moduleTag !== undefined) {
        const nextTag = String(body.moduleTag).trim();
        if (nextTag !== task.moduleTag) {
          changes.push(`模块「${task.moduleTag || '无'}」→「${nextTag || '无'}」`);
          task.moduleTag = nextTag;
        }
      }
      if (body.priority !== undefined && ['high', 'medium', 'low'].includes(body.priority)) {
        if (body.priority !== task.priority) {
          const map = { high: '高', medium: '中', low: '低' };
          changes.push(`优先级「${map[task.priority]}」→「${map[body.priority]}」`);
          task.priority = body.priority;
        }
      }
      if (body.completionNote !== undefined) {
        const nextNote = String(body.completionNote).trim();
        if (nextNote !== task.completionNote) {
          changes.push(`修改说明更新为：${nextNote || '无'}`);
          task.completionNote = nextNote;
        }
      }
      if (body.images !== undefined) {
        const nextImages = sanitizeImages(body.images);
        const prevCount = Array.isArray(task.images) ? task.images.length : 0;
        if (JSON.stringify(nextImages) !== JSON.stringify(task.images || [])) {
          changes.push(`更新了附件图片（${prevCount} → ${nextImages.length} 张）`);
          task.images = nextImages;
        }
      }
      if (body.attachments !== undefined) {
        const nextAtts = sanitizeAttachments(body.attachments);
        const prevAtts = Array.isArray(task.attachments) ? task.attachments : [];
        if (JSON.stringify(nextAtts.map((a) => a.id)) !== JSON.stringify(prevAtts.map((a) => a.id))) {
          changes.push(`更新了文件附件（${prevAtts.length} → ${nextAtts.length} 个）`);
          task.attachments = nextAtts;
        }
      }

      const editNote = String(body.editNote || '').trim();
      if (editNote) {
        changes.push(`修改记录：${editNote}`);
      }

      if (changes.length === 0) {
        sendJson(res, 200, { task, state: data });
        return;
      }

      task.updatedAt = new Date().toISOString();
      data.logs.unshift(
        makeLog({
          actor,
          action: 'edit',
          task,
          details: changes.join('；'),
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { task, state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Delete task
  if (req.method === 'DELETE' && pathname.match(/^\/api\/tasks\/[^/]+$/)) {
    try {
      const id = pathname.split('/')[3];
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor) || 'WX';
      const data = readData();
      const idx = data.tasks.findIndex((t) => t.id === id);
      if (idx === -1) {
        sendJson(res, 404, { error: '任务不存在' });
        return;
      }
      const [removed] = data.tasks.splice(idx, 1);
      data.logs.unshift(
        makeLog({
          actor,
          action: 'delete',
          task: removed,
          details: `删除任务（原状态：${
            removed.status === 'unclaimed'
              ? '待认领'
              : removed.status === 'claimed'
              ? `${removed.assignee} 处理中`
              : '已完成'
          }）`,
        })
      );
      data.version += 1;
      writeData(data);
      broadcastUpdate(data);
      sendJson(res, 200, { state: data });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Import state backup
  if (req.method === 'POST' && pathname === '/api/import') {
    try {
      const body = await parseRequestBody(req);
      const actor = validateActor(body.actor) || 'WX';
      const incoming = body.data || body;
      if (!Array.isArray(incoming.tasks) || !Array.isArray(incoming.logs)) {
        sendJson(res, 400, { error: '导入文件格式不正确（需要包含 tasks 和 logs）' });
        return;
      }
      const current = readData();
      const next = {
        version: current.version + 1,
        tasks: incoming.tasks,
        logs: [
          makeLog({
            actor,
            action: 'import',
            task: null,
            details: `导入备份数据（${incoming.tasks.length} 条任务，${incoming.logs.length} 条历史记录）`,
          }),
          ...incoming.logs,
        ],
      };
      writeData(next);
      broadcastUpdate(next);
      sendJson(res, 200, { state: next });
    } catch (err) {
      sendJson(res, 400, { error: err.message });
    }
    return;
  }

  // Static file serving
  let reqPath = pathname === '/' ? '/index.html' : pathname;
  const safePath = path.normalize(reqPath).replace(/^(\.\.[/\\])+/, '');
  const fullPath = path.join(__dirname, safePath);

  if (
    !fullPath.startsWith(__dirname) ||
    safePath.endsWith('data.json') ||
    safePath.endsWith('data.backup.json') ||
    safePath.endsWith('server.js')
  ) {
    res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('Forbidden');
    return;
  }

  fs.readFile(fullPath, (err, content) => {
    if (err) {
      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Not Found');
      return;
    }
    const ext = path.extname(fullPath).toLowerCase();
    res.writeHead(200, {
      'Content-Type': MIME_TYPES[ext] || 'application/octet-stream',
      'Cache-Control': 'no-store',
    });
    res.end(content);
  });
});

readData();

server.listen(PORT, HOST, () => {
  console.log(`Team Todo server running at http://localhost:${PORT}`);
  console.log(`Data persisted at ${DATA_FILE}`);
});
