// Strict factory marker parsing (issue #166): only complete, well-formed
// marker comments count. A marker counts when a whole line outside any
// fenced block is exactly one HTML-comment marker with its full field set;
// prose mentions, fenced examples, and partial prefixes never reach the
// stage/owner parsers. Split out of factory-visibility.cjs (file-size cap).

function markerText(body) {
  const kept = [];
  let fenced = false;
  for (const line of String(body || '').split(/\r?\n/)) {
    if (/^\s*(```|~~~)/.test(line)) {
      fenced = !fenced;
      continue;
    }
    if (!fenced) kept.push(line);
  }
  return kept.join('\n');
}

function linePattern(prefix, fields) {
  return new RegExp(String.raw`^\s*<!-- ${prefix}-${fields} -->\s*$`, 'm');
}

function stageFrom(prefix, body) {
  const text = markerText(body);
  if (linePattern(prefix, String.raw`factory-needs-human-v\d+:(?:issue-\d+|pr-\d+|[a-f0-9]{40})`).test(text)) return 'factory:blocked';
  if (linePattern(prefix, String.raw`factory-ready-v\d+:[a-f0-9]{40}`).test(text)) return 'factory:ready';
  if (linePattern(prefix, String.raw`factory-review-v\d+:[a-f0-9]{40}:changes-required`).test(text)) return 'factory:changes-requested';
  if (linePattern(prefix, String.raw`factory-review-v\d+:[a-f0-9]{40}:pass`).test(text)) return 'factory:ci';
  if (linePattern(prefix, String.raw`factory-review-claim-v\d+:(?:pr-\d+|issue-\d+|[a-f0-9]{40}):[^:\s>]+:\d+(?::[^\s>]+)?`).test(text)) return 'factory:review';
  if (linePattern(prefix, String.raw`factory-(?:implement|fix)-(?:claim|progress)-v\d+:(?:issue-\d+|[a-f0-9]{40}):[^:\s>]+:\d+(?::attempt-\d+)?`).test(text)) return 'factory:building';
  return null;
}

function workerFrom(prefix, body) {
  const text = markerText(body);
  for (const pattern of [
    linePattern(prefix, String.raw`factory-implement-(?:claim|progress)-v\d+:issue-\d+:([^:\s>]+):.*`),
    linePattern(prefix, String.raw`factory-review-claim-v\d+:[^:\s>]+:([^:\s>]+):.*`),
    linePattern(prefix, String.raw`factory-fix-(?:claim|progress)-v\d+:[^:\s>]+:([^:\s>]+):.*`),
    linePattern(prefix, String.raw`factory-claim-released-v\d+:[^:\s>]+:([^:\s>]+):.*`),
    linePattern(prefix, String.raw`factory-head-contributor-v\d+:[^:\s>]+:[^:\s>]+:worker-(\d+):.*`),
  ]) {
    const match = text.match(pattern);
    if (match) return match[1];
  }
  return null;
}

function releasedIn(prefix, body) {
  return linePattern(prefix, String.raw`factory-claim-released-v\d+:[^:\s>]+:[^:\s>]+:.*`).test(markerText(body));
}

module.exports = { markerText, stageFrom, workerFrom, releasedIn };
