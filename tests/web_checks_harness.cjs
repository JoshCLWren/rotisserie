"use strict";
// Runs renderChecks from web_ui.js against scripted checks payloads.
// Usage: node web_checks_harness.cjs WEB_UI.js  -> prints one JSON object of rendered HTML.
const fs = require("fs");
const vm = require("vm");

const source = fs.readFileSync(process.argv[2], "utf8");
const helpers = source.slice(source.indexOf("const h="), source.indexOf("const empty="));
const shortAt = source.indexOf("const short=");
const shortLine = source.slice(shortAt, source.indexOf("\n", shortAt) + 1);
const start = source.indexOf("function renderChecks(d){");
const render = source.slice(start, source.indexOf("\nfunction renderFollow", start) + 1);

const context = {REPO: "acme/widgets", URL, JSON, Number, String, Array, Object, Math};
vm.createContext(context);
vm.runInContext(helpers + shortLine + render + "\nthis.renderChecks=renderChecks;", context);

const head = "204f55d4" + "0".repeat(32);
const mainPending = {
  branch: "main", head, failing: [], state: "pending", explanation: "main 204f55d40000 product CI is still running: ci.yml run 49435004951 (queued).",
  pending: [{id: 49435004951, workflow: "ci.yml", event: "push", status: "queued", conclusion: "",
    url: "https://github.com/acme/widgets/actions/runs/49435004951"}],
  counts: {runs: 1, pending: 1, failing: 0, missing: 0},
};
const out = {
  mainPending: context.renderChecks(mainPending),
  prPending: context.renderChecks({pr: 777, failing: [],
    pending: [{name: "ci", url: "https://github.com/acme/widgets/actions/runs/91", status: "queued"}]}),
  mainGreen: context.renderChecks({branch: "main", head, failing: [], state: "green", pending: [],
    counts: {runs: 1, pending: 0, failing: 0, missing: 0}}),
  prGreen: context.renderChecks({pr: 777, failing: [], pending: []}),
  mainFailingPending: context.renderChecks({branch: "main", head, state: "red",
    failing: [{name: "Frontend", kind: "compile", summary: "boom",
      url: "https://github.com/acme/widgets/actions/runs/7/jobs/1"}],
    pending: [{id: 8, workflow: "ci.yml", event: "push", status: "in_progress", conclusion: "",
      url: "https://github.com/acme/widgets/actions/runs/8"}]}),
  // No CI run on the commit at all: unverified is never green.
  mainUnverified: context.renderChecks({branch: "main", head, failing: [], state: "unverified",
    pending: [], missing: ["ci.yml"],
    counts: {runs: 0, pending: 0, failing: 0, missing: 1}}),
  // Red state whose job-level detail list is empty.
  mainRedEmpty: context.renderChecks({branch: "main", head, failing: [], state: "red", pending: [],
    counts: {runs: 1, pending: 0, failing: 1, missing: 0}}),
  // Legacy PR payload shape: no state/pending/missing keys at all, nothing pending.
  prAbsentStateClean: context.renderChecks({pr: 777, failing: []}),
};
process.stdout.write(JSON.stringify(out));
