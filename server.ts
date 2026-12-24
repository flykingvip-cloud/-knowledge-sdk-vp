import 'dotenv/config';
import express from 'express';
import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  buildBridgeUrl,
  parseReadyPort,
  pickProxyHeaders,
} from './src/server-helpers.ts';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const PORT = Number.parseInt(process.env.PORT ?? '3000', 10);
const STATIC_UI_DIR = path.resolve(__dirname, 'src/knowledge_sdk/ui/static');
const PRODUCT_MANUAL_DIR = path.resolve(__dirname, 'docs/product-manual');
const BRIDGE_SCRIPT = path.resolve(__dirname, 'bridge_server.py');

class PythonBridgeManager {
  private child: ChildProcess | null = null;
  private port: number | null = null;
  private startPromise: Promise<number> | null = null;

  async ensureStarted(): Promise<number> {
    if (this.port !== null && this.child && this.child.exitCode === null) {
      return this.port;
    }
    if (this.startPromise) {
      return this.startPromise;
    }

    this.startPromise = new Promise<number>((resolve, reject) => {
      const proc = spawn('python3', ['-u', BRIDGE_SCRIPT], {
        cwd: __dirname,
        env: {
          ...process.env,
          PYTHONUNBUFFERED: '1',
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      this.child = proc;

      let stdoutBuffer = '';
      let stderrBuffer = '';
      let settled = false;

      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          proc.kill('SIGTERM');
          reject(new Error(`Timed out waiting for knowledge-sdk bridge: ${stderrBuffer}`));
        }
      }, 15000);

      proc.stdout?.on('data', (chunk: Buffer) => {
        stdoutBuffer += chunk.toString('utf-8');
        const detectedPort = parseReadyPort(stdoutBuffer);
        if (detectedPort !== null && !settled) {
          settled = true;
          clearTimeout(timer);
          this.port = detectedPort;
          resolve(detectedPort);
        }
      });

      proc.stderr?.on('data', (chunk: Buffer) => {
        const text = chunk.toString('utf-8');
        stderrBuffer += text;
        process.stderr.write(text);
      });

      proc.on('error', (err) => {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          reject(err);
        }
      });

      proc.on('exit', (code, signal) => {
        this.port = null;
        this.child = null;
        this.startPromise = null;
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          reject(
            new Error(
              `knowledge-sdk bridge exited before ready (code=${code}, signal=${signal}): ${stderrBuffer}`,
            ),
          );
        }
      });
    });

    try {
      return await this.startPromise;
    } catch (err) {
      this.startPromise = null;
      throw err;
    }
  }

  stop(): void {
    if (this.child && this.child.exitCode === null) {
      this.child.kill('SIGTERM');
    }
    this.child = null;
    this.port = null;
    this.startPromise = null;
  }
}

const bridge = new PythonBridgeManager();
const app = express();

// Root opens the authentic knowledge-sdk Workbench UI directly.
app.get('/', (_req, res) => {
  res.redirect(302, '/ui');
});

// Serve the Workbench HTML shell with safe headers compatible with iframe previews.
app.get(['/ui', '/ui/'], (_req, res) => {
  const indexPath = path.join(STATIC_UI_DIR, 'index.html');
  if (!fs.existsSync(indexPath)) {
    res.status(500).send('knowledge-sdk workbench UI not found.');
    return;
  }
  const html = fs.readFileSync(indexPath, 'utf-8');
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.send(html);
});

// Static assets for the Workbench UI (workbench.css, workbench.js, i18n.js).
app.use(
  '/ui/assets',
  express.static(STATIC_UI_DIR, {
    etag: false,
    setHeaders: (res) => {
      res.setHeader('Cache-Control', 'no-store');
      res.setHeader('X-Content-Type-Options', 'nosniff');
    },
  }),
);

// Print-ready Knowledge SDK Product Manual (cover, TOC, competitive analysis, demo screenshots, PDF).
app.get(['/manual', '/manual/'], (_req, res) => {
  const manualIndexPath = path.join(PRODUCT_MANUAL_DIR, 'index.html');
  if (!fs.existsSync(manualIndexPath)) {
    res.status(404).send('Product manual not found.');
    return;
  }
  const html = fs.readFileSync(manualIndexPath, 'utf-8');
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.send(html);
});

app.use(
  '/manual',
  express.static(PRODUCT_MANUAL_DIR, {
    etag: false,
    setHeaders: (res) => {
      res.setHeader('Cache-Control', 'no-store');
      res.setHeader('X-Content-Type-Options', 'nosniff');
    },
  }),
);

// Raw body middleware ONLY for proxied routes so HMAC SHA-256 body digests match byte-for-byte.
const rawBody = express.raw({ type: '*/*', limit: '48mb' });

async function proxyToBridge(req: express.Request, res: express.Response): Promise<void> {
  try {
    const port = await bridge.ensureStarted();
    const targetUrl = buildBridgeUrl(port, req.originalUrl);
    const headers = pickProxyHeaders(req.headers);
    const hasBody = req.method !== 'GET' && req.method !== 'HEAD';
    const bodyBuffer =
      hasBody && Buffer.isBuffer(req.body) && req.body.length > 0 ? req.body : undefined;

    const upstream = await fetch(targetUrl, {
      method: req.method,
      headers,
      body: bodyBuffer ? new Uint8Array(bodyBuffer) : undefined,
    });

    const responseBytes = Buffer.from(await upstream.arrayBuffer());
    const contentType = upstream.headers.get('content-type') ?? 'application/json; charset=utf-8';
    res.status(upstream.status);
    res.setHeader('Content-Type', contentType);
    res.setHeader('Cache-Control', 'no-store');
    res.send(responseBytes);
  } catch (err) {
    const message = err instanceof Error ? err.message : 'Bridge unavailable';
    res.status(502).json({ error: 'BridgeError', message });
  }
}

app.get('/ui/config', proxyToBridge);
app.post('/ui/demo/sign', rawBody, proxyToBridge);
app.all(/^\/ui\/ekf\/.*$/, rawBody, proxyToBridge);
app.all(/^\/v1(?:\/.*)?$/, rawBody, proxyToBridge);
app.all(/^\/v2\/admin\/.*$/, rawBody, proxyToBridge);
app.post('/v2/bridge:tombstone', rawBody, proxyToBridge);
app.post('/v2/learning:feedback', rawBody, proxyToBridge);

async function start(): Promise<void> {
  await bridge.ensureStarted();
  const server = app.listen(PORT, '0.0.0.0', () => {
    console.log(`Knowledge SDK Workbench listening on http://0.0.0.0:${PORT}/ui`);
  });

  const shutdown = () => {
    bridge.stop();
    server.close(() => process.exit(0));
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}

start().catch((err) => {
  console.error('Failed to start Knowledge SDK server:', err);
  process.exit(1);
});
