// Shared test harness: a fake TikBox stream and a real game subprocess.
//   Used by integration.mjs (M5 wiring) and soak.mjs (the stall soak).
//
// Nothing here touches the bridge's own modules: the point is that the tests
// drive the same seams the stream does.

import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import net from 'node:net';
import { spawn } from 'node:child_process';

const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';

export const ROOT = '/tmp/opencode';
export const STREAM = 'default';
export const GAME_DIR = new URL('../../game', import.meta.url).pathname;

export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export async function waitFor(fn, { timeout = 5000, interval = 25, label = 'condition' } = {}) {
  const started = Date.now();
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() - started > timeout) throw new Error(`timeout after ${timeout}ms waiting for ${label}`);
    await sleep(interval);
  }
}

export async function freePort() {
  const server = net.createServer();
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

export async function waitPort(port, timeout = 15000) {
  await waitFor(
    () =>
      new Promise((resolve) => {
        const socket = net.connect(port, '127.0.0.1');
        socket.once('connect', () => {
          socket.destroy();
          resolve(true);
        });
        socket.once('error', () => resolve(false));
      }),
    { timeout, interval: 100, label: `game port ${port}` }
  );
}

/** One unmasked server->client text frame (0x81). */
function wsTextFrame(text) {
  const payload = Buffer.from(text, 'utf8');
  const len = payload.length;
  let header;
  if (len < 126) {
    header = Buffer.from([0x81, len]);
  } else if (len < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x81;
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x81;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }
  return Buffer.concat([header, payload]);
}

/** The smallest useful TikBox: handshake, then broadcast text frames. */
export async function startFakeTikBox() {
  const sockets = new Set();
  const server = createServer((req, res) => {
    res.writeHead(404);
    res.end();
  });

  server.on('upgrade', (req, socket) => {
    const key = req.headers['sec-websocket-key'];
    const accept = createHash('sha1').update(key + GUID).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
        'Upgrade: websocket\r\n' +
        'Connection: Upgrade\r\n' +
        `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
    );
    socket.on('error', () => {});
    socket.on('data', (buf) => {
      // The only inbound frame we care about is the client's close.
      if (buf.length && (buf[0] & 0x0f) === 0x8) socket.end();
    });
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();

  return {
    port,
    get clients() {
      return sockets.size;
    },
    send(env) {
      const frame = wsTextFrame(JSON.stringify(env));
      for (const socket of sockets) socket.write(frame);
    },
    async close() {
      for (const socket of sockets) socket.destroy();
      sockets.clear();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

let seq = 0;

/** A TikBox envelope; timestamp is unix SECONDS on purpose. */
export function envelope(event_type, userId, data, over = {}) {
  return {
    id: over.id ?? `evt-${++seq}`,
    event_type,
    timestamp: Date.now() / 1000,
    user_id: userId,
    username: String(userId),
    display_name: `Display ${userId}`,
    profile_picture_url: null,
    data,
    is_simulated: false,
    stream_id: over.stream_id ?? STREAM,
    ...over,
  };
}

/**
 * Start the real game server as a subprocess.
 * `env` adds TANKTOK_* knobs (the soak speeds the step rate and the bots up).
 */
export function startGame(port, { mode = 'two', env = {} } = {}) {
  const game = spawn(
    'python3',
    ['-m', 'tanktok', '--host', '127.0.0.1', '--port', String(port), '--mode', mode],
    {
      cwd: GAME_DIR,
      // Hermetic: do not inherit the host's /etc/tanktok/*.token files, or the
      // test's unauthenticated bridge is a plain viewer and every control is
      // refused with 'refused-role' (which is exactly what a provisioned CT did).
      env: {
        ...process.env,
        PYTHONPATH: GAME_DIR,
        TANKTOK_OPERATOR_TOKEN_FILE: '/dev/null',
        TANKTOK_BRIDGE_TOKEN_FILE: '/dev/null',
        ...env,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    }
  );
  const ctx = { game, gameLog: () => log };
  let log = '';
  game.stdout.on('data', (buf) => {
    log += buf.toString();
  });
  game.stderr.on('data', (buf) => {
    log += buf.toString();
  });
  return ctx;
}

export async function stopGame(ctx) {
  const exited = new Promise((resolve) => ctx.game.once('exit', resolve));
  ctx.game.kill('SIGTERM');
  await Promise.race([exited, sleep(5000)]);
  if (ctx.game.exitCode === null && ctx.game.signalCode === null) ctx.game.kill('SIGKILL');
  await Promise.race([exited, sleep(2000)]);
}
