// One bounded metadata lookup or user-authorized peer task. No generic tool proxy.
"use strict";
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const fs = require("node:fs");
const crypto = require("node:crypto");

const MAX_BYTES = 16384;
const key = "4436a2b00184abde50ff285b63c8adfd060d4f83b4840188d23c65c2a753e757";
const dependencies = ["LICENSE", "package.json", ...[
  "bridge-account-context", "claude-desktop-context", "codex-account-context",
  "desktop-account-context", "file-identity", "hardened-root-policy", "install-paths",
  "native-creation-receipts", "native-relay", "peer-protocol", "platform", "project-policy",
  "recipient-preflight", "reload-control", "windows-pipe-acl",
].map(name => "src/" + name + ".mjs")];

function fail(code) { const e = new Error(code); e.reason = code; throw e; }
function checkedModule(root) {
  if (!path.isAbsolute(root)) fail("relay_client_path");
  const h = crypto.createHash("sha256");
  for (const name of dependencies) {
    const file = path.join(root, name);
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.size > 131072 || fs.realpathSync(file) !== file)
      fail("relay_client_changed");
    h.update(name).update("\0").update(fs.readFileSync(file)).update("\0");
  }
  if (h.digest("hex") !== key) fail("relay_client_changed");
  return pathToFileURL(path.join(root, "src", "native-relay.mjs")).href;
}

// Service mode holds only a private, parent-owned stdin/stdout session. No new listener.
let serviceBinding;
let serviceOwner;
let serviceAccount;
let serviceLoaded = false;
const service = process.argv[3] === "--service";
const installation = "561dae0d4c88f0116a0057ff836473531f3fc966817c7b6d79521a2f8cc2e829";

function clientDigest(root){
 const hash=crypto.createHash("sha256");
 function collect(folder, prefix) {
  const names = fs.readdirSync(folder).sort();
  for(const name of names){
   const file=path.join(folder,name);
   const stat=fs.lstatSync(file);
   if(stat.isSymbolicLink()) throw Error("Unexpected client alias");
   if(stat.isDirectory())collect(file,prefix+name+"/");
   else if(stat.isFile())hash.update(prefix+name+"\0").update(crypto.createHash("sha256").update(fs.readFileSync(file)).digest());
   else throw Error("Unexpected client object");
  }
 }
 collect(root,"");
 return hash.digest("hex");
}

async function serviceClient(req, sdk) {
  const {executor, account} = req;
  if (!service || !/^[a-f0-9]{64}$/.test(account)) fail("relay_account_unverified");
  const binding = JSON.stringify([executor, account]);
  if (serviceBinding && serviceBinding !== binding) fail("relay_binding_mismatch");
  const api = name => import(pathToFileURL(path.join(process.argv[2], "src", name)).href);
  if (!serviceLoaded) {
    if (clientDigest(process.argv[2]) !== installation) fail("relay_client_changed");
    serviceLoaded = true;
  }
  if (!serviceAccount) {
    const {readCodexAccountContext} = await api("codex-account-context.mjs");
    serviceAccount = () => {
      const active = readCodexAccountContext();
      if (active.status !== "verified" || active.fingerprint !== account)
        fail("relay_account_changed");
    };
  }
  serviceAccount();
  if (!client) {
    if (req.action === "deliver") fail("relay_not_prepared");
    const {discoverDesktopToolsPipe} = await api("desktop-relay-host.mjs");
    // Stock Windows Desktop provider. The operator-selected thread must exist.
    const host = await discoverDesktopToolsPipe({
      env: {...process.env, CODEX_RELAY_ID: executor},
    });
    if (!host || !req.owners.includes(host.pid)) fail("relay_owner_unverified");
    serviceOwner = host.pid;
    serviceBinding = binding;
    client = new sdk.NativeToolsClient({socketPath: host.pipe, timeoutMs: 3500});
  }
  if (!req.owners.includes(serviceOwner)) fail("relay_owner_changed");
  return async (operation, args) => {
    const response = await client.dispatchDesktop({
      executorThreadId: executor, operation, arguments: args,
    }, {
      accountContext: {codex: account},
      beforeSend: () => {
        serviceAccount();
        if (operation === "send_message_to_thread") {
          if (Date.now() >= req.expires) fail("permit_expired");
          attempted = true;
        }
      },
    });
    serviceAccount();
    return sdk.decodeNativeToolResult(response);
  };
}

let attempted = false;
let client;
async function run(data) {
  if (Buffer.byteLength(data) > 64 * 1024) fail("relay_frame_size");
  const req = JSON.parse(data);
  const {executor, target, action, provider} = req;
  const valid = x => typeof x === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(x);
  if (!valid(executor) || !["probe", "status", "deliver"].includes(action) ||
      (action !== "probe" && (!valid(target) || target === executor)))
    fail("relay_invalid_request");
  const sdk = await import(checkedModule(process.argv[2]));
  let invoke;
  if (provider === "desktop") {
    invoke = await serviceClient(req, sdk);
  } else if (service) {
    fail("relay_invalid_provider");
  } else if (provider === "attached") {
    // Only the originating chat, using the connection actually inherited by this process.
    if (executor !== process.env.CODEX_THREAD_ID || !process.env.CODEX_APP_TOOLS_PIPE_PATH)
      fail("relay_context_missing");
    client = new sdk.NativeToolsClient({
      timeoutMs: 3500, resolveSocketPath: async () => null,
    });
    invoke = async (operation, args) => sdk.decodeNativeToolResult(
      await client.dispatchDesktop({executorThreadId: executor, operation, arguments: args})
    );
  } else if (provider === "companion") {
    // A separately enabled, account-bound companion owns its executor and checks access.
    if (!/^[a-f0-9]{64}$/.test(req.account)) fail("relay_account_unverified");
    client = new sdk.NativeDesktopRelay({timeoutMs: 3500});
    invoke = async (operation, args) => {
      const result = await client.requestDesktop(operation, args, {
        accountContext: {codex: req.account}, timeoutMs: 3500,
      });
      if (result.executorThreadId !== executor) fail("relay_executor_changed");
      return result.result;
    };
  } else fail("relay_invalid_provider");
  if (action === "probe") {
    const listing = await invoke("list_projects", {});
    if (!Array.isArray(listing?.projects)) fail("relay_host_unverified");
    return {state: "ready"};
  }
  const info = await invoke("read_thread", {
    threadId: target, hostId: "local", turnLimit: 1, includeOutputs: false,
    maxOutputCharsPerItem: 1,
  });
  const thread = info?.thread;
  if (thread?.kind !== "codex" || thread.id !== target || thread.hostId !== "local")
    fail("relay_target_changed");
  const state = thread.status?.type;
  const flags = thread.status?.activeFlags ?? [];
  if (!Array.isArray(flags) || flags.length || !["idle", "active", "notLoaded"].includes(state))
    fail("relay_target_unavailable");
  const busy = state === "active";
  if (action === "status") return {state: busy ? "running_busy" : "running_idle", target};
  if (!["queue", "insert"].includes(req.mode) || (busy && req.mode === "queue"))
    fail("receiver_state_changed");
  if (typeof req.text !== "string" || !req.text.trim() ||
      Buffer.byteLength(req.text) > MAX_BYTES || !req.text.includes("[ACH/3 task="))
    fail("relay_invalid_envelope");
  if (!Number.isSafeInteger(req.expires) || Date.now() >= req.expires)
    fail("permit_expired");
  if (!service) attempted = true;
  const ack = await invoke("send_message_to_thread", {threadId: target, prompt: req.text});
  if (ack?.threadId !== target || ack.success === false || ack.isError === true ||
      (ack.status !== undefined && !["accepted", "sent"].includes(ack.status)))
    fail("relay_confirmation_missing");
  return {state: "write_unconfirmed", target};
}

async function processPacket(data) {
  attempted = false;
  try {
    return await run(data);
  } catch (e) {
    client?.close?.();
    client = undefined;
    const reason = attempted ? "relay_result_unknown" :
      (/^(?:relay_[a-z_]+|receiver_state_changed|permit_expired)$/.test(e?.reason)
        ? e.reason : "relay_unavailable");
    return {state: attempted ? "unknown" : "not_sent", reason};
  }
}

async function main() {
  const input = require("node:readline").createInterface({input:process.stdin, crlfDelay:Infinity});
  try {
    for await (const line of input) {
      const result = await processPacket(line);
      process.stdout.write(JSON.stringify(result) + "\n");
      if (!service) break;
    }
  } finally {
    client?.close?.();
  }
}
main().catch(() => { process.exitCode = 1; });
