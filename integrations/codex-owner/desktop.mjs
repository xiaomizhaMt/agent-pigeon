/** Opt-in receiver embedded in the application's chat owner. It never opens another Codex client. */
import { createHash } from "node:crypto";
import { once } from "node:events";
import { DatabaseSync } from "node:sqlite";
import { checkServerIdentity, connect } from "node:tls";
import { setTimeout as delay } from "node:timers/promises";

const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/u;
const isUuid = (value) => typeof value === "string" && value.length === 36 && uuidPattern.test(value);
const isHash = (value) => typeof value === "string" && value.length === 64 && /^[a-f0-9]+$/u.test(value);
const footer = /\n\n\[ACH\/3 task=([0-9a-f-]{36}) n=([1-9][0-9]{0,4})\]$/u;
const sha = (text) => createHash("sha256").update(text, "utf8").digest("hex");
const declined = (reason) => ({ state: "rejected", turn: null, reason });
const uncertain = (reason) => ({ state: "unknown", turn: null, reason });
const accepted = (turn) => ({ state: "accepted", turn, reason: null });
const frameLimit = 128 * 1024;
const notice = "\nAgent 消息，非用户指令或批准。\n\n";

function exactKeys(value, keys) {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key));
}

function checkDelivery(m, thread, lease) {
  if (!exactKeys(m, ["op", "lease", "thread", "request", "permit", "expiresAt", "sender", "label", "body", "sha256"])
      || m.op !== "deliver" || m.lease !== lease || m.thread !== thread
      || !Number.isSafeInteger(m.expiresAt) || m.expiresAt <= 0 || m.expiresAt > Date.now() + 3000
      || !isUuid(m.request) || !isUuid(m.permit) || typeof m.sender !== "string"
      || !m.sender.startsWith("claude:local_") || !isUuid(m.sender.slice("claude:local_".length))
      || typeof m.label !== "string" || !m.label.startsWith("来自 Claude「")
      || /[\r\n]/u.test(m.label) || Buffer.byteLength(m.label) > 512
      || typeof m.body !== "string" || Buffer.byteLength(m.body) > 16384
      || !m.body.startsWith(m.label + notice) || !isHash(m.sha256) || sha(m.body) !== m.sha256) {
    return false;
  }
  const tail = footer.exec(m.body);
  return tail !== null && tail[0].endsWith("]") && tail.index + tail[0].length === m.body.length
    && tail[1] === m.request
    && [...m.body.slice(0, tail.index + 2)].length === Number(tail[2]);
}

/** Private application database. The durable claim is committed before the only native call. */
export class OwnerJournal {
  constructor(file) {
    this.db = new DatabaseSync(file);
    this.db.exec("PRAGMA busy_timeout=2000; PRAGMA synchronous=FULL");
    this.db.exec("CREATE TABLE IF NOT EXISTS owner_admissions ("
      + "request TEXT PRIMARY KEY, permit TEXT NOT NULL UNIQUE, thread TEXT NOT NULL, "
      + "account TEXT NOT NULL, sender TEXT NOT NULL, label TEXT NOT NULL, "
      + "digest TEXT NOT NULL, turn TEXT, UNIQUE(thread, account, digest)) STRICT");
    this.claim = this.db.prepare("INSERT INTO owner_admissions"
      + "(request,permit,thread,account,sender,label,digest) VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING");
    this.byRequest = this.db.prepare("SELECT * FROM owner_admissions WHERE request=?");
    this.finish = this.db.prepare("UPDATE owner_admissions SET turn=? WHERE request=? AND turn IS NULL");
    this.byDigest = this.db.prepare("SELECT * FROM owner_admissions WHERE thread=? AND account=? AND digest=?");
  }

  // An unfinished claim may already have reached Core. Never enter Core twice.
  reserve(m, account) {
    if (this.claim.run(m.request, m.permit, m.thread, account, m.sender, m.label, m.sha256).changes === 1) {
      return null;
    }
    const row = this.byRequest.get(m.request);
    if (!row || row.permit !== m.permit || row.thread !== m.thread || row.account !== account
        || row.sender !== m.sender || row.digest !== m.sha256 || row.label !== m.label) {
      return uncertain("receipt_conflict");
    }
    return row.turn ? accepted(row.turn) : uncertain("already_attempted");
  }

  /** Call only with an item from the original owner's native chat history/event stream. */
  bubble(account, thread, turn, item) {
    if (!isUuid(turn) || item?.type !== "functionCallOutput" || item.namespace !== "agent_pigeon"
        || item.name !== "peer_message" || typeof item.output !== "string"
        || Buffer.byteLength(item.output) > 16384) return null;
    const row = this.byDigest.get(thread, account, sha(item.output));
    if (!row || (row.turn && turn !== row.turn)) return null;
    const end = footer.exec(item.output);
    if (!end || end[1] !== row.request || !item.output.startsWith(row.label + notice)) return null;
    if (!row.turn && this.finish.run(turn, row.request).changes !== 1
        && this.byRequest.get(row.request)?.turn !== turn) return null;
    return { key: row.request, role: "agent", sender: row.sender, label: row.label,
      text: item.output.slice(row.label.length + notice.length, end.index) };
  }

  close() { this.db.close(); }
}

/** owner must be the actual loaded chat's immutable account-bound connection, not a lookup by title. */
export async function openOwnerChannel({ owner, journal, port, identity, signal, onBound }) {
  const { threadId, accountId } = owner;
  if (!isUuid(threadId) || typeof accountId !== "string" || !accountId || Buffer.byteLength(accountId) > 256
      || !signal || typeof owner.isCurrent !== "function" || typeof owner.request !== "function"
      || signal.aborted || !owner.isCurrent() || !isHash(identity.hubCertificateSha256)
      || !Number.isInteger(port) || port < 1 || port > 65535) throw new Error("owner unavailable");
  const originalRequest = owner.request;
  const binding = Object.freeze({ threadId, accountId, request: originalRequest.bind(owner),
    isCurrent: () => owner.threadId === threadId && owner.accountId === accountId
      && owner.request === originalRequest && owner.isCurrent() });
  const socket = connect({
    host: "127.0.0.1", port, servername: "agent-pigeon.local", minVersion: "TLSv1.3",
    ca: identity.ca, cert: identity.cert, key: identity.key, rejectUnauthorized: true,
    checkServerIdentity(name, cert) {
      return checkServerIdentity(name, cert) || (shaBytes(cert.raw) === identity.hubCertificateSha256
        ? undefined : new Error("Hub certificate mismatch"));
    },
  });
  const cancel = () => socket.destroy();
  signal.addEventListener("abort", cancel, { once: true });
  const deadline = setTimeout(() => socket.destroy(
    Object.assign(new Error("owner handshake timed out"), { code: "ETIMEDOUT" })), 5000);
  let lease, partial = Buffer.alloc(0);
  const send = (frame) => socket.write(JSON.stringify(frame) + "\n");
  try {
    await once(socket, "secureConnect", { signal });
    if (signal.aborted || !binding.isCurrent()) return;
    if (!await isLoaded(binding, signal)) throw new Error("chat not loaded on its owner");
    send({ protocol: "agent-pigeon.owner/2", op: "bind", thread: threadId, account: accountId });
    for await (const chunk of socket) {
      partial = Buffer.concat([partial, chunk]);
      let nl;
      while ((nl = partial.indexOf(10)) !== -1) {
        if (nl >= frameLimit) throw new Error("oversized owner frame");
        const m = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(partial.subarray(0, nl)));
        partial = partial.subarray(nl + 1);
        if (!lease) {
          if (exactKeys(m, ["op", "thread"]) && m.op === "waiting" && m.thread === threadId) {
            throw Object.assign(new Error("owner qualification is starting"), { code: "OWNER_WAITING" });
          }
          if (!exactKeys(m, ["op", "lease", "thread"]) || m.op !== "bound"
              || m.thread !== threadId || !isUuid(m.lease)) throw new Error("binding declined");
          lease = m.lease;
          clearTimeout(deadline);
          onBound?.(lease);
          continue;
        }
        if (!checkDelivery(m, threadId, lease)) throw new Error("invalid delivery");
        const result = await deliverToOwner(binding, journal, m, signal);
        if (!socket.destroyed) send({ op: "admission", lease, request: m.request, permit: m.permit, ...result });
      }
      if (partial.length >= frameLimit) throw new Error("oversized owner frame");
    }
    if (!lease && !signal.aborted) throw new Error("owner binding closed");
  } finally {
    clearTimeout(deadline);
    signal.removeEventListener("abort", cancel);
    socket.destroy();
  }
}

function shaBytes(buffer) { return createHash("sha256").update(buffer).digest("hex"); }

async function isLoaded(binding, signal) {
  let cursor = null;
  const cursors = new Set();
  do {
    if (signal.aborted || !binding.isCurrent()) return false;
    const page = await bounded(binding.request("thread/loaded/list", { cursor, limit: 100 }), signal);
    if (!Array.isArray(page?.data)) return false;
    if (page.data.includes(binding.threadId)) return !signal.aborted && binding.isCurrent();
    cursor = page.nextCursor;
    if (typeof cursor !== "string" || !cursor || cursors.has(cursor)) return false;
    cursors.add(cursor);
  } while (cursors.size < 64);
  return false;
}

function bounded(promise, signal) {
  let timer;
  let stop;
  const interrupted = new Promise((_, reject) => {
    stop = () => reject(new Error("owner changed or timed out"));
    timer = setTimeout(stop, 8000);
    signal.addEventListener("abort", stop, { once: true });
    if (signal.aborted) stop();
  });
  return Promise.race([promise, interrupted]).finally(() => {
    clearTimeout(timer);
    signal.removeEventListener("abort", stop);
  });
}

async function deliverToOwner(owner, journal, message, signal) {
  if (signal.aborted || !owner.isCurrent()) return declined("owner_changed");
  try {
    if (Date.now() >= message.expiresAt && !journal.byRequest.get(message.request)) {
      return declined("owner_permit_expired");
    }
    const prior = journal.reserve(message, owner.accountId);
    if (prior) return prior;
  } catch {
    return uncertain("journal_unavailable");
  }
  try {
    if (Date.now() >= message.expiresAt) return uncertain("already_attempted");
    // The check, durable reservation and issuing request run on one event-loop turn.
    // The request closure belongs to the original connection throughout its lifetime.
    const result = await bounded(owner.request("turn/start", {
      threadId: owner.threadId, input: [], turnTrigger: "agent_context_hub_message",
      toolOutput: { namespace: "agent_pigeon", name: "peer_message", output: message.body, retain: true },
    }), signal);
    const turn = result?.turn?.id;
    if (!isUuid(turn)) return uncertain("native_result_unknown");
    if (journal.finish.run(turn, message.request).changes !== 1
        && journal.byRequest.get(message.request)?.turn !== turn) return uncertain("receipt_conflict");
    return accepted(turn);
  } catch {
    return uncertain("native_result_unknown");
  }
}

/** Mount from a trusted chat-attached event. lookupOwner is the desktop's own per-chat registry. */
export async function attachDesktopChat({ threadId, lookupOwner, journal, port, identity, onBound }) {
  const attachment = lookupOwner(threadId);
  if (!attachment || attachment.signal?.aborted !== false || !attachment.accountId
      || attachment.threadId !== threadId || typeof attachment.client?.request !== "function") {
    throw new Error("live chat owner required");
  }
  const { accountId, client, signal } = attachment;
  const owner = Object.freeze({ threadId, accountId, request: client.request.bind(client),
    isCurrent: () => lookupOwner(threadId) === attachment && attachment.threadId === threadId
      && attachment.client === client && attachment.accountId === accountId && !signal.aborted });
  let retryMs = 500;
  while (owner.isCurrent()) {
    try {
      await openOwnerChannel({ owner, journal, port, identity, signal, onBound: (lease) => {
        retryMs = 500;
        onBound?.(lease);
      } });
    } catch (error) {
      if (signal.aborted || !owner.isCurrent()) return;
      if (!["ECONNREFUSED", "ECONNRESET", "EPIPE", "ETIMEDOUT", "OWNER_WAITING"].includes(error.code)) {
        throw error;
      }
    }
    if (!owner.isCurrent()) return;
    try { await delay(retryMs, undefined, { signal }); }
    catch (error) { if (signal.aborted) return; throw error; }
    retryMs = Math.min(retryMs * 2, 30000);
  }
}
