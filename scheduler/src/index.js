const HEALTH_CHECK = "health-check.yml";
const MAIN = "40 12 * * *";
const EVENING = "30 23 * * *";
const MORNING = "30 11 * * *";
const HOUR = 60 * 60 * 1000;
const RETRY_DELAYS = [2000, 8000];

export const WORKFLOWS = [
  "crs-pipeline.yml",
  "crs-summaries.yml",
  "crs-constitution.yml",
  "fed-pipeline.yml",
  "local-laws-pipeline.yml",
  "scotus-pipeline.yml",
  HEALTH_CHECK,
];

export function workflowChecks({ cron, scheduledTime }) {
  if (cron !== MAIN && cron !== EVENING && cron !== MORNING) throw new Error("Unknown scheduler cron");
  const day = new Date(scheduledTime).toISOString().slice(0, 10);
  const healthSince = new Date(scheduledTime - 13 * HOUR).toISOString().slice(0, 19) + "Z";
  // 12:40 starts every publishing workflow that has not run since its 12:37 slot (GitHub has never started one that early); 23:30 repeats that check as a safety net and also covers health-check, which 11:30 covers alone.
  const targets = cron === MAIN ? WORKFLOWS.filter(workflow => workflow !== HEALTH_CHECK) : cron === EVENING ? WORKFLOWS : [HEALTH_CHECK];
  return targets.map(workflow => ({
    workflow,
    since: workflow === HEALTH_CHECK ? healthSince : `${day}T12:37:00Z`,
  }));
}

export function expiryIssueTitle(expiration, scheduledTime) {
  if (!expiration) return null;
  const expires = Date.parse(expiration.replace(" ", "T").replace(/ UTC$/, "Z"));
  if (!Number.isFinite(expires)) throw new Error("Invalid GitHub token expiration header");
  if (expires - scheduledTime >= 14 * 24 * HOUR) return null;
  return `scheduler: the fallback dispatch token expires on ${new Date(expires).toISOString().slice(0, 10)}`;
}

class RequestError extends Error {
  constructor(method, path, status) {
    super(`${method} ${path}: ${status === undefined ? "network error" : `HTTP ${status}`}`);
    this.ambiguous = status === undefined || status === 429 || (status >= 500 && status < 600);
  }
}

function githubClient(env, fetchImpl) {
  const headers = {
    Authorization: `Bearer ${env.GITHUB_TOKEN}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "us-dataset-products-scheduler",
  };
  return {
    expiration: null,
    async request(path, expectedStatus = 200, body) {
      if (!env.REPO || !env.GITHUB_TOKEN) throw new Error("Both REPO and GITHUB_TOKEN must be set");
      const method = body === undefined ? "GET" : "POST";
      let response;
      try {
        response = await fetchImpl(`https://api.github.com/repos/${env.REPO}${path}`, {
          method,
          headers: body === undefined ? headers : { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify(body),
          redirect: "manual",
        });
        this.expiration ??= response.headers.get("github-authentication-token-expiration");
        if (method === "POST" || response.status !== expectedStatus) await response.body?.cancel();
      } catch {
        // A broken response body must not hide an error status already received.
        const status = response?.status;
        throw new RequestError(method, path, status === expectedStatus ? undefined : status);
      }
      if (response.status !== expectedStatus) throw new RequestError(method, path, response.status);
      return response;
    },
  };
}

async function readJson(response) {
  try {
    return await response.json();
  } catch {
    throw new Error("Could not read the GitHub JSON response");
  }
}

async function decideWorkflow({ workflow, since }, mode, github, sleep) {
  const path = `/actions/workflows/${workflow}`;
  const query = new URLSearchParams({ created: `>=${since}`, per_page: "1" });
  async function hasRun() {
    const data = await readJson(await github.request(`${path}/runs?${query}`));
    if (!Number.isSafeInteger(data?.total_count) || data.total_count < 0) {
      throw new Error("Run lookup returned an invalid total_count");
    }
    return data.total_count > 0;
  }

  if (await hasRun()) return { decision: "ran", detail: "Found a run in the window" };
  if (mode === "log") return { decision: "would dispatch", detail: "No run in the window" };

  for (let attempt = 0; ; attempt++) {
    try {
      await github.request(`${path}/dispatches`, 204, { ref: "main", inputs: { trigger: "fallback" } });
      return { decision: "dispatched", detail: `HTTP 204 on attempt ${attempt + 1}` };
    } catch (error) {
      if (!(error instanceof RequestError) || !error.ambiguous) throw error;
      // Give an accepted POST time to appear; check again even after the last attempt.
      const delay = RETRY_DELAYS[attempt];
      if (delay !== undefined) await sleep(delay);
      if (await hasRun()) return { decision: "landed after ambiguous failure", detail: error.message };
      if (delay === undefined) throw error;
    }
  }
}

async function ensureExpiryIssue(title, mode, github) {
  if (mode === "log") return "Would ensure an open token-expiry issue";
  for (let page = 1; ; page++) {
    const path = "/issues?state=open&per_page=100" + (page === 1 ? "" : `&page=${page}`);
    const response = await github.request(path);
    const issues = await readJson(response);
    if (!Array.isArray(issues)) throw new Error("Issue lookup did not return a list");
    if (issues.some(issue => !issue.pull_request && issue.title === title)) return "Already open";
    if (!response.headers.get("Link")?.includes('rel="next"')) break;
  }
  await github.request("/issues", 201, {
    title,
    body: "Create a new fine-grained token with an expiry, restricted to this repository only, with Actions read and write and Issues read and write. From `scheduler/`, store it with `wrangler secret put GITHUB_TOKEN`.",
  });
  return "Opened";
}

export async function runScheduled(controller, env, {
  fetch: fetchImpl = fetch,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  log = line => console.log(line),
} = {}) {
  const github = githubClient(env, fetchImpl);
  const mode = env.MODE === "dispatch" ? "dispatch" : "log";
  const emit = entry => log(JSON.stringify(entry));
  function errorDetail(error) {
    const message = error instanceof Error ? error.message : String(error);
    return env.GITHUB_TOKEN ? message.replaceAll(env.GITHUB_TOKEN, "[redacted]") : message;
  }
  const counts = {};
  for (const check of workflowChecks(controller)) {
    let result;
    try {
      result = await decideWorkflow(check, mode, github, sleep);
    } catch (error) {
      result = { decision: "failed", detail: errorDetail(error) };
    }
    emit({ ...check, ...result });
    counts[result.decision] = (counts[result.decision] ?? 0) + 1;
  }

  try {
    const title = expiryIssueTitle(github.expiration, controller.scheduledTime);
    if (title) emit({ issue: title, detail: await ensureExpiryIssue(title, mode, github) });
  } catch (error) {
    emit({ issue: "token expiry reminder", detail: `Failed: ${errorDetail(error)}` });
  }

  emit({ summary: counts, cron: controller.cron, mode });
  if (counts.failed) throw new Error(`${counts.failed} workflow(s) failed`);
}

export default {
  async scheduled(controller, env, ctx) {
    await runScheduled(controller, env);
  },
};
