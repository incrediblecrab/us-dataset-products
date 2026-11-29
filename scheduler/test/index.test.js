import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import worker, { runScheduled, workflowChecks, WORKFLOWS } from "../src/index.js";

const ENV = { REPO: "owner/repo", GITHUB_TOKEN: "not-a-real-token", MODE: "dispatch" };
const API = `https://api.github.com/repos/${ENV.REPO}`;
const MORNING = { cron: "30 11 * * *", scheduledTime: Date.parse("2026-12-01T11:30:00Z") };
const EVENING = { cron: "30 23 * * *", scheduledTime: Date.parse("2026-12-01T23:30:00Z") };
const EXPIRING = "2026-12-11 11:30:00 UTC";
const TITLE = "scheduler: the fallback dispatch token expires on 2026-12-11";

function runs(count, expiration) {
  const headers = expiration ? { "github-authentication-token-expiration": expiration } : {};
  return Response.json({ total_count: count }, { headers });
}

function status(code) {
  return new Response(null, { status: code });
}

function fixture(...replies) {
  const calls = [];
  const waits = [];
  const lines = [];
  const deps = {
    async fetch(input, { method, headers, body }) {
      calls.push({ url: new URL(input), method, headers: new Headers(headers), body: body && JSON.parse(body) });
      const reply = replies.shift();
      if (reply instanceof Error) throw reply;
      assert.ok(reply instanceof Response, `Unexpected ${method} ${input}`);
      return reply;
    },
    async sleep(ms) { waits.push(ms); },
    log(line) {
      assert.ok(!line.includes(ENV.GITHUB_TOKEN), "The token must not appear in logs");
      lines.push(JSON.parse(line));
    },
  };
  return {
    calls, waits, lines, deps,
    get methods() { return calls.map(call => call.method); },
    run: (controller = MORNING, env = ENV) => runScheduled(controller, env, deps),
  };
}

test("11:30 checks only health, including runs since 22:30 UTC the previous day, regardless of event or status", async () => {
  const f = fixture(runs(1));
  await f.run();
  assert.deepEqual(f.methods, ["GET"]);
  const { url } = f.calls[0];
  assert.equal(url.origin + url.pathname, `${API}/actions/workflows/health-check.yml/runs`);
  assert.deepEqual(Object.fromEntries(url.searchParams), { created: ">=2026-11-30T22:30:00Z", per_page: "1" });
  assert.equal(f.lines.length, 2);
  const [row, summary] = f.lines;
  assert.equal(row.workflow, "health-check.yml");
  assert.equal(row.since, "2026-11-30T22:30:00Z");
  assert.equal(row.decision, "ran");
  assert.ok(row.detail);
  assert.deepEqual(summary.summary, { ran: 1 });
});

test("a missing run dispatches main exactly once with the fallback input", async () => {
  const f = fixture(runs(0), status(204));
  await f.run();
  assert.deepEqual(f.methods, ["GET", "POST"]);
  assert.equal(f.calls[1].url.href, `${API}/actions/workflows/health-check.yml/dispatches`);
  assert.deepEqual(f.calls[1].body, { ref: "main", inputs: { trigger: "fallback" } });
  assert.equal(f.lines[0].decision, "dispatched");
});

test("503 followed by a run in the same window does not send a second POST", async () => {
  const truncated = new ReadableStream({
    start(controller) { controller.error(new TypeError("Connection closed after response headers")); },
  });
  const f = fixture(runs(0), new Response(truncated, { status: 503 }), runs(1));
  await f.run();
  assert.deepEqual(f.methods, ["GET", "POST", "GET"]);
  assert.equal(f.calls[2].url.href, f.calls[0].url.href);
  assert.equal(f.lines[0].decision, "landed after ambiguous failure");
});

for (const [name, failure] of [["503", status(503)], ["429", status(429)], ["network error", new TypeError("fetch failed")]]) {
  test(`${name} followed by an empty re-check allows a second POST`, async () => {
    const f = fixture(runs(0), failure, runs(0), status(204));
    await f.run();
    assert.deepEqual(f.methods, ["GET", "POST", "GET", "POST"]);
    assert.equal(f.calls[2].url.href, f.calls[0].url.href);
    assert.deepEqual(f.waits, [2000]);
    assert.equal(f.lines[0].decision, "dispatched");
  });
}

test("scheduled() rejects after three 5xx responses and a final empty re-check", async t => {
  const f = fixture(runs(0), status(503), runs(0), status(502), runs(0), status(500), runs(0));
  t.mock.method(globalThis, "fetch", f.deps.fetch);
  t.mock.method(console, "log", f.deps.log);
  t.mock.method(globalThis, "setTimeout", (resolve, ms) => { f.waits.push(ms); resolve(); });
  await assert.rejects(worker.scheduled(MORNING, ENV, {}), /1 workflow.*failed/);
  assert.deepEqual(f.methods, ["GET", "POST", "GET", "POST", "GET", "POST", "GET"]);
  assert.deepEqual(f.waits, [2000, 8000]);
  assert.equal(f.lines[0].decision, "failed");
  assert.match(f.lines[0].detail, /HTTP 500/);
  assert.deepEqual(f.lines.at(-1).summary, { failed: 1 });
});

test("an inconclusive re-check never authorizes another POST", async () => {
  const f = fixture(runs(0), status(503), Response.json({}));
  await assert.rejects(f.run(), /workflow.*failed/);
  assert.deepEqual(f.methods, ["GET", "POST", "GET"]);
  assert.equal(f.lines[0].decision, "failed");
  assert.match(f.lines[0].detail, /total_count/);
});

for (const code of [401, 403, 404, 422]) {
  test(`HTTP ${code} fails without a retry`, async () => {
    const f = fixture(runs(0), status(code));
    await assert.rejects(f.run(), /workflow.*failed/);
    assert.deepEqual(f.methods, ["GET", "POST"]);
    assert.deepEqual(f.waits, []);
    assert.equal(f.lines[0].decision, "failed");
    assert.match(f.lines[0].detail, new RegExp(`HTTP ${code}`));
  });
}

test("log, unset and unrecognized modes log both intended writes without sending a POST", async () => {
  for (const mode of ["log", undefined, "DISPATCH"]) {
    const f = fixture(runs(0, EXPIRING));
    await f.run(MORNING, { ...ENV, MODE: mode });
    assert.deepEqual(f.methods, ["GET"]);
    assert.equal(f.lines[0].decision, "would dispatch");
    assert.equal(f.lines[1].issue, TITLE);
    assert.equal(f.lines.at(-1).mode, "log");
  }
});

test("23:30 checks every workflow with its own cutoff and continues dispatching after a failure", async () => {
  const f = fixture(runs(0), status(401), runs(0), status(204), ...WORKFLOWS.slice(2).map(() => runs(1)));
  await assert.rejects(f.run(EVENING), /1 workflow.*failed/);
  const lookups = f.calls.filter(call => call.method === "GET");
  assert.equal(lookups.length, WORKFLOWS.length);
  assert.equal(f.lines.length, WORKFLOWS.length + 1);
  for (const [i, workflow] of WORKFLOWS.entries()) {
    const since = workflow === "health-check.yml" ? "2026-12-01T10:30:00Z" : "2026-12-01T12:37:00Z";
    const { url } = lookups[i];
    assert.equal(url.origin + url.pathname, `${API}/actions/workflows/${workflow}/runs`);
    assert.deepEqual(Object.fromEntries(url.searchParams), { created: `>=${since}`, per_page: "1" });
    assert.equal(f.lines[i].workflow, workflow);
    assert.equal(f.lines[i].since, since);
  }
  assert.equal(f.lines[0].decision, "failed");
  assert.equal(f.lines[1].decision, "dispatched");
  assert.deepEqual(f.lines.at(-1).summary, { failed: 1, dispatched: 1, ran: 5 });
});

test("an expiry ten days away opens one exact-title issue with rotation instructions", async () => {
  const accepted = new Response(null, { status: 204, headers: { "github-authentication-token-expiration": EXPIRING } });
  const f = fixture(runs(0), accepted, Response.json([{ title: `${TITLE} (old)` }]), status(201));
  await f.run();
  assert.deepEqual(f.methods, ["GET", "POST", "GET", "POST"]);
  assert.equal(f.calls[2].url.href, `${API}/issues?state=open&per_page=100`);
  assert.equal(f.calls[3].url.href, `${API}/issues`);
  assert.equal(f.calls[3].body.title, TITLE);
  for (const phrase of ["fine-grained token", "this repository only", "Actions read and write", "Issues read and write", "scheduler/", "wrangler secret put GITHUB_TOKEN"]) {
    assert.ok(f.calls[3].body.body.includes(phrase), phrase);
  }
  for (const { method, headers } of f.calls) {
    assert.equal(headers.get("Authorization"), `Bearer ${ENV.GITHUB_TOKEN}`);
    assert.equal(headers.get("Accept"), "application/vnd.github+json");
    assert.equal(headers.get("X-GitHub-Api-Version"), "2022-11-28");
    assert.equal(headers.get("User-Agent"), "us-dataset-products-scheduler");
    if (method === "POST") assert.equal(headers.get("Content-Type"), "application/json");
  }
});

test("an existing open renewal issue on the next page prevents an issue POST", async () => {
  const next = `${API}/issues?state=open&per_page=100&page=2`;
  const first = Response.json([{ title: TITLE, pull_request: {} }], { headers: { Link: `<${next}>; rel="next"` } });
  const f = fixture(runs(1, EXPIRING), first, Response.json([{ title: TITLE }]));
  await f.run();
  assert.deepEqual(f.methods, ["GET", "GET", "GET"]);
  assert.equal(f.calls[2].url.href, next);
});

test("expiry 30 days or exactly 14 days away makes no issue calls", async () => {
  for (const expiration of ["2026-12-31 11:30:00 UTC", "2026-12-15 11:30:00 UTC"]) {
    const f = fixture(runs(1, expiration));
    await f.run();
    assert.deepEqual(f.methods, ["GET"]);
    assert.equal(f.lines.length, 2);
  }
});

test("issue lookup and creation failures are logged without failing the invocation", async () => {
  for (const replies of [[status(403)], [Response.json([]), status(503)]]) {
    const f = fixture(runs(1, EXPIRING), ...replies);
    await f.run();
    assert.equal(f.calls.length, 1 + replies.length);
    assert.match(f.lines[1].detail, /Failed: .*HTTP (403|503)/);
    assert.deepEqual(f.lines.at(-1).summary, { ran: 1 });
  }
});

test("the publishing workflows match health/health.py PIPELINES", async () => {
  const source = await readFile(new URL("../../health/health.py", import.meta.url), "utf8");
  const tuple = source.match(/^PIPELINES\s*=\s*\(([^)]*)\)/m);
  assert.ok(tuple, "Expected to find the PIPELINES tuple");
  const names = [...tuple[1].matchAll(/["']([^"']+)["']/g)].map(match => match[1]);
  assert.deepEqual(WORKFLOWS, [...names.map(name => `${name}.yml`), "health-check.yml"]);
});


test("12:40 checks the six publishing workflows against the same-day 12:37 slot and not health-check", () => {
  const checks = workflowChecks({ cron: "40 12 * * *", scheduledTime: Date.parse("2026-12-01T12:40:00Z") });
  assert.deepEqual(checks.map(check => check.workflow), WORKFLOWS.filter(workflow => workflow !== "health-check.yml"));
  assert.ok(checks.every(check => check.since === "2026-12-01T12:37:00Z"));
});

test("an unknown cron is rejected", () => {
  assert.throws(() => workflowChecks({ cron: "0 0 * * *", scheduledTime: Date.parse("2026-12-01T00:00:00Z") }), /Unknown scheduler cron/);
});
